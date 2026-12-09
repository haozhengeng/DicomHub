"""C-GET SCU：从远端 PACS 拉取实例并写入本地存储。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from pydicom.dataset import Dataset
from pynetdicom import AE, StoragePresentationContexts, evt
from pynetdicom.presentation import build_role
from pynetdicom.sop_class import (
    PatientRootQueryRetrieveInformationModelGet,
    StudyRootQueryRetrieveInformationModelGet,
)

from .config import Destination
from .storage import InstanceStore

logger = logging.getLogger(__name__)

# C-GET 的中间响应状态码。
PENDING = 0xFF00

# C-GET 可用的层级，以及每层至少要提供一个的过滤条件。
# 缺少唯一定位条件时会退化成全量检索，因此在入口处拦截。
REQUIRED_FILTERS = {
    "PATIENT": ("PatientID",),
    "STUDY": ("StudyInstanceUID", "PatientID"),
    "SERIES": ("SeriesInstanceUID",),
    "IMAGE": ("SOPInstanceUID",),
}


def validate_filters(level: str, filters: dict[str, str]) -> None:
    """校验层级合法，且至少提供一个能唯一定位的过滤条件。"""
    level = level.upper()
    if level not in REQUIRED_FILTERS:
        raise ValueError(f"invalid level {level!r}")
    if not any(filters.get(keyword) for keyword in REQUIRED_FILTERS[level]):
        required = ", ".join(REQUIRED_FILTERS[level])
        raise ValueError(f"level {level} requires one of: {required}")


def default_model(level: str) -> str:
    """Patient Root 模型仅支持患者层级，其余层级统一使用 Study Root。"""
    if level.upper() == "PATIENT":
        return PatientRootQueryRetrieveInformationModelGet
    return StudyRootQueryRetrieveInformationModelGet


def build_identifier(level: str, filters: dict[str, str]) -> Dataset:
    """按层级和过滤条件构造 C-GET 的 Identifier 数据集。"""
    identifier = Dataset()
    identifier.QueryRetrieveLevel = level.upper()
    # 只写入非空条件：空的 DICOM 属性在匹配时表示“任意值”。
    for keyword, value in filters.items():
        if value:
            setattr(identifier, keyword, value)
    return identifier


@dataclass
class RetrieveResult:
    """一次 C-GET 的最终状态与子操作计数汇总。"""

    status: int | None = None  # 对端返回的最终 DIMSE 状态码
    completed: int = 0  # 对端统计的成功子操作数
    failed: int = 0  # 失败子操作数
    warning: int = 0  # 带警告的子操作数
    remaining: int = 0  # 尚未处理的子操作数
    received: int = 0  # 本地实际收到并入库的实例数


def pull(
    store: InstanceStore,
    source: Destination,
    identifier: Dataset,
    calling_aet: str = "DICOMHUB",
    called_aet: str = "",
    model: str | None = None,
    on_instance: Callable[[str], None] | None = None,
) -> RetrieveResult:
    """执行一次 C-GET，并把对端回传的实例全部写入本地存储。

    ``on_instance`` 会在每个实例成功入库后回调，用于上层更新进度。
    """
    level = str(identifier.QueryRetrieveLevel or "").upper()
    # 未指定信息模型时，按层级选择默认模型。
    model = model or default_model(level)
    result = RetrieveResult()

    ae = AE(ae_title=calling_aet)
    # 必须请求全部 Storage 上下文：对端是通过本关联上的 C-STORE 子操作
    # 回传匹配结果的，缺少对应上下文就收不到实例。
    ae.requested_contexts = StoragePresentationContexts
    ae.add_requested_context(model)

    # 还需要为这些 Storage 上下文向对端申请 SCP 角色，允许它在本关联上
    # 发起 C-STORE 子操作；不申请时对端通常返回 0xA702（无合适上下文）。
    ext_neg = [
        build_role(context.abstract_syntax, scp_role=True)
        for context in StoragePresentationContexts
    ]

    def handle_store(event: Any) -> int:
        # 对端通过 C-STORE 子操作回传的实例，直接落盘并计数。
        dataset = event.dataset
        dataset.file_meta = event.file_meta
        try:
            store.save(dataset)
        except Exception:
            logger.exception(
                "C-GET could not store SOP instance %s",
                dataset.get("SOPInstanceUID"),
            )
            # 返回 0xC000，对端会把该子操作计入 NumberOfFailedSuboperations。
            return 0xC000
        # 统计本地成功入库数，并通知上层刷新进度。
        result.received += 1
        if on_instance is not None:
            on_instance(str(dataset.SOPInstanceUID))
        return 0x0000

    # called_aet 为空时使用 "ANY-SCP"，接受对端实际返回的 AE 标题。
    assoc = ae.associate(
        source.host,
        source.port,
        ae_title=called_aet or "ANY-SCP",
        ext_neg=ext_neg,
        evt_handlers=[(evt.EVT_C_STORE, handle_store)],
    )
    if not assoc.is_established:
        raise RuntimeError(
            f"association rejected by {source.host}:{source.port}"
        )

    try:
        # 逐条消费 C-GET 响应：PENDING 响应带最新的子操作计数，最后一个
        # 非 PENDING 响应才是最终状态，因此循环内不断覆盖为最新值。
        for status, _ in assoc.send_c_get(identifier, model):
            # status 为 None 表示关联中断，直接结束。
            if status is None:
                break
            # 非状态响应（如返回的 Identifier）没有 Status 字段。
            if "Status" not in status:
                continue
            result.status = status.Status
            # NumberOf*Suboperations 是对端给出的累计计数，不是增量。
            result.completed = int(status.get("NumberOfCompletedSuboperations") or 0)
            result.failed = int(status.get("NumberOfFailedSuboperations") or 0)
            result.warning = int(status.get("NumberOfWarningSuboperations") or 0)
            result.remaining = int(status.get("NumberOfRemainingSuboperations") or 0)
    finally:
        # 无论成功与否都释放关联，避免占用对端连接。
        assoc.release()

    logger.info(
        "C-GET from %s:%d finished with status 0x%04X, received %d instance(s)",
        source.host,
        source.port,
        result.status or 0,
        result.received,
    )
    return result
