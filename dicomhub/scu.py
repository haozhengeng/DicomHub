"""C-STORE SCU：把本地实例主动推送到远端 AE（模拟 DICOM 客户端发送）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from pydicom import Dataset
from pydicom.dataset import FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom import AE

from .dicomio import read_dataset

logger = logging.getLogger(__name__)

# DIMSE 状态码：0x0000 成功；B000/B006/B007 属于警告（对方接收但做过强制转换）。
SUCCESS = 0x0000
WARNING_CODES = frozenset({0xB000, 0xB006, 0xB007})


@dataclass
class InstanceResult:
    """单个实例的 C-STORE 结果。"""

    path: str
    sop_instance_uid: str
    status: int | None

    @property
    def outcome(self) -> str:
        """把状态码归类成 success/warning/failed，便于统计与展示。"""
        if self.status == SUCCESS:
            return "success"
        if self.status in WARNING_CODES:
            return "warning"
        return "failed"


@dataclass
class SendResult:
    """一次发送的汇总结果；import 失败等协议错误会直接抛异常。"""

    sent: int = 0
    warning: int = 0
    failed: int = 0
    items: list[InstanceResult] = field(default_factory=list)


def _normalize(ds: Dataset, path: Path) -> None:
    """补全发送所需的 File Meta，缺失时用数据集自身的 SOP 字段兜底。"""
    meta = getattr(ds, "file_meta", None)
    if meta is None:
        meta = FileMetaDataset()
    if not getattr(meta, "MediaStorageSOPClassUID", None):
        if not ds.get("SOPClassUID"):
            raise ValueError(f"{path} 缺少 SOPClassUID，无法发送")
        meta.MediaStorageSOPClassUID = ds.SOPClassUID
    if not getattr(meta, "MediaStorageSOPInstanceUID", None):
        if not ds.get("SOPInstanceUID"):
            raise ValueError(f"{path} 缺少 SOPInstanceUID，无法发送")
        meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    if not getattr(meta, "TransferSyntaxUID", None):
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta = meta


def send(
    host: str,
    port: int,
    called_ae: str,
    paths: list[str | Path],
    calling_aet: str = "DICOMHUB",
) -> SendResult:
    """把 ``paths`` 中的 DICOM 文件逐个 C-STORE 推送到目标 AE。

    所有实例共用一条关联：按实例用到的 SOP Class/传输语法协商表示上下文。
    单个实例失败只记录状态，不中断后续发送。
    """
    if not paths:
        raise ValueError("no DICOM files to send")

    datasets: list[tuple[Path, Dataset]] = []
    for raw in paths:
        path = Path(raw)
        ds = read_dataset(path)
        _normalize(ds, path)
        datasets.append((path, ds))

    # 去重后加入请求上下文；同一 SOP Class 的不同传输语法要分别协商。
    contexts = {
        (
            str(ds.file_meta.MediaStorageSOPClassUID),
            str(ds.file_meta.TransferSyntaxUID),
        )
        for _, ds in datasets
    }
    ae = AE(ae_title=calling_aet)
    for sop_class, transfer_syntax in sorted(contexts):
        ae.add_requested_context(sop_class, transfer_syntax)

    assoc = ae.associate(host, port, ae_title=called_ae or "ANY-SCP")
    if not assoc.is_established:
        raise RuntimeError(f"association rejected by {host}:{port}")

    result = SendResult()
    try:
        for path, ds in datasets:
            # 没有匹配的表示上下文时 pynetdicom 返回 None，按失败计。
            status = assoc.send_c_store(ds)
            code = None if status is None else int(status.get("Status") or 0)
            item = InstanceResult(str(path), str(ds.SOPInstanceUID), code)
            result.items.append(item)

            if item.outcome == "success":
                result.sent += 1
            elif item.outcome == "warning":
                result.warning += 1
            else:
                result.failed += 1
                logger.warning(
                    "C-STORE %s to %s:%d finished with status 0x%04X",
                    item.sop_instance_uid,
                    host,
                    port,
                    code or 0,
                )
    finally:
        # 无论发送结果如何都要释放关联，避免占用对端连接。
        assoc.release()

    logger.info(
        "C-STORE to %s:%d finished: %d sent, %d warning, %d failed",
        host,
        port,
        result.sent,
        result.warning,
        result.failed,
    )
    return result
