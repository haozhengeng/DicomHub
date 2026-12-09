"""检查登记与 Modality Worklist：本地存储、DICOM 匹配和远端查询。"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fastapi import APIRouter, HTTPException
from pydicom.dataset import Dataset
from pydicom.uid import generate_uid
from pynetdicom import AE
from pynetdicom.sop_class import ModalityWorklistInformationFind

from .config import Destination, Settings

logger = logging.getLogger(__name__)

# DICOM 里 ScheduledProcedureStepStatus 的常用取值。
STATUSES = ("SCHEDULED", "ARRIVED", "STARTED", "COMPLETED", "DISCONTINUED")

# C-FIND 的中间响应状态。
PENDING = 0xFF00
PENDING_WARNING = 0xFF01

# 前端字段名 -> 数据库列名；登记接口与列表接口都使用数据库列名。
_COLUMNS = (
    "patient_id",
    "patient_name",
    "patient_birth_date",
    "patient_sex",
    "accession_number",
    "study_instance_uid",
    "study_description",
    "requested_procedure_id",
    "requested_procedure_description",
    "sps_id",
    "sps_description",
    "sps_start_date",
    "sps_start_time",
    "sps_status",
    "modality",
    "station_ae",
    "performing_physician",
)

# MWL 查询标识符里的关键字 -> 本地列名。
_MATCH_KEYS = {
    "PatientID": "patient_id",
    "PatientName": "patient_name",
    "AccessionNumber": "accession_number",
    "StudyInstanceUID": "study_instance_uid",
    "RequestedProcedureID": "requested_procedure_id",
    "ScheduledProcedureStepID": "sps_id",
    "ScheduledProcedureStepDescription": "sps_description",
    "ScheduledProcedureStepStartDate": "sps_start_date",
    "ScheduledProcedureStepStartTime": "sps_start_time",
    "ScheduledProcedureStepStatus": "sps_status",
    "Modality": "modality",
    "ScheduledStationAETitle": "station_ae",
    "ScheduledPerformingPhysicianName": "performing_physician",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS worklist (
    id                           INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id                   TEXT NOT NULL,
    patient_name                 TEXT NOT NULL,
    patient_birth_date           TEXT NOT NULL DEFAULT '',
    patient_sex                  TEXT NOT NULL DEFAULT '',
    accession_number             TEXT NOT NULL DEFAULT '',
    study_instance_uid           TEXT NOT NULL DEFAULT '',
    study_description            TEXT NOT NULL DEFAULT '',
    requested_procedure_id       TEXT NOT NULL DEFAULT '',
    requested_procedure_description TEXT NOT NULL DEFAULT '',
    sps_id                       TEXT NOT NULL DEFAULT '',
    sps_description              TEXT NOT NULL DEFAULT '',
    sps_start_date               TEXT NOT NULL DEFAULT '',
    sps_start_time               TEXT NOT NULL DEFAULT '',
    sps_status                   TEXT NOT NULL DEFAULT 'SCHEDULED',
    modality                     TEXT NOT NULL DEFAULT '',
    station_ae                   TEXT NOT NULL DEFAULT '',
    performing_physician         TEXT NOT NULL DEFAULT '',
    created_at                   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_worklist_date ON worklist (sps_start_date);
CREATE INDEX IF NOT EXISTS idx_worklist_status ON worklist (sps_status);
"""


def _clean_date(value: Any) -> str:
    """把 YYYY-MM-DD 或 YYYYMMDD 统一成 DICOM 的 YYYYMMDD。"""
    text = str(value or "").strip()
    if not text:
        return ""
    digits = re.sub(r"\D", "", text)
    if len(digits) != 8:
        raise ValueError("日期需为 YYYY-MM-DD 或 YYYYMMDD")
    try:
        datetime.strptime(digits, "%Y%m%d")
    except ValueError as exc:
        raise ValueError("日期不是有效的日历日期") from exc
    return digits


def _clean_time(value: Any) -> str:
    """把 HH:MM / HHMM / HHMMSS 统一成 DICOM 的 HHMMSS。"""
    text = str(value or "").strip()
    if not text:
        return ""
    digits = re.sub(r"\D", "", text)
    if len(digits) == 4:
        digits += "00"
    if len(digits) != 6:
        raise ValueError("时间需为 HH:MM、HHMM 或 HHMMSS")
    return digits


def _generated_id(prefix: str) -> str:
    """生成不超过 16 字符的 SPS/申请单编号。"""
    return f"{prefix}{int(time.time() * 1000):013d}"[:16]


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _match_text(value: str, query: str) -> bool:
    """单值匹配：空条件匹配全部，支持 * 和 ? 通配，忽略大小写。"""
    if not query:
        return True
    if "*" in query or "?" in query:
        pattern = re.escape(query).replace(r"\*", ".*").replace(r"\?", ".")
        return re.fullmatch(pattern, value, re.IGNORECASE) is not None
    return value.upper() == query.upper()


def _match_date(value: str, query: str) -> bool:
    """日期匹配：支持单日与 YYYYMMDD-YYYYMMDD 范围。"""
    if not query:
        return True
    if re.fullmatch(r"\d{8}-\d{8}", query):
        start, end = query.split("-", 1)
        return start <= value <= end
    return _match_text(value, query)


