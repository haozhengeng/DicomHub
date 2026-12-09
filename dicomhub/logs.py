"""日志集中查看：按日写入文件、自动清理过期日志，并提供查询接口。"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query

from .config import Settings

# 日志文件名带日期，便于前端按天查看与按天清理。
LOG_FILE_RE = re.compile(r"^dicomhub-(\d{4}-\d{2}-\d{2})\.log$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

# 除了根日志，把 uvicorn 的错误与访问日志也收进文件，方便定位网页问题。
_LOGGER_NAMES = ("", "uvicorn.error", "uvicorn.access")
_attached: Optional["DailyFileHandler"] = None


def log_dir(settings: Settings) -> Path:
    """日志目录：与 DICOM 文件、索引库同在 data 目录下。"""
    return settings.data_dir / "logs"


def log_files_by_date(directory: Path) -> dict[str, Path]:
    """返回 ``日期 -> 文件路径``；无法解析的文件名直接忽略。"""
    result: dict[str, Path] = {}
    if not directory.is_dir():
        return result
    for path in directory.iterdir():
        match = LOG_FILE_RE.match(path.name)
        if match and path.is_file():
            result[match.group(1)] = path
    return result


def cleanup(directory: Path, retention_days: int) -> None:
    """删除超过保留天数的日志文件；retention_days <= 0 表示不清理。"""
    if retention_days <= 0:
        return
    cutoff = date.today() - timedelta(days=retention_days - 1)
    for date_str, path in log_files_by_date(directory).items():
        try:
            day = date.fromisoformat(date_str)
        except ValueError:
            continue
        if day < cutoff:
            try:
                path.unlink()
            except OSError:
                # 文件被占用等清理失败不影响日志写入。
                continue


class DailyFileHandler(logging.Handler):
    """按记录日期写入 ``dicomhub-YYYY-MM-DD.log``，跨天时切换并清理旧文件。"""

    def __init__(self, directory: Path, retention_days: int = 14) -> None:
        super().__init__()
        self._directory = directory
        self._retention_days = retention_days
        self._current: str | None = None
        self._stream: Any = None

    def _open(self, day: str) -> None:
        if self._stream is not None:
            self._stream.close()
        self._directory.mkdir(parents=True, exist_ok=True)
        self._current = day
        self._stream = open(
            self._directory / f"dicomhub-{day}.log", "a", encoding="utf-8"
        )
        cleanup(self._directory, self._retention_days)

    def open_today(self) -> None:
        """提前创建当天文件，保证前端日期列表里始终有今天。"""
        self._open(datetime.now().strftime("%Y-%m-%d"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            # 进程退出时 close() 已关闭文件流，其他线程的迟到记录直接丢弃。
            if self._closed:
                return
            day = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d")
            if self._stream is None or day != self._current:
                self._open(day)
            self._stream.write(self.format(record) + "\n")
            self._stream.flush()
        except Exception:  # 写盘失败交给 logging 的标准错误处理
            self.handleError(record)

    def close(self) -> None:
        # 与 emit 共用处理器锁，避免关闭过程中其他线程向空流写入。
        with self.lock:
            if self._stream is not None:
                self._stream.close()
                self._stream = None
            super().close()


def setup_logging(settings: Settings, level: str = "INFO") -> DailyFileHandler:
    """配置根日志：保留终端输出，同时写入按日文件。

    CLI 启动时调用；重复调用会先移除上一次安装的文件处理器，避免重复写。
    """
    global _attached
    if _attached is not None:
        for name in _LOGGER_NAMES:
            logging.getLogger(name).removeHandler(_attached)
        _attached.close()

    directory = log_dir(settings)
    directory.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(FORMAT)
    handler = DailyFileHandler(directory, settings.log_retention_days)
    handler.setFormatter(formatter)
    handler.open_today()

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # 终端输出沿用原格式；重复调用时不再叠加控制台处理器。
    if not any(
        isinstance(item, logging.StreamHandler)
        and not isinstance(item, DailyFileHandler)
        for item in root.handlers
    ):
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        root.addHandler(console)

    for name in _LOGGER_NAMES:
        logging.getLogger(name).addHandler(handler)

    _attached = handler
    logger = logging.getLogger(__name__)
    logger.info("logging to %s (retention %d days)", directory, settings.log_retention_days)
    return handler


def build_router(settings: Settings) -> APIRouter:
    """构造日志查询接口：日期列表与按条件读取。"""
    router = APIRouter(prefix="/api/system/logs", tags=["system"])
    directory = log_dir(settings)

    @router.get("/dates")
    def list_dates() -> dict[str, Any]:
        """返回有日志的日期（新的在前）与保留天数。"""
        return {
            "dates": sorted(log_files_by_date(directory), reverse=True),
            "retention_days": settings.log_retention_days,
        }

    @router.get("")
    def read_logs(
        day: str | None = Query(default=None, alias="date"),
        level: str = Query(default=""),
        keyword: str = Query(default=""),
        limit: int = Query(default=1000, ge=1, le=10000),
    ) -> dict[str, Any]:
        """按日期、级别和关键字读取日志，默认只返回最近 ``limit`` 行。"""
        files = log_files_by_date(directory)
        chosen = (day or (max(files) if files else "")).strip()
        if not chosen:
            return {"date": None, "lines": [], "total": 0, "returned": 0, "truncated": False}
        # 只允许精确匹配已有文件名，避免路径穿越。
        if not DATE_RE.match(chosen) or chosen not in files:
            raise HTTPException(status_code=404, detail="日志文件不存在")

        level_filter = level.strip().upper()
        if level_filter and level_filter not in LEVELS:
            raise HTTPException(status_code=400, detail="未知日志级别")
        needle = keyword.strip().lower()

        matched: list[str] = []
        try:
            with files[chosen].open("r", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    text = line.rstrip("\n")
                    if level_filter and f" {level_filter} " not in text:
                        continue
                    if needle and needle not in text.lower():
                        continue
                    matched.append(text)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"读取日志失败：{exc}") from exc

        lines = matched[-limit:]
        return {
            "date": chosen,
            "lines": lines,
            "total": len(matched),
            "returned": len(lines),
            "truncated": len(matched) > len(lines),
        }

    return router
