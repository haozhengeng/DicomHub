"""入库脱敏：在实例落盘前清除患者身份信息（参考 DICOM PS3.15 基础 confidentiality 思路）。

当前策略（与需求约定一致）：

- 保留 PatientID 与 Study/Series/SOP UID，检索、C-MOVE/C-GET 关联关系不变；
- PatientName 替换为占位符（可由 ``DICOMHUB_DEID_NAME`` 配置，配置为空则清空）；
- 出生日期、地址、电话、医师/机构、准入号、设备序列号等身份相关字段清空；
- 私有标签整棵删除，避免厂商扩展字段夹带身份信息；
- 检查日期、性别等临床字段保留，不影响按日期检索与排序。

本模块只改数据集元数据，不触碰像素，所以压缩与未压缩的实例都能安全处理。
"""

from __future__ import annotations

from pydicom import Dataset

# 清空取值（而不是删除元素）的关键字：大多是 Type 2 元素，保留空值兼容性更好。
_EMPTY_KEYWORDS = (
    "PatientBirthDate",
    "PatientAddress",
    "PatientTelephoneNumbers",
    "OtherPatientIDs",
    "OtherPatientNames",
    "PatientMotherBirthName",
    "MedicalRecordLocator",
    "IssuerOfPatientID",
    "AccessionNumber",
    "StudyID",
    "ReferringPhysicianName",
    "ReferringPhysicianAddress",
    "ReferringPhysicianTelephoneNumbers",
    "PerformingPhysicianName",
    "NameOfPhysiciansReadingStudy",
    "OperatorsName",
    "PhysiciansOfRecord",
    "RequestingPhysician",
    "InstitutionName",
    "InstitutionAddress",
    "InstitutionalDepartmentName",
    "StationName",
    "DeviceSerialNumber",
    "AdmittingDiagnosesDescription",
    "PatientComments",
    "AdditionalPatientHistory",
    "Occupation",
    "ImageComments",
    "DerivationDescription",
)

# 整项删除的关键字：多值列表、引用其他患者/检查的序列，以及自由文本。
_REMOVE_KEYWORDS = (
    "PatientBirthTime",
    "OtherPatientIDsSequence",
    "ReferencedPatientSequence",
    "RequestAttributesSequence",
    "ReferringPhysicianIdentificationSequence",
    "PerformingPhysicianIdentificationSequence",
    "PhysiciansOfRecordIdentificationSequence",
    "InsurancePlanIdentification",
    "SpecialNeeds",
    "ClinicalTrialSubjectID",
    "ClinicalTrialSubjectReadingID",
    "ClinicalTrialTimePointID",
    "ClinicalTrialSiteID",
    "ClinicalTrialSiteName",
    "ClinicalTrialSponsorName",
)

# 写入 (0012,0063) DeidentificationMethod，便于下游识别数据已脱敏。
_DEID_METHOD = "DicomHub basic de-identification"


def anonymize(ds: Dataset, replacement_name: str = "ANONYMOUS") -> None:
    """就地脱敏一个数据集；``replacement_name`` 为空字符串表示直接清空姓名。"""
    # PatientName 是 Type 2 元素，必须保留，用占位符或空串替代原始姓名。
    ds.PatientName = replacement_name

    for keyword in _EMPTY_KEYWORDS:
        if keyword in ds:
            setattr(ds, keyword, "")

    for keyword in _REMOVE_KEYWORDS:
        if keyword in ds:
            del ds[keyword]

    # 私有标签常被厂商写入患者姓名、技师信息等，整棵删除最稳妥。
    ds.remove_private_tags()

    # PS3.15 约定的脱敏标记，提醒下游不要按原始身份信息使用。
    ds.PatientIdentityRemoved = "YES"
    ds.DeidentificationMethod = _DEID_METHOD
