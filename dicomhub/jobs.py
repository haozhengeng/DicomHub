"""检索任务队列：支持 C-GET 拉取与 C-MOVE 推送，限制并发并跟踪进度。"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from .config import Destination, Settings
from .remote import move
from .retrieve import build_identifier, pull, validate_filters
from .storage import InstanceStore

logger = logging.getLogger(__name__)

# 终态任务不会再变化；PENDING_STATES 用于统计占用队列上限的名额。
TERMINAL_STATES = ("completed", "failed", "canceled", "interrupted")
PENDING_STATES = ("queued", "running")

# 进程退出时来不及完成的任务，重启后统一标记为 interrupted。
INTERRUPTED_MESSAGE = "服务重启，任务中断"


class QueueFullError(RuntimeError):
    """排队中/运行中的任务过多，拒绝新任务。"""


def _now() -> str:
    """返回 UTC 时间戳（ISO 8601，精确到秒），统一各时间字段的格式。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Job:
    """单个检索任务的数据快照，状态流转见 RetrieveManager。"""

    id: str
    source: str  # 目标 PACS 的 AE 标题（destinations 中的键）
    level: str
    filters: dict[str, str]
    operation: str = "get"  # get -> C-GET 拉取；move -> C-MOVE 推送
    status: str = "queued"  # queued -> running -> completed/failed/canceled/interrupted
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    received: int = 0  # 本地实际入库的实例数
    completed: int = 0  # 对端报告的成功子操作数
    failed: int = 0
    warning: int = 0
    status_code: int | None = None  # 最终 DIMSE 状态码（整数形式）
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的字典，status_code 输出为 0xNNNN 形式。"""
        return {
            "id": self.id,
            "source": self.source,
            "level": self.level,
            "filters": dict(self.filters),
            "operation": self.operation,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "received": self.received,
            "completed": self.completed,
            "failed": self.failed,
            "warning": self.warning,
            "status_code": (
                None if self.status_code is None else f"0x{self.status_code:04X}"
            ),
            "message": self.message,
        }

    def copy(self) -> "Job":
        """返回独立副本，避免把内部可变对象暴露给其他线程或 API 层。"""
        return Job(
            id=self.id,
            source=self.source,
            level=self.level,
            filters=dict(self.filters),
            operation=self.operation,
            status=self.status,
            created_at=self.created_at,
            started_at=self.started_at,
            finished_at=self.finished_at,
            received=self.received,
            completed=self.completed,
            failed=self.failed,
            warning=self.warning,
            status_code=self.status_code,
            message=self.message,
        )


def _job_from_row(row: sqlite3.Row) -> Job:
    """把数据库行还原为 Job；filters 以 JSON 存储，状态码保持整数。"""
    return Job(
        id=row["id"],
        source=row["source"],
        level=row["level"],
        filters=json.loads(row["filters"] or "{}"),
        operation=row["operation"],
        status=row["status"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        received=row["received"],
        completed=row["completed"],
        failed=row["failed"],
        warning=row["warning"],
        status_code=row["status_code"],
        message=row["message"] or "",
    )


class RetrieveManager:
    """管理检索任务的生命周期：提交、执行、查询与取消。

    支持 C-GET（从远端拉取）与 C-MOVE（让远端推送到本机或第三方 AE）。
    任务记录写入 ``<data_dir>/jobs.sqlite3``，因此 Web 服务重启后历史仍在；
    重启时无法恢复已中断的关联，未完成的任务会被标记为 interrupted。
    """

    def __init__(
        self,
        store: InstanceStore,
        settings: Settings,
        max_workers: int | None = None,
        max_pending: int | None = None,
    ) -> None:
        self._store = store
        self._settings = settings
        # 队列上限：queued + running 的任务总数，防止任务无限堆积。
        self._max_pending = max_pending or settings.retrieve_queue_size
        # 历史保留条数：避免任务表无限增长。
        self._history_limit = max(1, settings.retrieve_history)
        # _jobs 及 Job 的可变字段由 _lock 保护（Web 线程与执行线程共享）。
        # 使用 RLock：持久化辅助方法可能在持锁期间被再次调用。
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()

        # 先恢复历史再启动线程池，避免新任务与加载过程交错。
        self._db_path = settings.jobs_db_path
        self._init_db()
        self._jobs = self._load_jobs()
        # 配置的历史条数可能比上次运行更小，启动时立即裁剪。
        self._prune()

        # 线程池大小即同时执行的 C-GET 数量。
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers or settings.retrieve_workers,
            thread_name_prefix="c-get",
        )

    # ---------- 持久化辅助 ----------

    def _connect(self) -> sqlite3.Connection:
        """每次操作独立连接，避免多线程共享连接带来的锁问题。"""
        conn = sqlite3.connect(self._db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        """建表，并把上次进程遗留的未完成任务标记为 interrupted。"""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS retrieve_jobs (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    level TEXT NOT NULL,
                    filters TEXT NOT NULL,
                    operation TEXT NOT NULL DEFAULT 'get',
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    received INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    warning INTEGER NOT NULL DEFAULT 0,
                    status_code INTEGER,
                    message TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # 旧版本没有 operation 列；CREATE TABLE IF NOT EXISTS 不会补列，
            # 因此这里显式迁移一次，历史任务默认按 C-GET 处理。
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(retrieve_jobs)")
            }
            if "operation" not in columns:
                conn.execute(
                    "ALTER TABLE retrieve_jobs ADD COLUMN operation TEXT NOT NULL "
                    "DEFAULT 'get'"
                )
            conn.execute(
                "UPDATE retrieve_jobs SET status = 'interrupted', message = ?, "
                "finished_at = ? WHERE status IN ('queued', 'running')",
                (INTERRUPTED_MESSAGE, _now()),
            )

    def _load_jobs(self) -> dict[str, Job]:
        """按时间顺序恢复最近的历史任务（最多 history_limit 条）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM retrieve_jobs ORDER BY rowid DESC LIMIT ?",
                (self._history_limit,),
            ).fetchall()
        return {row["id"]: _job_from_row(row) for row in reversed(rows)}

    def _save(self, job: Job) -> None:
        """UPSERT 单个任务；持久化失败只记日志，不影响业务线程。"""
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO retrieve_jobs (id, source, level, "
                    "filters, operation, status, created_at, started_at, "
                    "finished_at, received, completed, failed, warning, "
                    "status_code, message) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        job.id,
                        job.source,
                        job.level,
                        json.dumps(job.filters, ensure_ascii=False),
                        job.operation,
                        job.status,
                        job.created_at,
                        job.started_at,
                        job.finished_at,
                        job.received,
                        job.completed,
                        job.failed,
                        job.warning,
                        job.status_code,
                        job.message,
                    ),
                )
        except sqlite3.Error:
            logger.exception("failed to persist retrieval job %s", job.id)

    def _prune(self) -> None:
        """只保留最近 history_limit 条记录。"""
        try:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM retrieve_jobs WHERE rowid NOT IN "
                    "(SELECT rowid FROM retrieve_jobs ORDER BY rowid DESC LIMIT ?)",
                    (self._history_limit,),
                )
        except sqlite3.Error:
            logger.exception("failed to prune retrieval job history")

    def _save_locked(self, job: Job) -> None:
        """在持锁状态下保存快照，避免把正在变化的 Job 写到磁盘。"""
        self._save(job.copy())

    def submit(
        self,
        source: str,
        level: str,
        filters: dict[str, Any],
        operation: str = "get",
    ) -> Job:
        """校验参数后创建任务并提交到线程池，返回任务副本。"""
        # source 是 destinations 中的 AE 标题，大小写不敏感。
        name = (source or "").strip().upper()
        destination = self._settings.destinations.get(name)
        if destination is None:
            raise ValueError(f"unknown source {source!r}")

        level = (level or "STUDY").strip().upper()
        # 丢弃空条件并统一转为字符串，再交给 validate_filters 校验。
        clean = {
            keyword: str(value)
            for keyword, value in (filters or {}).items()
            if value
        }
        validate_filters(level, clean)

        operation = (operation or "get").strip().lower()
        if operation not in ("get", "move"):
            raise ValueError(f"invalid operation {operation!r}")

        # 统计与写入需在同一把锁内完成，否则并发提交可能突破上限。
        with self._lock:
            pending = sum(
                1 for job in self._jobs.values() if job.status in PENDING_STATES
            )
            if pending >= self._max_pending:
                raise QueueFullError(
                    f"retrieval queue is full ({self._max_pending} pending)"
                )
            job = Job(
                id=uuid.uuid4().hex[:12],
                source=name,
                level=level,
                filters=clean,
                operation=operation,
                created_at=_now(),
            )
            self._jobs[job.id] = job
            snapshot = job.copy()

        # 先落库再交给线程池：即使进程立刻退出，任务也不会凭空消失。
        self._save(snapshot)
        self._executor.submit(self._run, job, destination)
        return snapshot

    def _run(self, job: Job, destination: Destination) -> None:
        """线程池中执行的主体：queued -> running -> completed/failed。"""
        with self._lock:
            # 提交后、真正执行前可能已被取消，此时直接放弃。
            if job.status == "canceled":
                return
            job.status = "running"
            job.started_at = _now()
            self._save_locked(job)

        try:
            if job.operation == "move":
                before = self._store.stats().get("instances", 0)
                result = move(
                    destination,
                    job.source,
                    build_identifier(job.level, job.filters),
                    destination_aet=self._settings.move_ae,
                    calling_aet=self._settings.ae_title,
                )
                # 推送目标可能是第三方节点；只有目标是本机时差值才有意义。
                received = max(
                    0, self._store.stats().get("instances", 0) - before
                )
            else:
                result = pull(
                    self._store,
                    destination,
                    build_identifier(job.level, job.filters),
                    calling_aet=self._settings.ae_title,
                    called_aet=job.source,
                    on_instance=self._progress(job),
                )
                received = result.received
            with self._lock:
                job.status_code = result.status
                job.completed = result.completed
                job.failed = result.failed
                job.warning = result.warning
                job.received = received
                # 0x0000 为完全成功，0xB000 为带警告完成，其余状态都算失败。
                job.status = (
                    "completed" if result.status in (0x0000, 0xB000) else "failed"
                )
                job.message = f"status=0x{(result.status or 0):04X}"
                if job.operation == "move":
                    job.message += f" -> {self._settings.move_ae}"
                job.finished_at = _now()
                self._save_locked(job)
        except Exception as exc:
            # 关联被拒、存储异常等都归为 failed，并保留错误信息。
            logger.exception("%s job %s failed", job.operation.upper(), job.id)
            with self._lock:
                job.status = "failed"
                job.message = str(exc)
                job.finished_at = _now()
                self._save_locked(job)

        # 任务结束后裁剪历史，避免任务表无限增长。
        self._prune()

    def _progress(self, job: Job):
        """生成逐实例回调，供 pull() 在每次入库后累加 received。"""
        def on_instance(_sop_uid: str) -> None:
            # 回调运行在 pull 所在线程，需加锁与其它字段的读写互斥。
            with self._lock:
                job.received += 1
                # 每 10 个实例持久化一次进度，兼顾可观测性与写库开销。
                if job.received % 10 == 0:
                    self._save_locked(job)

        return on_instance

    def get_job(self, job_id: str) -> Job | None:
        """按 id 查询任务，返回副本而非内部对象。"""
        with self._lock:
            job = self._jobs.get(job_id)
            return job.copy() if job else None

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        """返回最近的任务（新的在前），最多 limit 条。"""
        with self._lock:
            jobs = list(self._jobs.values())[-max(1, limit):]
            return [job.copy().to_dict() for job in reversed(jobs)]

    def cancel(self, job_id: str) -> Job:
        """取消任务；只有排队中的任务能真正取消，运行中的任务无法中断。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            # 已开始执行的 C-GET 无法安全中断，直接拒绝。
            if job.status == "running":
                raise RuntimeError("job is already running")
            # 排队中的任务标记为 canceled，执行线程随后会跳过它。
            if job.status == "queued":
                job.status = "canceled"
                job.finished_at = _now()
                self._save_locked(job)
            return job.copy()

    def shutdown(self) -> None:
        """停止线程池，并把仍在排队、尚未执行的任务标记为 interrupted。"""
        self._executor.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            for job in self._jobs.values():
                if job.status == "queued":
                    job.status = "interrupted"
                    job.message = INTERRUPTED_MESSAGE
                    job.finished_at = _now()
                    self._save_locked(job)


def build_router(manager: RetrieveManager) -> APIRouter:
    """构造 /api/retrieves 的 REST 路由：提交、列表、详情与取消。"""
    router = APIRouter(prefix="/api/retrieves", tags=["retrieve"])

    @router.post("")
    def submit_job(payload: dict[str, Any]) -> JSONResponse:
        # 参数不合法 -> 400；队列已满 -> 429；创建成功 -> 202（任务异步执行）。
        filters = payload.get("filters") or {}
        if not isinstance(filters, dict):
            raise HTTPException(status_code=400, detail="filters must be an object")
        try:
            job = manager.submit(
                payload.get("source"),
                payload.get("level", "STUDY"),
                filters,
                operation=payload.get("operation", "get"),
            )
        except QueueFullError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(job.to_dict(), status_code=202)

    @router.get("")
    def list_jobs(limit: int = 50) -> list[dict[str, Any]]:
        return manager.list_jobs(limit)

    @router.get("/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        job = manager.get_job(job_id)
        # 找不到任务 -> 404。
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return job.to_dict()

    @router.delete("/{job_id}")
    def cancel_job(job_id: str) -> dict[str, Any]:
        # 任务不存在 -> 404；已在运行、无法取消 -> 409。
        try:
            job = manager.cancel(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return job.to_dict()

    return router
