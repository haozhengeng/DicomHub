"""标签编辑与批量处理：标签增删改、转图、转码、匿名化、原始像素转 DICOM。"""

from __future__ import annotations

import io
import logging
import re
import secrets
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydicom import Dataset
from pydicom.dataset import FileMetaDataset
from pydicom.tag import Tag
from pydicom.uid import (
    ExplicitVRLittleEndian,
    SecondaryCaptureImageStorage,
)

from .deid import anonymize
from .dicomio import frame_count, os_path, read_dataset, to_pil_image
from .storage import InstanceStore
from .transcode import ensure_available, target_uid, transcode

logger = logging.getLogger(__name__)

# 这些 VR 的内容是二进制块或序列，前端不做行内编辑。
_READONLY_VRS = {"OB", "OW", "OF", "OD", "OL", "OV", "UN", "SQ"}

# 允许新增/修改的常规 VR。
_EDITABLE_VRS = {
    "AE", "AS", "CS", "DA", "DS", "DT", "FD", "FL", "IS", "LO", "LT",
    "PN", "SH", "SL", "SS", "ST", "TM", "UC", "UI", "UL", "UR", "US",
    "UT", "SV", "UV",
}

# SOP 身份字段不允许修改，否则索引主键与实例文件会失去一致性。
_PROTECTED_SET = {"00080018", "00080016"}
# 这些标签删除后会破坏实例完整性。
_PROTECTED_DELETE = _PROTECTED_SET | {
    "0020000D",
    "0020000E",
    "7FE00010",
    "7FE00008",
    "7FE00009",
}

_TAG_RE = re.compile(r"^[0-9A-Fa-f]{8}$")


def _short_uid() -> str:
    """生成较短的合法 UID，避免长 UID 把 Windows 落盘路径推过 260 字符。"""
    return f"1.2.826.0.1.3680043.10.{secrets.randbelow(9 * 10**19) + 10**19}"


def _load(store: InstanceStore, sop_uid: str) -> tuple[dict[str, Any], Dataset]:
    """读取索引记录与 DICOM 文件，缺失时返回 404。"""
    record = store.get_instance(sop_uid)
    if record is None:
        raise HTTPException(status_code=404, detail="instance not found")
    path = Path(record["file_path"])
    if not Path(os_path(path)).is_file():
        raise HTTPException(status_code=404, detail="file missing on disk")
    return record, read_dataset(path)


def _format_value(elem) -> str:
    """把元素值转成可展示的一行文本；序列和二进制只给摘要。"""
    if elem.VR == "SQ":
        return f"序列（{len(elem.value)} 项）"
    if elem.VR in _READONLY_VRS:
        return f"<{len(elem.value)} 字节>"
    value = elem.value
    if isinstance(value, (list, tuple)):
        return "\\".join(str(item) for item in value)
    return str(value)


def _describe_tags(record: dict[str, Any], ds: Dataset) -> dict:
    """组装标签浏览接口的响应。"""
    tags = []
    for elem in sorted(ds, key=lambda item: item.tag):
        tag = f"{elem.tag.group:04X}{elem.tag.element:04X}"
        tags.append(
            {
                "tag": tag,
                "keyword": elem.keyword,
                "name": elem.name,
                "vr": elem.VR,
                "value": _format_value(elem),
                "editable": (
                    elem.VR not in _READONLY_VRS and tag not in _PROTECTED_SET
                ),
                "deletable": tag not in _PROTECTED_DELETE,
            }
        )

    syntax = str(getattr(ds.file_meta, "TransferSyntaxUID", "") or "")
    return {
        "sop_instance_uid": str(record["sop_instance_uid"]),
        "study_uid": str(record["study_uid"]),
        "series_uid": str(record["series_uid"]),
        "transfer_syntax": syntax,
        "tags": tags,
    }