class WorklistStore:
    """工作列表存储：每次操作新建 SQLite 连接，避免跨线程共享连接。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    def init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def list_items(self, status: str | None = None) -> list[dict[str, Any]]:
        """按预约时间倒序列出工作项；status 为空时返回全部。"""
        sql = "SELECT * FROM worklist"
        params: list[Any] = []
        if status:
            sql += " WHERE sps_status = ?"
            params.append(status.strip().upper())
        sql += " ORDER BY sps_start_date DESC, sps_start_time DESC, id DESC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM worklist WHERE id = ?", (item_id,)
            ).fetchone()
        return dict(row) if row else None

    def _row_values(
        self, payload: dict[str, Any], base: dict[str, Any] | None = None
    ) -> dict[str, str]:
        """合并请求字段与已有记录，校验并规范化。"""

        def pick(key: str) -> str:
            if key in payload and payload[key] is not None:
                return _text(payload[key])
            return _text(base.get(key, "")) if base else ""

        row = {key: pick(key) for key in _COLUMNS}

        if not row["patient_id"]:
            raise ValueError("患者 ID 不能为空")
        if not row["patient_name"]:
            raise ValueError("患者姓名不能为空")
        row["patient_birth_date"] = _clean_date(row["patient_birth_date"])
        row["sps_start_date"] = _clean_date(row["sps_start_date"])
        if not row["sps_start_date"]:
            raise ValueError("预约日期不能为空")
        row["sps_start_time"] = _clean_time(row["sps_start_time"])

        row["sps_status"] = (row["sps_status"] or "SCHEDULED").upper()
        if row["sps_status"] not in STATUSES:
            raise ValueError(f"未知状态 {row['sps_status']!r}")
        row["modality"] = row["modality"].upper()
        if not row["modality"]:
            raise ValueError("模态不能为空")

        # 新登记时补全检查 UID 与各类编号；编辑时保留已有值。
        row["study_instance_uid"] = row["study_instance_uid"] or generate_uid()
        row["sps_id"] = row["sps_id"] or _generated_id("SPS")
        row["requested_procedure_id"] = (
            row["requested_procedure_id"] or _generated_id("RP")
        )
        row["station_ae"] = row["station_ae"].upper()
        return row

    def add_item(self, payload: dict[str, Any]) -> dict[str, Any]:
        row = self._row_values(payload)
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        columns = ", ".join(_COLUMNS) + ", created_at"
        placeholders = ", ".join("?" for _ in range(len(_COLUMNS) + 1))
        with self._connect() as conn:
            cursor = conn.execute(
                f"INSERT INTO worklist ({columns}) VALUES ({placeholders})",
                tuple(row[key] for key in _COLUMNS) + (created_at,),
            )
            item_id = int(cursor.lastrowid)
        logger.info("worklist item %d registered for %s", item_id, row["patient_id"])
        result = self.get_item(item_id)
        assert result is not None
        return result

    def update_item(self, item_id: int, payload: dict[str, Any]) -> dict[str, Any] | None:
        base = self.get_item(item_id)
        if base is None:
            return None
        row = self._row_values(payload, base)
        assignments = ", ".join(f"{key} = ?" for key in _COLUMNS)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE worklist SET {assignments} WHERE id = ?",
                tuple(row[key] for key in _COLUMNS) + (item_id,),
            )
        logger.info("worklist item %d updated (status %s)", item_id, row["sps_status"])
        return self.get_item(item_id)

    def delete_item(self, item_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM worklist WHERE id = ?", (item_id,))
        return cursor.rowcount > 0

    def match(self, identifier: Dataset) -> list[dict[str, Any]]:
        """按 MWL C-FIND 标识符过滤本地工作项。

        支持 DICOM 的通用匹配（空值）、通配符以及日期范围；
        ScheduledProcedureStep 相关条件只取第一个步骤，与登记页一一对应。
        """
        queries: dict[str, str] = {}
        for keyword, column in _MATCH_KEYS.items():
            value = identifier.get(keyword)
            if value is not None:
                queries[column] = _text(value)

        sps_sequence = identifier.get("ScheduledProcedureStepSequence") or []
        if sps_sequence:
            sps = sps_sequence[0]
            for keyword, column in _MATCH_KEYS.items():
                if keyword in ("PatientID", "PatientName", "AccessionNumber",
                               "StudyInstanceUID", "RequestedProcedureID"):
                    continue
                value = sps.get(keyword)
                if value is not None:
                    queries[column] = _text(value)

        results: list[dict[str, Any]] = []
        for row in self.list_items():
            matched = True
            for column, query in queries.items():
                if not query:
                    continue
                value = _text(row.get(column))
                if column == "sps_start_date":
                    ok = _match_date(value, query)
                else:
                    ok = _match_text(value, query)
                if not ok:
                    matched = False
                    break
            if matched:
                results.append(row)
        return results


def to_dataset(row: dict[str, Any]) -> Dataset:
    """把一条登记记录转换成 MWL C-FIND 响应数据集。"""
    ds = Dataset()
    # 中文姓名用 UTF-8，避免对端按默认字符集解码成乱码。
    ds.SpecificCharacterSet = "ISO_IR 192"
    ds.PatientID = row["patient_id"]
    ds.PatientName = row["patient_name"]
    ds.PatientBirthDate = row["patient_birth_date"]
    ds.PatientSex = row["patient_sex"]
    ds.StudyInstanceUID = row["study_instance_uid"]
    ds.StudyDescription = row["study_description"]
    ds.AccessionNumber = row["accession_number"]
    ds.RequestedProcedureID = row["requested_procedure_id"]
    ds.RequestedProcedureDescription = row["requested_procedure_description"]

    sps = Dataset()
    sps.ScheduledProcedureStepID = row["sps_id"]
    sps.ScheduledProcedureStepDescription = row["sps_description"]
    sps.ScheduledProcedureStepStartDate = row["sps_start_date"]
    sps.ScheduledProcedureStepStartTime = row["sps_start_time"]
    sps.ScheduledProcedureStepStatus = row["sps_status"]
    sps.Modality = row["modality"]
    sps.ScheduledStationAETitle = row["station_ae"]
    sps.ScheduledPerformingPhysicianName = row["performing_physician"]
    ds.ScheduledProcedureStepSequence = [sps]
    return ds


def query(
    destination: Destination,
    remote_aet: str,
    filters: dict[str, str],
    calling_aet: str = "DICOMHUB",
) -> list[dict[str, Any]]:
    """向远端 AE 发送 MWL C-FIND，返回 DICOM JSON 形式的工作项列表。"""
    ae = AE(ae_title=calling_aet)
    ae.add_requested_context(ModalityWorklistInformationFind)

    sps = Dataset()
    # 空值表示通用匹配（只请求返回），非空值作为匹配条件。
    sps.ScheduledStationAETitle = filters.get("station_ae") or None
    sps.ScheduledProcedureStepStartDate = filters.get("date") or None
    sps.Modality = filters.get("modality") or None
    sps.ScheduledProcedureStepStartTime = None
    sps.ScheduledProcedureStepStatus = None
    sps.ScheduledProcedureStepID = None
    sps.ScheduledProcedureStepDescription = None
    sps.ScheduledPerformingPhysicianName = None

    identifier = Dataset()
    identifier.PatientID = filters.get("patient_id") or None
    identifier.PatientName = None
    identifier.AccessionNumber = None
    identifier.StudyInstanceUID = None
    identifier.RequestedProcedureID = None
    identifier.ScheduledProcedureStepSequence = [sps]

    assoc = ae.associate(destination.host, destination.port, ae_title=remote_aet or "ANY-SCP")
    if not assoc.is_established:
        raise RuntimeError(f"association rejected by {destination.host}:{destination.port}")

    matches: list[dict[str, Any]] = []
    try:
        for status, dataset in assoc.send_c_find(
            identifier, ModalityWorklistInformationFind
        ):
            if status is None:
                break
            code = int(getattr(status, "Status", 0) or 0)
            if code in (PENDING, PENDING_WARNING) and dataset is not None:
                matches.append(dataset.to_json_dict())
    finally:
        assoc.release()

    logger.info(
        "MWL C-FIND on %s:%d returned %d item(s)",
        destination.host,
        destination.port,
        len(matches),
    )
    return matches


def build_router(settings: Settings, store: WorklistStore) -> APIRouter:
    """工作列表接口：本机登记 CRUD 与远端 MWL 查询。"""
    router = APIRouter(prefix="/api/worklist", tags=["worklist"])

    @router.get("")
    def list_worklist(status: str = "") -> dict[str, Any]:
        items = store.list_items(status or None)
        return {"count": len(items), "items": items}

    @router.post("")
    def create_item(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return store.add_item(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/{item_id}")
    def update_item(item_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            item = store.update_item(item_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="工作项不存在")
        return item

    @router.delete("/{item_id}")
    def delete_item(item_id: int) -> dict[str, Any]:
        if not store.delete_item(item_id):
            raise HTTPException(status_code=404, detail="工作项不存在")
        return {"deleted": item_id}

    @router.post("/query")
    def query_remote(payload: dict[str, Any]) -> dict[str, Any]:
        raw_source = payload.get("source")
        source = str(raw_source or "").strip().upper()
        destination = settings.destinations.get(source)
        if destination is None:
            raise HTTPException(status_code=400, detail=f"unknown source {raw_source!r}")

        filters = {
            "date": str(payload.get("date") or "").strip(),
            "station_ae": str(payload.get("station_ae") or "").strip(),
            "modality": str(payload.get("modality") or "").strip(),
            "patient_id": str(payload.get("patient_id") or "").strip(),
        }
        try:
            matches = query(
                destination,
                source,
                filters,
                calling_aet=settings.ae_title,
            )
        except Exception as exc:  # 关联被拒、超时等都属于上游不可用
            logger.exception("MWL C-FIND on %s failed", source)
            raise HTTPException(status_code=502, detail=f"查询工作列表失败：{exc}") from exc

        return {"source": source, "count": len(matches), "matches": matches}

    return router
