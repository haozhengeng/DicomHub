"""在索引数据上实现 C-FIND 匹配与 C-MOVE 实例选择。

匹配规则遵循 DICOM Part 4 Annex C：
- 缺失或空值的属性视为“通配”，不参与过滤；
- ``*`` 和 ``?`` 是通配符（大小写不敏感）；
- 日期属性支持 ``YYYYMMDD`` 单值，或 ``起-止`` 区间（两端可省略）。
"""

from __future__ import annotations

import re
from typing import Any, Iterator

from pydicom.dataset import Dataset

Row = dict[str, Any]

# 查询层级由高到低；C-FIND 返回结果的粒度由此决定。
LEVELS = ("PATIENT", "STUDY", "SERIES", "IMAGE")

# DICOM 关键字 -> 索引行中的字段名；不在表里的关键字一律忽略。
COLUMNS: dict[str, str] = {
    "PatientID": "patient_id",
    "PatientName": "patient_name",
    "PatientBirthDate": "patient_birth_date",
    "PatientSex": "patient_sex",
    "StudyInstanceUID": "study_uid",
    "StudyDate": "study_date",
    "StudyTime": "study_time",
    "StudyID": "study_id",
    "AccessionNumber": "accession_number",
    "StudyDescription": "study_description",
    "SeriesInstanceUID": "series_uid",
    "Modality": "modality",
    "SeriesNumber": "series_number",
    "SeriesDescription": "series_description",
    "SOPInstanceUID": "sop_instance_uid",
    "SOPClassUID": "sop_class_uid",
    "InstanceNumber": "instance_number",
}

# 这些属性按日期规则匹配（支持区间），其余走字符串通配。
_DATE_KEYS = {"StudyDate", "PatientBirthDate"}

# 各层级的唯一标识：即使客户端没请求，也必须回填，否则无法继续下层查询或 C-MOVE。
_UNIQUE_KEYS: dict[str, tuple[str, ...]] = {
    "PATIENT": ("PatientID",),
    "STUDY": ("StudyInstanceUID",),
    "SERIES": ("SeriesInstanceUID",),
    "IMAGE": ("SOPInstanceUID",),
}

# 各层级的去重分组字段：同一组内的实例合并成一条返回结果。
GROUP_COLUMNS: dict[str, tuple[str, ...]] = {
    "PATIENT": ("patient_id", "patient_name"),
    "STUDY": ("study_uid",),
    "SERIES": ("series_uid",),
}


def _match_pattern(value: str, pattern: str) -> bool:
    """大小写不敏感的 DICOM 通配匹配（``*`` 匹配任意串，``?`` 匹配单字符）。"""
    if "*" not in pattern and "?" not in pattern:
        return value.upper() == pattern.upper()
    regex = "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"
    return re.fullmatch(regex, value, re.IGNORECASE) is not None


def _match_date(value: str, pattern: str) -> bool:
    """用单个日期或 ``起-止`` 区间匹配已存储的日期。"""
    if "-" not in pattern:
        return _match_pattern(value, pattern)
    start, _, end = pattern.partition("-")
    # 存储值缺失时视为不匹配：区间查询有明确范围，不能把空值算进去。
    if not value:
        return False
    # DICOM 日期是定长 YYYYMMDD，直接按字符串比较等价于按时间先后比较。
    if start and value < start:
        return False
    if end and value > end:
        return False
    return True


def _matches(row: Row, identifier: Dataset) -> bool:
    """判断一行索引是否满足查询条件；未知关键字和空值属性都被跳过。"""
    for elem in identifier:
        column = COLUMNS.get(elem.keyword)
        if column is None:
            continue
        pattern = str(elem.value).strip()
        if not pattern:
            continue  # 空值 = 通配，等价于不过滤
        value = str(row.get(column) or "")
        if elem.keyword in _DATE_KEYS:
            if not _match_date(value, pattern):
                return False
        elif not _match_pattern(value, pattern):
            return False
    return True


def _group(rows: list[Row], level: str) -> list[list[Row]]:
    """按层级把实例行分组：IMAGE 每行一组，其余按上级唯一键聚合。"""
    if level == "IMAGE":
        return [[row] for row in rows]
    keys = GROUP_COLUMNS[level]
    buckets: dict[tuple[str, ...], list[Row]] = {}
    for row in rows:
        key = tuple(str(row.get(name) or "") for name in keys)
        buckets.setdefault(key, []).append(row)
    return list(buckets.values())


def _first_value(rows: list[Row], column: str) -> str:
    """从一组行里取第一个非空值；同一 Study/Series 内该字段通常相同。"""
    for row in rows:
        value = row.get(column)
        if value:
            return str(value)
    return ""


def _requested_keywords(identifier: Dataset, level: str) -> list[str]:
    """只回填客户端请求的字段（减少响应体积），再补上该层级的唯一标识。"""
    keywords = [elem.keyword for elem in identifier if elem.keyword in COLUMNS]
    for keyword in _UNIQUE_KEYS[level]:
        if keyword not in keywords:
            keywords.append(keyword)
    return keywords


def find(rows: list[Row], identifier: Dataset, level: str) -> Iterator[Dataset]:
    """对每个匹配的患者/检查/系列/实例产出一个标识数据集。"""
    keywords = _requested_keywords(identifier, level)
    matched = [row for row in rows if _matches(row, identifier)]
    for group in _group(matched, level):
        result = Dataset()
        result.QueryRetrieveLevel = level
        for keyword in keywords:
            # 空值不写入，避免响应里出现空属性。
            value = _first_value(group, COLUMNS[keyword])
            if value:
                setattr(result, keyword, value)
        yield result


def select_instances(rows: list[Row], identifier: Dataset) -> list[Row]:
    """返回满足 C-MOVE 标识（需要回传哪些实例）的实例行。"""
    return [row for row in rows if _matches(row, identifier)]


def match_rows(rows: list[Row], filters: dict[str, str]) -> list[Row]:
    """用简单的 关键字 -> 模式 过滤（供 QIDO-RS 使用），规则与 C-FIND 一致。"""
    identifier = Dataset()
    for keyword, pattern in filters.items():
        if keyword in COLUMNS:
            setattr(identifier, keyword, pattern)
    return [row for row in rows if _matches(row, identifier)]
