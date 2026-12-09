"""运行时配置，可通过 DICOMHUB_* 环境变量覆盖。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    """读取环境变量；统一加上 DICOMHUB_ 前缀，避免与系统里其他变量重名。"""
    return os.environ.get(f"DICOMHUB_{name}", default)


def _env_flag(name: str, default: bool) -> bool:
    """解析布尔开关：0/false/no/off/空串视为关闭，其余视为开启。"""
    raw = _env(name, "1" if default else "0").strip().lower()
    return raw not in ("", "0", "false", "no", "off")


@dataclass(frozen=True)
class Destination:
    """一个已知的 C-MOVE 目标 AE（仅仅记录 host/port，AE Title 由字典键给出）。"""

    host: str
    port: int


def _parse_destinations(raw: str) -> dict[str, Destination]:
    """把 ``AET=host:port,AET2=host:port`` 解析成目标表。

    - 以逗号分隔多项，允许出现空项（如末尾多一个逗号）。
    - ``host`` 用 ``rpartition`` 切分，因此兼容 IPv6 风格的 ``a:b:c:port``。
    - AE Title 统一转大写并截断到 16 字符（DICOM 规定的长度上限）。
    - 任一必填部分缺失或端口不是数字时立即报错，避免配置错误被静默忽略。
    """
    result: dict[str, Destination] = {}
    for item in raw.split(","):
        entry = item.strip()
        if not entry:
            continue
        name, sep, address = entry.partition("=")
        host, _, port = address.rpartition(":")
        name = name.strip().upper()
        if not sep or not name or not host or not port.isdigit():
            raise ValueError(f"invalid DICOMHUB_DESTINATIONS entry: {entry!r}")
        result[name[:16]] = Destination(host.strip(), int(port))
    return result


@dataclass
class Settings:
    """全部运行参数。默认值面向单机试用：监听所有网卡、非特权端口。"""

    ae_title: str = "DICOMHUB"  # 本机 AE Title，对应 DICOMHUB_AE_TITLE
    bind_address: str = "0.0.0.0"  # DICOM SCP 监听地址，0.0.0.0 表示所有网卡
    dicom_port: int = 11112  # DICOM 端口；11112 是 IANA 分配的标准非特权端口
    web_host: str = "0.0.0.0"  # Web 服务（FastAPI）监听地址
    web_port: int = 8000  # Web 端口，8000 是开发常用的非特权端口
    data_dir: Path = Path("data")  # 数据根目录，DICOM 文件与 SQLite 都放在这里
    destinations: dict[str, Destination] = field(default_factory=dict)
    # C-MOVE 推送时登记到远端 PACS 的目标 AE，对应 DICOMHUB_MOVE_DESTINATION；
    # 空串表示使用本机 AE 标题（远端需要把本机地址登记到该 AE 下）。
    move_destination: str = ""
    retrieve_workers: int = 2  # C-MOVE 并发取回线程数；默认小值以免压垮上游 PACS
    retrieve_queue_size: int = 100  # 排队等待取回的任务上限，超出后拒绝新请求
    retrieve_history: int = 500  # 任务历史保留条数，超出后丢弃最旧的记录
    deid_enabled: bool = True  # 入库前是否自动脱敏，对应 DICOMHUB_DEID
    deid_name: str = "ANONYMOUS"  # 替换 PatientName 的占位符，对应 DICOMHUB_DEID_NAME
    # 入库转码目标，对应 DICOMHUB_TRANSCODE；空串表示不转码（默认）。
    # 可选值见 transcode.TARGETS：explicit-vr-le / rle / jpeg-ls / jpeg2000。
    transcode: str = ""
    # 日志保留天数，对应 DICOMHUB_LOG_RETENTION_DAYS；按自然日清理更早的文件。
    log_retention_days: int = 14

    @classmethod
    def from_env(cls) -> "Settings":
        """按环境变量构造配置；未设置的项沿用字段默认值。"""
        return cls(
            ae_title=_env("AE_TITLE", "DICOMHUB"),
            bind_address=_env("BIND_ADDRESS", "0.0.0.0"),
            dicom_port=int(_env("DICOM_PORT", "11112")),
            web_host=_env("WEB_HOST", "0.0.0.0"),
            web_port=int(_env("WEB_PORT", "8000")),
            data_dir=Path(_env("DATA_DIR", "data")),
            destinations=_parse_destinations(_env("DESTINATIONS", "")),
            move_destination=_env("MOVE_DESTINATION", ""),
            retrieve_workers=int(_env("RETRIEVE_WORKERS", "2")),
            retrieve_queue_size=int(_env("RETRIEVE_QUEUE_SIZE", "100")),
            retrieve_history=int(_env("RETRIEVE_HISTORY", "500")),
            deid_enabled=_env_flag("DEID", True),
            deid_name=_env("DEID_NAME", "ANONYMOUS"),
            transcode=_env("TRANSCODE", ""),
            log_retention_days=int(_env("LOG_RETENTION_DAYS", "14")),
        )

    @property
    def deid_replacement(self) -> str | None:
        """入库时替换 PatientName 的值；返回 None 表示关闭脱敏。"""
        return self.deid_name if self.deid_enabled else None

    @property
    def move_ae(self) -> str:
        """C-MOVE 推送目标 AE；未单独配置时使用本机 AE 标题。"""
        return (self.move_destination or self.ae_title).strip().upper()[:16]

    @property
    def transcode_target(self) -> str | None:
        """入库转码目标；返回 None 表示保持原始传输语法（默认）。"""
        return self.transcode or None

    @property
    def storage_dir(self) -> Path:
        """DICOM 文件存放根目录；与数据库分开，便于单独备份或挂载磁盘。"""
        return self.data_dir / "dicom"

    @property
    def db_path(self) -> Path:
        """SQLite 索引文件路径；单独放一个文件方便整体重建索引。"""
        return self.data_dir / "index.sqlite3"

    @property
    def jobs_db_path(self) -> Path:
        """检索任务历史库（C-GET/C-MOVE）；与影像索引分开，重建索引时不会丢掉任务记录。"""
        return self.data_dir / "jobs.sqlite3"

    @property
    def worklist_db_path(self) -> Path:
        """检查登记与工作列表库；与影像索引分开，便于独立备份。"""
        return self.data_dir / "worklist.sqlite3"

    def ensure_dirs(self) -> None:
        """启动时创建存储目录；父目录一并创建且已存在时不报错。"""
        self.storage_dir.mkdir(parents=True, exist_ok=True)
