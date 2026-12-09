"""C-FIND / C-MOVE SCU：查询远端 PACS 并让对端主动推送检查。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydicom.dataset import Dataset
from pynetdicom import AE
from pynetdicom.sop_class import (
    PatientRootQueryRetrieveInformationModelFind,
    PatientRootQueryRetrieveInformationModelMove,
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelMove,
    Verification,
)

from .config import Destination, Settings
from .dicomio import os_path
from .retrieve import build_identifier, validate_filters
from .scu import send as send_instances
from .storage import InstanceStore

logger = logging.getLogger(__name__)

# C-FIND 的中间响应：PENDING 表示还有后续结果。
PENDING = 0xFF00
PENDING_WARNING = 0xFF01

# 每个层级希望在结果中带回的属性。空值表示“仅请求返回”，不参与匹配，
# 这样查询结果才能直接用于展示和后续推送。
RETURN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "PATIENT": (
        "PatientName",
        "PatientID",
        "PatientBirthDate",
        "PatientSex",
    ),
    "STUDY": (
        "PatientID",
        "PatientName",
        "StudyInstanceUID",
        "StudyDate",
        "StudyTime",
        "StudyDescription",
        "AccessionNumber",
        "StudyID",
        "Modality",
        "NumberOfStudyRelatedSeries",
        "NumberOfStudyRelatedInstances",
    ),
    "SERIES": (
        "PatientID",
        "PatientName",
        "StudyInstanceUID",
        "SeriesInstanceUID",
        "Modality",
        "SeriesNumber",
        "SeriesDescription",
        "NumberOfSeriesRelatedInstances",
    ),
    "IMAGE": (
        "PatientID",
        "StudyInstanceUID",
        "SeriesInstanceUID",
        "SOPInstanceUID",
        "SOPClassUID",
        "InstanceNumber",
    ),
}


def default_find_model(level: str) -> str:
    """Patient Root 只用于患者层级，其余层级统一使用 Study Root。"""
    if level.upper() == "PATIENT":
        return PatientRootQueryRetrieveInformationModelFind
    return StudyRootQueryRetrieveInformationModelFind


def default_move_model(level: str) -> str:
    """C-MOVE 的信息模型选择规则与 C-FIND 一致。"""
    if level.upper() == "PATIENT":
        return PatientRootQueryRetrieveInformationModelMove
    return StudyRootQueryRetrieveInformationModelMove


def build_find_identifier(level: str, filters: dict[str, str]) -> Dataset:
    """构造 C-FIND 的 Identifier：匹配条件 + 空值的返回键。"""
    identifier = build_identifier(level, filters)
    for keyword in RETURN_KEYWORDS.get(level.upper(), ()):
        if identifier.get(keyword) is None:
            # None 表示零长度，即只请求返回、不作为匹配条件。
            setattr(identifier, keyword, None)
    return identifier


@dataclass
class FindResult:
    """一次 C-FIND 的最终状态与匹配结果（DICOM JSON 模型）。"""

    status: int | None = None
    matches: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MoveResult:
    """一次 C-MOVE 的最终状态与对端报告的子操作计数。"""

    status: int | None = None
    completed: int = 0
    failed: int = 0
    warning: int = 0
    remaining: int = 0


def find(
    source: Destination,
    remote_aet: str,
    identifier: Dataset,
    calling_aet: str = "DICOMHUB",
    model: str | None = None,
) -> FindResult:
    """在远端 PACS 上执行 C-FIND，返回全部匹配结果。"""
    level = str(identifier.QueryRetrieveLevel or "").upper()
    model = model or default_find_model(level)
    result = FindResult()

    ae = AE(ae_title=calling_aet)
    ae.add_requested_context(model)
    assoc = ae.associate(source.host, source.port, ae_title=remote_aet or "ANY-SCP")
    if not assoc.is_established:
        raise RuntimeError(f"association rejected by {source.host}:{source.port}")

    try:
        for status, dataset in assoc.send_c_find(identifier, model):
            # status 为 None 表示关联中断，直接结束。
            if status is None:
                break
            code = int(getattr(status, "Status", 0) or 0)
            if code in (PENDING, PENDING_WARNING) and dataset is not None:
                # 转成 DICOM JSON，前端可直接复用现有的 tag 解析逻辑。
                result.matches.append(dataset.to_json_dict())
                continue
            result.status = code
    finally:
        # 无论成功与否都释放关联，避免占用对端连接。
        assoc.release()

    logger.info(
        "C-FIND on %s:%d finished with status 0x%04X, %d match(es)",
        source.host,
        source.port,
        result.status or 0,
        len(result.matches),
    )
    return result


def echo(
    source: Destination,
    remote_aet: str,
    calling_aet: str = "DICOMHUB",
) -> int | None:
    """向远端 AE 发送 C-ECHO，返回 DIMSE 状态码（0x0000 表示连通）。"""
    ae = AE(ae_title=calling_aet)
    ae.add_requested_context(Verification)
    assoc = ae.associate(source.host, source.port, ae_title=remote_aet or "ANY-SCP")
    if not assoc.is_established:
        raise RuntimeError(f"association rejected by {source.host}:{source.port}")

    try:
        status = assoc.send_c_echo()
        # status 为 None 表示关联中断，无法得到明确状态。
        code = None if status is None else int(status.get("Status") or 0)
    finally:
        # 无论成功与否都释放关联，避免占用对端连接。
        assoc.release()

    logger.info(
        "C-ECHO to %s:%d finished with status 0x%04X",
        source.host,
        source.port,
        code or 0,
    )
    return code


def move(
    source: Destination,
    remote_aet: str,
    identifier: Dataset,
    destination_aet: str,
    calling_aet: str = "DICOMHUB",
    model: str | None = None,
) -> MoveResult:
    """请求远端 PACS 把匹配实例 C-MOVE 推送到 ``destination_aet``。

    远端 PACS 需要事先登记 ``destination_aet`` 对应的地址与端口；
    推送目标可以是本机 SCP，也可以是第三方节点。
    """
    level = str(identifier.QueryRetrieveLevel or "").upper()
    model = model or default_move_model(level)
    result = MoveResult()

    ae = AE(ae_title=calling_aet)
    ae.add_requested_context(model)
    assoc = ae.associate(source.host, source.port, ae_title=remote_aet or "ANY-SCP")
    if not assoc.is_established:
        raise RuntimeError(f"association rejected by {source.host}:{source.port}")

    try:
        # C-MOVE 由对端向目标 AE 建立子关联，本端只接收进度响应。
        for status, _ in assoc.send_c_move(identifier, destination_aet, model):
            if status is None:
                break
            if "Status" not in status:
                continue
            result.status = status.Status
            # NumberOf*Suboperations 是对端给出的累计计数，不是增量。
            result.completed = int(status.get("NumberOfCompletedSuboperations") or 0)
            result.failed = int(status.get("NumberOfFailedSuboperations") or 0)
            result.warning = int(status.get("NumberOfWarningSuboperations") or 0)
            result.remaining = int(status.get("NumberOfRemainingSuboperations") or 0)
    finally:
        assoc.release()

    logger.info(
        "C-MOVE from %s:%d to %s finished with status 0x%04X, %d completed",
        source.host,
        source.port,
        destination_aet,
        result.status or 0,
        result.completed,
    )
    return result


def build_router(settings: Settings, store: InstanceStore) -> APIRouter:
    """构造远端接口：C-FIND、C-ECHO 与本地实例 C-STORE 发送。"""
    router = APIRouter(prefix="/api/remote", tags=["remote"])

    @router.post("/find")
    def find_remote(payload: dict[str, Any]) -> dict[str, Any]:
        # 来源必须是已配置的 destinations；未知来源直接 400。
        raw_source = payload.get("source")
        source = str(raw_source or "").strip().upper()
        destination = settings.destinations.get(source)
        if destination is None:
            raise HTTPException(status_code=400, detail=f"unknown source {raw_source!r}")

        level = str(payload.get("level") or "STUDY").strip().upper()
        filters = payload.get("filters") or {}
        if not isinstance(filters, dict):
            raise HTTPException(status_code=400, detail="filters must be an object")
        # 丢弃空条件并统一转字符串，与任务队列的校验保持一致。
        clean = {
            keyword: str(value) for keyword, value in filters.items() if value
        }
        try:
            validate_filters(level, clean)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        identifier = build_find_identifier(level, clean)
        try:
            result = find(
                destination,
                source,
                identifier,
                calling_aet=settings.ae_title,
            )
        except Exception as exc:  # 关联被拒、超时等都属于上游不可用
            logger.exception("C-FIND on %s failed", source)
            raise HTTPException(
                status_code=502, detail=f"查询远端失败：{exc}"
            ) from exc

        return {
            "source": source,
            "level": level,
            "status": None if result.status is None else f"0x{result.status:04X}",
            "count": len(result.matches),
            "matches": result.matches,
        }

    @router.post("/echo")
    def echo_remote(payload: dict[str, Any]) -> dict[str, Any]:
        # 连通性检测：向已配置的来源发送 C-ECHO。
        raw_source = payload.get("source")
        source = str(raw_source or "").strip().upper()
        destination = settings.destinations.get(source)
        if destination is None:
            raise HTTPException(status_code=400, detail=f"unknown source {raw_source!r}")

        try:
            status = echo(destination, source, calling_aet=settings.ae_title)
        except Exception as exc:  # 关联被拒、超时等都属于上游不可用
            logger.exception("C-ECHO to %s failed", source)
            raise HTTPException(
                status_code=502, detail=f"连通性检测失败：{exc}"
            ) from exc

        return {
            "source": source,
            "ok": status == 0x0000,
            "status": None if status is None else f"0x{status:04X}",
        }

    @router.post("/send")
    def send_to_remote(payload: dict[str, Any]) -> dict[str, Any]:
        """把本地某个检查或序列以 C-STORE 推送到已配置的目标 PACS。"""
        raw_source = payload.get("source")
        source = str(raw_source or "").strip().upper()
        destination = settings.destinations.get(source)
        if destination is None:
            raise HTTPException(status_code=400, detail=f"unknown source {raw_source!r}")

        level = str(payload.get("level") or "STUDY").strip().upper()
        if level not in ("STUDY", "SERIES"):
            raise HTTPException(status_code=400, detail="level 必须是 STUDY 或 SERIES")

        study_uid = str(payload.get("study_uid") or "").strip()
        if not study_uid:
            raise HTTPException(status_code=400, detail="缺少 study_uid")
        series_uid = str(payload.get("series_uid") or "").strip() or None
        if level == "SERIES" and not series_uid:
            raise HTTPException(status_code=400, detail="SERIES 层级需要 series_uid")

        rows = store.instances(study_uid, series_uid)
        paths = [
            row["file_path"]
            for row in rows
            if row.get("file_path") and Path(os_path(row["file_path"])).is_file()
        ]
        if not paths:
            raise HTTPException(status_code=404, detail="本地没有可发送的实例")

        try:
            result = send_instances(
                destination.host,
                destination.port,
                source,
                paths,
                calling_aet=settings.ae_title,
            )
        except Exception as exc:  # 关联被拒、超时、读文件失败等
            logger.exception("C-STORE to %s failed", source)
            raise HTTPException(
                status_code=502, detail=f"发送失败：{exc}"
            ) from exc

        return {
            "source": source,
            "level": level,
            "total": len(paths),
            "sent": result.sent,
            "warning": result.warning,
            "failed": result.failed,
            "items": [
                {
                    "sop_instance_uid": item.sop_instance_uid,
                    "outcome": item.outcome,
                    "status": f"0x{(item.status or 0):04X}",
                }
                for item in result.items
            ],
        }

    return router
