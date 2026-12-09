"""入库脱敏测试：标签清除、落盘内容以及环境变量开关。"""

from pathlib import Path

from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom.sop_class import CTImageStorage

from dicomhub.config import Settings
from dicomhub.deid import anonymize
from dicomhub.dicomio import read_dataset
from dicomhub.storage import InstanceStore

STUDY_UID = "1.2.826.0.1.3680043.10.2000.1"
SERIES_UID = "1.2.826.0.1.3680043.10.2000.1.1"
SOP_UID = "1.2.826.0.1.3680043.10.2000.1.1.1"


def _sample() -> Dataset:
    """带患者姓名、生日、地址、医师、机构、准入号和私有标签的样例。"""
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = SOP_UID
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = SOP_UID
    ds.PatientName = "Zhang^San"
    ds.PatientID = "P001"
    ds.PatientBirthDate = "19800203"
    ds.PatientAddress = "Beijing"
    ds.AccessionNumber = "ACC001"
    ds.ReferringPhysicianName = "Li^Si"
    ds.InstitutionName = "Demo Hospital"
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.Modality = "CT"
    ds.StudyDate = "20261209"
    # 模拟厂商私有标签（私有创建者 + 私有数据）。
    ds.add_new((0x0009, 0x0010), "LO", "ACME 1.0")
    ds.add_new((0x0009, 0x1001), "LO", "private secret")
    return ds


def test_anonymize_clears_identity() -> None:
    ds = _sample()
    anonymize(ds, "ANONYMOUS")

    # 患者 ID 与 UID 保留，保证检索和关联关系不变。
    assert ds.PatientID == "P001"
    assert ds.StudyInstanceUID == STUDY_UID
    assert ds.SOPInstanceUID == SOP_UID
    # 姓名替换为占位符，其余身份字段清空。
    assert ds.PatientName == "ANONYMOUS"
    assert ds.PatientBirthDate == ""
    assert ds.PatientAddress == ""
    assert ds.AccessionNumber == ""
    assert ds.ReferringPhysicianName == ""
    assert ds.InstitutionName == ""
    # 检查日期属于临床信息，按约定保留。
    assert ds.StudyDate == "20261209"
    # 私有标签被整棵删除，脱敏标记写入。
    assert (0x0009, 0x1001) not in ds
    assert ds.PatientIdentityRemoved == "YES"


def test_anonymize_can_clear_name() -> None:
    ds = _sample()
    anonymize(ds, "")
    assert ds.PatientName == ""


def test_store_applies_deid(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    store = InstanceStore(
        settings.storage_dir, settings.db_path, settings.deid_replacement
    )
    store.init_db()

    path = store.save(_sample())

    row = store.all_instances()[0]
    assert row["patient_name"] == "ANONYMOUS"
    assert row["patient_id"] == "P001"
    stored = read_dataset(path)
    assert stored.PatientName == "ANONYMOUS"
    assert stored.PatientBirthDate == ""


def test_store_without_deid_keeps_original(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, deid_enabled=False)
    store = InstanceStore(
        settings.storage_dir, settings.db_path, settings.deid_replacement
    )
    store.init_db()

    path = store.save(_sample())

    assert store.all_instances()[0]["patient_name"] == "Zhang^San"
    assert read_dataset(path).PatientName == "Zhang^San"


def test_deid_env_switch(monkeypatch) -> None:
    monkeypatch.setenv("DICOMHUB_DEID", "0")
    disabled = Settings.from_env()
    assert disabled.deid_enabled is False
    assert disabled.deid_replacement is None

    monkeypatch.setenv("DICOMHUB_DEID", "1")
    monkeypatch.setenv("DICOMHUB_DEID_NAME", "")
    enabled = Settings.from_env()
    assert enabled.deid_enabled is True
    # 空字符串表示清空姓名，而不是关闭脱敏。
    assert enabled.deid_replacement == ""