def _parse_tag(value: Any) -> str:
    """校验并规范化 8 位十六进制标签。"""
    tag = str(value or "").strip().upper()
    if not _TAG_RE.match(tag):
        raise HTTPException(status_code=400, detail=f"invalid tag {value!r}")
    if tag.startswith("0002"):
        raise HTTPException(status_code=400, detail="file meta tags are read-only")
    return tag


def _numbered(vr: str, text: str):
    """按 VR 解析数值；多值用反斜杠分隔。"""
    converter = int if vr in {"US", "SS", "UL", "SL", "UV", "SV", "IS"} else float
    try:
        values = [converter(item.strip()) for item in text.split("\\")]
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"value {text!r} is not valid for VR {vr}"
        ) from exc
    return values[0] if len(values) == 1 else values


def _coerce(vr: str, text: str):
    """把表单字符串转换成与 VR 匹配的 Python 值。"""
    if vr in {"US", "SS", "UL", "SL", "UV", "SV", "IS", "DS", "FL", "FD"}:
        if not text.strip():
            raise HTTPException(status_code=400, detail=f"VR {vr} requires a numeric value")
        return _numbered(vr, text)
    return text


def _apply_changes(ds: Dataset, changes: list[dict[str, Any]]) -> None:
    """按顺序应用 set/delete 变更；标签只做基础合法性校验。"""
    for change in changes:
        action = str(change.get("action") or "").strip().lower()
        tag = _parse_tag(change.get("tag"))

        if action == "delete":
            if tag in _PROTECTED_DELETE:
                raise HTTPException(
                    status_code=400, detail=f"tag {tag} cannot be deleted"
                )
            if Tag(int(tag, 16)) in ds:
                del ds[Tag(int(tag, 16))]
            continue

        if action != "set":
            raise HTTPException(
                status_code=400, detail=f"unknown action {change.get('action')!r}"
            )
        if tag in _PROTECTED_SET:
            raise HTTPException(
                status_code=400, detail=f"tag {tag} is read-only"
            )

        text = "" if change.get("value") is None else str(change.get("value"))
        tag_obj = Tag(int(tag, 16))
        if tag_obj in ds:
            elem = ds[tag_obj]
            if elem.VR in _READONLY_VRS:
                raise HTTPException(
                    status_code=400, detail=f"VR {elem.VR} is read-only"
                )
            elem.value = _coerce(elem.VR, text)
        else:
            vr = str(change.get("vr") or "").strip().upper()
            if vr not in _EDITABLE_VRS:
                raise HTTPException(
                    status_code=400, detail=f"VR {vr!r} cannot be added"
                )
            ds.add_new(tag_obj, vr, _coerce(vr, text))


def _select(
    store: InstanceStore, study_uid: Any, series_uid: Any
) -> list[dict[str, Any]]:
    """按检查/序列选出待处理实例；空选择返回 400，无实例返回 404。"""
    study = str(study_uid or "").strip()
    if not study:
        raise HTTPException(status_code=400, detail="study_uid is required")
    series = str(series_uid or "").strip() or None
    records = store.instances(study, series)
    if not records:
        raise HTTPException(status_code=404, detail="no instances matched")
    return records


