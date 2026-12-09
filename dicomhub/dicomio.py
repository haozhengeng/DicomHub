"""DICOM 容错读取、写入与像素解码。

所有涉及实例内容的功能（预览、对比、转换、匿名化）都经过这里，
保证同一份文件在各处的处理行为一致。
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from pydicom import Dataset, dcmread

try:  # pydicom 3 起像素辅助函数移到了 pydicom.pixels
    from pydicom.pixels import apply_color_lut
except ImportError:  # pragma: no cover - 兼容 pydicom 2.x
    from pydicom.pixel_data_handlers.util import apply_color_lut

__all__ = [
    "frame_count",
    "os_path",
    "pixel_array",
    "raw_frame",
    "read_dataset",
    "save_dataset",
    "to_pil_image",
]


def _save_kwargs() -> dict[str, Any]:
    """兼容 pydicom 2.x（write_like_original）与 3.x（enforce_file_format）。"""
    params = inspect.signature(Dataset.save_as).parameters
    if "enforce_file_format" in params:
        return {"enforce_file_format": True}
    if "write_like_original" in params:
        return {"write_like_original": False}
    return {}


# 模块导入时计算一次即可：save_as 的签名在运行期不会变化，避免每次写盘都做反射。
_SAVE_KWARGS = _save_kwargs()

# Windows 传统 MAX_PATH 为 260，DICOM 的 Study/Series/SOP 三段 UID 很容易超限。
_LONG_PATH_THRESHOLD = 240


def os_path(path: str | Path) -> str:
    """转成系统可打开的文件路径；Windows 超长路径加 \\\\?\\ 前缀。"""
    text = os.path.abspath(path)
    if (
        os.name == "nt"
        and len(text) >= _LONG_PATH_THRESHOLD
        and text[1:3] == ":\\"
    ):
        return "\\\\?\\" + text
    return text


def read_dataset(path: str | Path) -> Dataset:
    """读取 DICOM 文件，preamble 或文件元信息损坏时也能读。

    force=True 会跳过方案校验，兼容缺少 DICM 前导/文件元信息的第三方导出文件。
    """
    return dcmread(os_path(path), force=True)


def save_dataset(ds: Dataset, path: str | Path) -> Path:
    """写入磁盘，父目录不存在时自动创建。"""
    target = Path(path)
    os.makedirs(os_path(target.parent), exist_ok=True)
    ds.save_as(os_path(target), **_SAVE_KWARGS)
    return target


def pixel_array(ds: Dataset) -> np.ndarray:
    """解码原始像素数据；没有像素数据时抛出 ValueError。

    解码本身交给 pydicom 的像素处理器，压缩传输语法的支持取决于已安装的依赖。
    """
    try:
        return ds.pixel_array
    except AttributeError as exc:
        raise ValueError("dataset contains no pixel data") from exc


def frame_count(ds: Dataset) -> int:
    """数据集声明的帧数，至少为 1。"""
    try:
        return max(1, int(ds.get("NumberOfFrames") or 1))
    except (TypeError, ValueError):
        return 1


def _as_float(value: Any) -> float | None:
    """取可能为多值的 DICOM 元素的第一个值。"""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        try:
            return float(value[0])
        except (TypeError, ValueError, IndexError, KeyError):
            return None


def _select_frame(array: np.ndarray, ds: Dataset, frame: int) -> np.ndarray:
    """从多帧或彩色像素数据中取出一帧。"""
    samples = int(ds.get("SamplesPerPixel") or 1)
    last = max(0, frame)
    if array.ndim == 3 and samples == 1:
        # 形状为 (帧, 行, 列)
        return array[min(last, array.shape[0] - 1)]
    if array.ndim == 4:
        # 形状为 (帧, 行, 列, 通道)
        return array[min(last, array.shape[0] - 1)]
    return array


def raw_frame(ds: Dataset, frame: int = 0) -> tuple[np.ndarray, str, int]:
    """取出指定帧的原始像素（未做重缩放），返回 ``(数组, 光度解释, 通道数)``。

    调色板图像会先用 LUT 展开成 RGB，保证彩色图像统一是三通道。
    该函数供渲染（PNG 预览）与原始像素接口共用，避免两处解码逻辑不一致。
    """
    array = pixel_array(ds)
    photometric = str(ds.get("PhotometricInterpretation") or "").upper()

    if photometric == "PALETTE COLOR":
        # 调色板图像只有索引值，先用 LUT 展开成 RGB，再按 3 通道处理。
        array = apply_color_lut(array, ds)
        samples = 3
        photometric = "RGB"
    else:
        samples = int(ds.get("SamplesPerPixel") or 1)

    return _select_frame(array, ds, frame), photometric, samples


def _apply_rescale(array: np.ndarray, ds: Dataset) -> np.ndarray:
    """把存储值换算成真实单位（如 CT 的 HU），保证窗口值与数据一致。"""
    # 公式：真实值 = 存储值 * RescaleSlope + RescaleIntercept。
    slope = _as_float(ds.get("RescaleSlope"))
    intercept = _as_float(ds.get("RescaleIntercept"))
    if slope is None and intercept is None:
        return array.astype(np.float64)
    if not slope:  # 缺省或为 0
        slope = 1.0
    return array.astype(np.float64) * slope + (intercept or 0.0)


def _window_bounds(center: float, width: float) -> tuple[float, float]:
    """按 DICOM 标准计算窗口上下界；宽度为 1 时只覆盖一个存储值。"""
    half = (width - 1) / 2
    return center - half, center + half


def _display_range(ds: Dataset) -> tuple[float, float] | None:
    """从数据集中取窗位、窗宽，返回 (下界, 上界)。"""
    center = _as_float(ds.get("WindowCenter"))
    width = _as_float(ds.get("WindowWidth"))
    if center is None or width is None or width <= 0:
        return None
    return _window_bounds(center, width)


def _to_uint8(
    array: np.ndarray,
    ds: Dataset,
    window: float | None,
    level: float | None,
) -> np.ndarray:
    data = _apply_rescale(array, ds)
    # 优先用调用方给的窗宽窗位，其次用数据集自带的，都没有就拉伸到数据实际范围。
    if window is not None and level is not None and window > 0:
        low, high = _window_bounds(level, window)
    else:
        low, high = _display_range(ds) or (float(data.min()), float(data.max()))
    span = high - low
    if span <= 0:  # 全图同一灰度，映射成 0 以免除零
        return np.zeros(data.shape, dtype=np.uint8)
    scaled = (data - low) / span * 255.0
    return np.clip(scaled, 0, 255).astype(np.uint8)


def to_pil_image(
    ds: Dataset,
    frame: int = 0,
    window: float | None = None,
    level: float | None = None,
) -> Image.Image:
    """把指定帧渲染为 8 位图像，并应用 DICOM 窗宽窗位。"""
    array, photometric, samples = raw_frame(ds, frame)

    if samples >= 3:
        # RGB/YBR 已由 pydicom 转换好，直接截断到 0-255。
        return Image.fromarray(np.clip(array, 0, 255).astype(np.uint8))

    gray = _to_uint8(array, ds, window, level)
    if photometric == "MONOCHROME1":
        gray = 255 - gray  # MONOCHROME1 的约定是数值越大越黑，需要反相显示
    return Image.fromarray(gray)
