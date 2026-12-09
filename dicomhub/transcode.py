"""可选的入库转码：默认关闭，按配置把实例统一到指定传输语法。

设计约定：

- 默认不转码（配置为空或 off），保持接收到的原始传输语法；
- 转码只做无损转换（解压到 Explicit VR Little Endian，或无损压缩）；
- 仅改传输语法与像素数据，保留原 SOPInstanceUID 及其余标签；
- 没有像素数据的实例（SR/PR/KO 等）直接跳过。

支持的配置取值见 ``TARGETS``；启动时会校验对应编码器是否可用，
避免直到实例入库时才因为缺少插件而失败。
"""

from __future__ import annotations

from pydicom import Dataset
from pydicom.pixels import get_encoder
from pydicom.uid import (
    ExplicitVRLittleEndian,
    JPEG2000Lossless,
    JPEGLSLossless,
    RLELossless,
)

# 配置值（小写）到传输语法 UID 的映射。
TARGETS = {
    "explicit-vr-le": ExplicitVRLittleEndian,
    "rle": RLELossless,
    "jpeg-ls": JPEGLSLossless,
    "jpeg2000": JPEG2000Lossless,
}

# 视为“关闭转码”的配置取值；空串即未配置。
_OFF = ("", "off", "none", "0")


def target_uid(name: str | None) -> str | None:
    """把配置值转成传输语法 UID；关闭时返回 None，未知取值抛 ValueError。"""
    if name is None:
        return None
    key = name.strip().lower()
    if key in _OFF:
        return None
    if key not in TARGETS:
        raise ValueError(
            f"unknown transcode target {name!r}; expected one of: "
            f"{', '.join(sorted(TARGETS))} or off"
        )
    return TARGETS[key]


def ensure_available(name: str | None) -> None:
    """启动时校验目标编码器是否可用。

    解压到 Explicit VR Little Endian 不需要额外编码器；无损压缩目标依赖
    pydicom 内置或第三方插件，缺失时直接报错而不是静默跳过。
    """
    uid = target_uid(name)
    if uid is None or uid == ExplicitVRLittleEndian:
        return
    if not get_encoder(uid).is_available:
        raise RuntimeError(
            f"transcode target {name!r} requires an encoder plugin that is not installed"
        )


def transcode(ds: Dataset, name: str | None) -> None:
    """就地转码数据集；关闭、无像素数据或已是目标语法时不做任何事。"""
    uid = target_uid(name)
    if uid is None:
        return
    # 无像素数据的实例（SR/PR/KO 等）没有可转的内容。
    if "PixelData" not in ds and "FloatPixelData" not in ds:
        return
    current = str(getattr(ds.file_meta, "TransferSyntaxUID", "") or "")
    if current == uid:
        return
    if uid == ExplicitVRLittleEndian:
        # generate_instance_uid=False 必须显式指定：pydicom 3 默认会重建
        # SOPInstanceUID，与本项目“保留原 UID”的约定冲突。
        ds.decompress(generate_instance_uid=False)
        return
    ds.compress(uid, generate_instance_uid=False)