def build_router(store: InstanceStore) -> APIRouter:
    """构造标签编辑与批处理路由。"""
    router = APIRouter()

    @router.get("/api/instances/{sop_instance_uid}/tags")
    def instance_tags(sop_instance_uid: str) -> dict:
        record, ds = _load(store, sop_instance_uid)
        return _describe_tags(record, ds)

    @router.put("/api/instances/{sop_instance_uid}/tags")
    def update_tags(sop_instance_uid: str, payload: dict[str, Any]) -> dict:
        changes = payload.get("changes")
        if not isinstance(changes, list) or not changes:
            raise HTTPException(status_code=400, detail="changes must be a non-empty list")

        record, ds = _load(store, sop_instance_uid)
        _apply_changes(ds, changes)
        store.update(ds, record)

        updated = store.get_instance(sop_instance_uid)
        if updated is None:
            raise HTTPException(status_code=500, detail="instance disappeared after update")
        return _describe_tags(updated, read_dataset(updated["file_path"]))

    @router.post("/api/batch/transcode")
    def batch_transcode(payload: dict[str, Any]) -> dict:
        target = str(payload.get("target") or "").strip()
        try:
            target_uid(target)
            ensure_available(target)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        records = _select(store, payload.get("study_uid"), payload.get("series_uid"))
        processed = 0
        failed: list[str] = []
        for record in records:
            try:
                ds = read_dataset(record["file_path"])
                transcode(ds, target)
                store.update(ds, record)
                processed += 1
            except Exception as exc:  # noqa: BLE001 - 单个实例失败不应中断整批
                logger.exception("transcode failed for %s", record["sop_instance_uid"])
                failed.append(f"{record['sop_instance_uid']}: {exc}")

        return {"target": target, "processed": processed, "failed": failed}

    @router.post("/api/batch/anonymize")
    def batch_anonymize(payload: dict[str, Any]) -> dict:
        name = str(payload.get("name") or "ANONYMOUS")
        records = _select(store, payload.get("study_uid"), payload.get("series_uid"))
        processed = 0
        failed: list[str] = []
        for record in records:
            try:
                ds = read_dataset(record["file_path"])
                anonymize(ds, name)
                store.update(ds, record)
                processed += 1
            except Exception as exc:  # noqa: BLE001
                logger.exception("anonymize failed for %s", record["sop_instance_uid"])
                failed.append(f"{record['sop_instance_uid']}: {exc}")

        return {"name": name, "processed": processed, "failed": failed}

    @router.post("/api/batch/convert")
    def batch_convert(payload: dict[str, Any]) -> Response:
        fmt = str(payload.get("format") or "png").strip().lower()
        if fmt not in {"png", "jpeg"}:
            raise HTTPException(status_code=400, detail="format must be png or jpeg")

        records = _select(store, payload.get("study_uid"), payload.get("series_uid"))
        buffer = io.BytesIO()
        count = 0
        failed: list[str] = []
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for record in records:
                try:
                    ds = read_dataset(record["file_path"])
                    for frame in range(frame_count(ds)):
                        image = to_pil_image(ds, frame)
                        if fmt == "jpeg":
                            image = image.convert("RGB")
                        image_buffer = io.BytesIO()
                        if fmt == "png":
                            image.save(image_buffer, format="PNG")
                        else:
                            image.save(image_buffer, format="JPEG", quality=90)
                        name = f"{record['series_uid']}/{record['sop_instance_uid']}_{frame}.{fmt}"
                        archive.writestr(name, image_buffer.getvalue())
                        count += 1
                        if count > 2000:
                            raise HTTPException(
                                status_code=413,
                                detail="too many frames; narrow the selection",
                            )
                except HTTPException:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.exception("convert failed for %s", record["sop_instance_uid"])
                    failed.append(f"{record['sop_instance_uid']}: {exc}")

        if count == 0:
            raise HTTPException(status_code=409, detail="no convertible images in selection")

        headers = {
            "Content-Disposition": 'attachment; filename="dicom-images.zip"',
            "X-Image-Count": str(count),
            "X-Failed-Count": str(len(failed)),
        }
        return Response(
            content=buffer.getvalue(),
            media_type="application/zip",
            headers=headers,
        )

    @router.post("/api/images/to-dicom")
    async def image_to_dicom(
        request: Request,
        rows: int = Query(..., gt=0),
        columns: int = Query(..., gt=0),
        bits_allocated: int = Query(16),
        pixel_representation: int = Query(0),
        samples_per_pixel: int = Query(1),
        photometric: str = Query("MONOCHROME2"),
        byte_order: str = Query("little"),
        patient_id: str = Query(""),
        patient_name: str = Query(""),
        modality: str = Query("OT"),
        study_description: str = Query(""),
        series_description: str = Query(""),
        study_instance_uid: str = Query(""),
        series_instance_uid: str = Query(""),
    ) -> dict:
        """把上传的原始像素字节封装成一个（可多帧）DICOM 实例并入库。"""
        if bits_allocated not in (8, 16):
            raise HTTPException(status_code=400, detail="bits_allocated must be 8 or 16")
        if pixel_representation not in (0, 1):
            raise HTTPException(status_code=400, detail="pixel_representation must be 0 or 1")
        if samples_per_pixel not in (1, 3):
            raise HTTPException(status_code=400, detail="samples_per_pixel must be 1 or 3")

        photo = photometric.strip().upper()
        if samples_per_pixel == 3:
            if photo != "RGB" or bits_allocated != 8:
                raise HTTPException(
                    status_code=400,
                    detail="RGB input requires 8-bit samples and RGB photometric",
                )
        elif photo not in {"MONOCHROME1", "MONOCHROME2"}:
            raise HTTPException(
                status_code=400, detail="photometric must be MONOCHROME1 or MONOCHROME2"
            )

        data = await request.body()
        frame_size = rows * columns * samples_per_pixel * (bits_allocated // 8)
        if frame_size <= 0 or len(data) % frame_size:
            raise HTTPException(
                status_code=400,
                detail=f"pixel data size {len(data)} is not a multiple of frame size {frame_size}",
            )
        frames = len(data) // frame_size
        if frames <= 0:
            raise HTTPException(status_code=400, detail="empty pixel data")
        if frames > 1000:
            raise HTTPException(status_code=413, detail="too many frames (limit 1000)")

        # 统一转成小端，DICOM 文件使用 Explicit VR Little Endian。
        if bits_allocated == 16 and byte_order.strip().lower().startswith("b"):
            dtype = ">u2" if pixel_representation == 0 else ">i2"
            array = np.frombuffer(data, dtype=dtype)
            data = array.astype(array.dtype.newbyteorder("<")).tobytes()

        now = datetime.now()
        sop_uid = _short_uid()
        study_uid = study_instance_uid.strip() or _short_uid()
        series_uid = series_instance_uid.strip() or _short_uid()

        ds = Dataset()
        ds.file_meta = FileMetaDataset()
        ds.file_meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
        ds.file_meta.MediaStorageSOPInstanceUID = sop_uid
        ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds.file_meta.ImplementationClassUID = "1.2.826.0.1.3680043.10.999"
        ds.file_meta.ImplementationVersionName = "DICOMHUB"

        ds.SOPClassUID = SecondaryCaptureImageStorage
        ds.SOPInstanceUID = sop_uid
        ds.PatientName = patient_name.strip() or "ANONYMOUS"
        ds.PatientID = patient_id.strip() or "UNKNOWN"
        ds.PatientBirthDate = ""
        ds.PatientSex = ""
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.FrameOfReferenceUID = _short_uid()
        ds.StudyDate = now.strftime("%Y%m%d")
        ds.StudyTime = now.strftime("%H%M%S")
        ds.ContentDate = ds.StudyDate
        ds.ContentTime = ds.StudyTime
        ds.StudyDescription = study_description.strip()
        ds.SeriesDescription = series_description.strip()
        ds.Modality = modality.strip().upper() or "OT"
        ds.SeriesNumber = "1"
        ds.InstanceNumber = "1"
        ds.ImageType = ["ORIGINAL", "PRIMARY"]
        ds.Rows = rows
        ds.Columns = columns
        ds.SamplesPerPixel = samples_per_pixel
        ds.PhotometricInterpretation = photo
        if samples_per_pixel == 3:
            ds.PlanarConfiguration = 0
        ds.BitsAllocated = bits_allocated
        ds.BitsStored = bits_allocated
        ds.HighBit = bits_allocated - 1
        ds.PixelRepresentation = pixel_representation
        if frames > 1:
            ds.NumberOfFrames = str(frames)
        ds.PixelData = data

        store.save(ds)
        return {
            "sop_instance_uid": sop_uid,
            "study_uid": study_uid,
            "series_uid": series_uid,
            "frames": frames,
            "rows": rows,
            "columns": columns,
        }

    return router
