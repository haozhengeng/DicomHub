"""运行时配置：把前端修改的本机 AE、端口与远程目标持久化到数据目录。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from .config import Destination, Settings

logger = logging.getLogger(__name__)

# 配置文件名；与 DICOM 文件、索引库一起放在 data 目录下。
CONFIG_FILE = "settings.json"

# DICOM AE Title 的长度上限与允许字符（字母、数字、空格、下划线、连字符）。
AE_MAX_LEN = 16
AE_TITLE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-")


def config_path(settings: Settings) -> Path:
    """返回持久化配置文件路径。"""
    return settings.data_dir / CONFIG_FILE


def normalize_ae_title(raw: Any) -> str:
    """校验并规范化 AE Title：去空白、转大写，非法字符直接报错。"""
    value = str(raw or "").strip().upper()
    if not value:
        raise ValueError("AE Title 不能为空")
    if len(value) > AE_MAX_LEN:
        raise ValueError(f"AE Title 最长 {AE_MAX_LEN} 个字符")
    if any(ch not in AE_TITLE_CHARS for ch in value):
        raise ValueError("AE Title 只能包含字母、数字、空格、下划线和连字符")
    return value


def normalize_port(raw: Any, label: str = "端口") -> int:
    """校验端口为 1-65535 的整数。"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label}必须是 1-65535 的整数") from None
    if not 1 <= value <= 65535:
        raise ValueError(f"{label}必须是 1-65535 的整数")
    return value


def parse_destinations(raw: Any) -> dict[str, Destination]:
    """把前端提交的目标列表转成 ``AE Title -> Destination``，名称重复时报错。"""
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise ValueError("destinations 必须是数组")

    result: dict[str, Destination] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("destinations 的每一项必须是对象")
        name = normalize_ae_title(item.get("name"))
        if name in result:
            raise ValueError(f"目标 AE Title 重复：{name}")
        host = str(item.get("host") or "").strip()
        if not host:
            raise ValueError(f"目标 {name} 的地址不能为空")
        result[name] = Destination(host, normalize_port(item.get("port"), "目标端口"))
    return result


def snapshot(settings: Settings) -> dict[str, Any]:
    """返回可直接交给前端的当前配置。"""
    return {
        "ae_title": settings.ae_title,
        "dicom_port": settings.dicom_port,
        "web_port": settings.web_port,
        "move_destination": settings.move_ae,
        "destinations": [
            {"name": name, "host": destination.host, "port": destination.port}
            for name, destination in sorted(settings.destinations.items())
        ],
    }


def apply(settings: Settings, payload: dict[str, Any]) -> None:
    """校验并应用配置；全部校验通过后才写入，避免部分生效。

    未出现在 payload 中的字段保持当前值，方便前端只提交需要修改的部分。
    """
    ae_title = settings.ae_title
    dicom_port = settings.dicom_port
    destinations = settings.destinations

    if "ae_title" in payload and payload["ae_title"] is not None:
        ae_title = normalize_ae_title(payload["ae_title"])
    if "dicom_port" in payload and payload["dicom_port"] is not None:
        dicom_port = normalize_port(payload["dicom_port"], "DICOM 端口")
    if "destinations" in payload:
        destinations = parse_destinations(payload["destinations"])

    if dicom_port == settings.web_port:
        raise ValueError("DICOM 端口不能与 Web 端口相同")

    # 校验全部通过，一次性写入内存配置。
    settings.ae_title = ae_title
    settings.dicom_port = dicom_port
    settings.destinations = destinations


def save(settings: Settings) -> Path:
    """把当前配置写入数据目录，返回文件路径。"""
    path = config_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = snapshot(settings)
    # 只持久化前端可编辑的字段，其余配置继续由环境变量控制。
    data = {
        "ae_title": payload["ae_title"],
        "dicom_port": payload["dicom_port"],
        "destinations": payload["destinations"],
    }
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


def load(settings: Settings) -> None:
    """读取配置文件并覆盖内存配置；文件缺失或内容非法时沿用环境变量默认值。"""
    path = config_path(settings)
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("配置文件根节点必须是对象")
        apply(settings, payload)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("ignored invalid settings file %s: %s", path, exc)
