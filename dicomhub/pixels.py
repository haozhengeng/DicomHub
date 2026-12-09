"""原始像素接口：给前端 Cornerstone3D 提供未渲染的像素数据。

DICOMweb 的 ``frames`` 接口返回的是服务端渲染好的 PNG/JPEG（8 位灰度），
窗宽窗位已经固化在图像里，前端无法再调节。这里额外提供两个接口：

- ``GET /api/instances/{sop}/pixels``：像素描述（行列、位深、窗值、像素间距等）；
- ``GET /api/instances/{sop}/pixels/raw``：按小端字节序返回的原始像素数组。

前端自建 Cornerstone imageLoader 组合这两个接口，即可在浏览器内完成
窗宽窗位、缩放、平移等交互，而不依赖前端解码库或 Web Worker。
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import numpy as np
from fastapi import APIRouter, HTTPException, Query, Response
from pydicom import Dataset

from .dicomio import _as_float, frame_count, os_path, raw_frame, read_dataset
from .storage import InstanceStore

# 输出类型 -> (前端 TypedArray 名称, BitsAllocated, PixelRepresentation)
_DTYPES: dict[str, tuple[str, int, int]] = {
    "u1": ("Uint8Array", 8, 0),
    "u2": ("Uint16Array", 16, 0),
    "i2": ("Int16Array", 16, 1),
    "f4": ("Float32Array", 32, 1),
}


def _spacing(ds: Dataset) -> tuple[float, float]:
    """返回 (行间距, 列间距)；DICOM 的 PixelSpacing 顺序是先行后列。"""
    value = ds.get("PixelSpacing")
    if not value:
        return 1.0, 1.0
    try:
        row, column = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError):
        return 1.0, 1.0
    # 间距必须是正数，异常值回退为 1 以免前端换算出现 0 或负数。
    return (row if row > 0 else 1.0, column if column > 0 else 1.0)


def _floats(value) -> list[float] | None:
    """把多值 DICOM 元素转成 float 列表；缺失或格式异常时返回 None。"""
    if not value:
        return None
    try:
        return [float(item) for item in value]
    except (TypeError, ValueError):
        return None


def _little_endian(data: np.ndarray) -> np.ndarray:
    """统一转成小端字节序。

    浏览器里 ``new Uint16Array(buffer)`` 按平台字节序解读，而网络传输必须固定；
    DICOM 允许大端传输语法，这里统一成小端避免前端数值错乱。
    """
    if data.dtype.byteorder in ("<", "|", "="):
        return data
    return data.astype(data.dtype.newbyteorder("<"))


def _scaled(array: np.ndarray, ds: Dataset) -> tuple[np.ndarray, str]:
    """应用 RescaleSlope/Intercept，并选出最紧凑的输出类型。

    Cornerstone 的 GPU 渲染路径不会自动做模态 LUT，因此这里统一把像素换算成
    真实单位（如 CT 的 HU），前端拿到的就是可以直接显示的数值。
    """
    slope = _as_float(ds.get("RescaleSlope"))
    intercept = _as_float(ds.get("RescaleIntercept"))
    slope = 1.0 if slope is None else slope
    intercept = 0.0 if intercept is None else intercept

    # 无需重缩放时保留原始整数类型，省一半以上带宽（相对 float32）。
    if slope == 1.0 and intercept == 0.0:
        if array.dtype == np.uint8:
            return array, "u1"
        if array.dtype == np.uint16:
            return array, "u2"
        if array.dtype == np.int16:
            return array, "i2"

    data = array.astype(np.float64) * slope + intercept
    if np.all(data == np.floor(data)):
        low, high = float(data.min()), float(data.max())
        if array.dtype == np.uint8 and low >= 0 and high <= 255:
            return data.astype(np.uint8), "u1"
        if low >= -32768 and high <= 32767:
            return data.astype(np.int16), "i2"
        if low >= 0 and high <= 65535:
            return data.astype(np.uint16), "u2"
    return data.astype(np.float32), "f4"


def _window(ds: Dataset, data: np.ndarray) -> tuple[float, float]:
    """返回 (窗位, 窗宽)；优先使用 DICOM 自带窗值，否则按数据范围拉伸。"""
    slope = _as_float(ds.get("RescaleSlope"))
    intercept = _as_float(ds.get("RescaleIntercept"))
    slope = 1.0 if slope is None else slope
    intercept = 0.0 if intercept is None else intercept

    center = _as_float(ds.get("WindowCenter"))
    width = _as_float(ds.get("WindowWidth"))
    if center is not None and width is not None and width > 0 and slope != 0:
        # 窗值是按存储值给出的，像素已换算成真实单位，这里同步换算。
        return center * slope + intercept, width * abs(slope)

    low, high = float(data.min()), float(data.max())
    span = high - low
    return (low + high) / 2.0, span if span > 0 else 1.0


def _load(store: InstanceStore, sop_uid: str) -> tuple[dict, Dataset]:
    """按 SOPInstanceUID 读取索引记录与 DICOM 文件，缺失时返回 404。"""
    record = store.get_instance(sop_uid)
    if record is None:
        raise HTTPException(status_code=404, detail="instance not found")
    path = Path(record["file_path"])
    if not Path(os_path(path)).is_file():
        raise HTTPException(status_code=404, detail="file missing on disk")
    return record, read_dataset(path)


def _describe(
    record: dict,
    ds: Dataset,
    frame: int,
    total: int,
    data: np.ndarray,
    key: str,
    photometric: str,
    samples: int,
) -> dict:
    """组装像素接口的 JSON 描述，字段名与 Cornerstone 的模块概念对齐。"""
    data_type, bits, representation = _DTYPES[key]
    row_spacing, column_spacing = _spacing(ds)
    sop_uid = str(record["sop_instance_uid"])

    if samples >= 3:
        # 彩色图像不做窗值换算，给一个覆盖 8 位范围的默认窗即可。
        center, width = 128.0, 256.0
    else:
        center, width = _window(ds, data)

    payload = {
        "sopInstanceUID": sop_uid,
        "studyInstanceUID": str(record["study_uid"]),
        "seriesInstanceUID": str(record["series_uid"]),
        "modality": str(ds.get("Modality") or record.get("modality") or ""),
        "rows": int(ds.get("Rows") or data.shape[0]),
        "columns": int(ds.get("Columns") or data.shape[1]),
        "frames": total,
        "frame": frame,
        "samplesPerPixel": samples,
        "photometricInterpretation": photometric or ("RGB" if samples >= 3 else "MONOCHROME2"),
        "bitsAllocated": bits,
        "bitsStored": bits,
        "highBit": bits - 1,
        "pixelRepresentation": representation,
        "dataType": data_type,
        "minPixelValue": float(data.min()),
        "maxPixelValue": float(data.max()),
        "windowCenter": center,
        "windowWidth": width,
        "rowPixelSpacing": row_spacing,
        "columnPixelSpacing": column_spacing,
        "rawUrl": f"/api/instances/{quote(sop_uid, safe='')}/pixels/raw?frame={frame}",
    }

    # 多帧实例的每帧位置在 PerFrameFunctionalGroupsSequence 里，这里只给单帧信息，
    # 缺失时前端会用默认方向和原点，不影响单帧浏览。
    position = _floats(ds.get("ImagePositionPatient"))
    if position is not None:
        payload["imagePositionPatient"] = position
    orientation = _floats(ds.get("ImageOrientationPatient"))
    if orientation is not None:
        payload["imageOrientationPatient"] = orientation
    frame_of_reference = str(ds.get("FrameOfReferenceUID") or "")
    if frame_of_reference:
        payload["frameOfReferenceUID"] = frame_of_reference
    thickness = _as_float(ds.get("SliceThickness"))
    if thickness is not None:
        payload["sliceThickness"] = thickness
    instance_number = str(ds.get("InstanceNumber") or "")
    if instance_number:
        payload["instanceNumber"] = instance_number
    return payload


def _prepare(store: InstanceStore, sop_uid: str, frame: int):
    """读取并解码指定帧，返回组装描述所需的全部中间结果。"""
    record, ds = _load(store, sop_uid)
    total = frame_count(ds)
    index = min(max(frame, 0), total - 1)
    try:
        array, photometric, samples = raw_frame(ds, index)
    except ValueError as exc:
        # 没有像素数据或压缩语法无法解码时，明确告知调用方而不是抛 500。
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if samples >= 3:
        data, key = np.clip(array, 0, 255).astype(np.uint8), "u1"
    else:
        data, key = _scaled(array, ds)
    return record, ds, index, total, _little_endian(data), key, photometric, samples


def build_router(store: InstanceStore) -> APIRouter:
    """构造原始像素路由；与 DICOMweb 路由并列挂载在同一个 FastAPI 应用上。"""
    router = APIRouter()

    @router.get("/api/instances/{sop_instance_uid}/pixels")
    def instance_pixels(
        sop_instance_uid: str,
        frame: int = Query(0, ge=0, description="帧序号，从 0 开始"),
    ) -> dict:
        """返回指定帧的像素描述（不含像素本身）。"""
        record, ds, index, total, data, key, photometric, samples = _prepare(
            store, sop_instance_uid, frame
        )
        return _describe(record, ds, index, total, data, key, photometric, samples)

    @router.get("/api/instances/{sop_instance_uid}/pixels/raw")
    def instance_pixels_raw(
        sop_instance_uid: str,
        frame: int = Query(0, ge=0, description="帧序号，从 0 开始"),
    ) -> Response:
        """返回指定帧的原始像素字节（小端、行优先），供前端直接构造成 TypedArray。"""
        *_, data, _key, _photometric, _samples = _prepare(store, sop_instance_uid, frame)
        return Response(
            content=data.tobytes(order="C"),
            media_type="application/octet-stream",
        )

    return router
