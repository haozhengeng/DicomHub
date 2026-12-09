"""磁盘上的 DICOM 文件存储，外加一份 SQLite 元数据索引。

文件按 StudyUID/SeriesUID/SOPUID.dcm 分层落盘，便于人工查看与整目录迁移；
SQLite 只存检索需要的字段，查询（C-FIND、C-MOVE、Web 列表）都走索引表。
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from pydicom import Dataset

from .deid import anonymize
from .dicomio import os_path, save_dataset
from .transcode import ensure_available, transcode as transcode_dataset

# 主键用 SOPInstanceUID：同一份实例重复接收时靠它实现幂等（配合 INSERT OR REPLACE）。
# study/series/patient 上的索引对应 C-FIND 最常用的过滤与分组维度。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS instances (
    sop_instance_uid     TEXT PRIMARY KEY,
    study_uid            TEXT NOT NULL,
    series_uid           TEXT NOT NULL,
    sop_class_uid        TEXT NOT NULL,
    modality             TEXT,
    patient_id           TEXT,
    patient_name         TEXT,
    patient_birth_date   TEXT,
    patient_sex          TEXT,
    study_date           TEXT,
    study_time           TEXT,
    study_id             TEXT,
    accession_number     TEXT,
    study_description    TEXT,
    series_number        TEXT,
    series_description   TEXT,
    instance_number      TEXT,
    number_of_frames     TEXT,
    file_path            TEXT NOT NULL,
    file_size            INTEGER NOT NULL,
    received_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_instances_study ON instances (study_uid);
CREATE INDEX IF NOT EXISTS idx_instances_series ON instances (series_uid);
CREATE INDEX IF NOT EXISTS idx_instances_patient ON instances (patient_id);
"""

# 首版 schema 之后追加的列；启动时会用 ALTER TABLE 补到旧数据库里。
_ADDED_COLUMNS = (
    "patient_birth_date",
    "patient_sex",
    "study_time",
    "study_id",
    "accession_number",
    "study_description",
    "series_number",
    "series_description",
    "instance_number",
    "number_of_frames",
)

# 插入列的顺序必须与 InstanceStore.save 里构造的 record 元组严格一致。
_INSERT_COLUMNS = (
    "sop_instance_uid",
    "study_uid",
    "series_uid",
    "sop_class_uid",
    "modality",
    "patient_id",
    "patient_name",
    "patient_birth_date",
    "patient_sex",
    "study_date",
    "study_time",
    "study_id",
    "accession_number",
    "study_description",
    "series_number",
    "series_description",
    "instance_number",
    "number_of_frames",
    "file_path",
    "file_size",
    "received_at",
)

# 重复收到的同一 SOPInstanceUID 直接覆盖旧行，避免索引里出现重复记录。
_INSERT_SQL = (
    f"INSERT OR REPLACE INTO instances ({', '.join(_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _INSERT_COLUMNS)})"
)


def _text(ds: Dataset, keyword: str) -> str:
    """取元素并转成字符串；缺失或空值统一写成空串，方便 SQL 里做 IS NULL/'' 过滤。"""
    value = ds.get(keyword)
    return "" if value is None else str(value)


def _safe_component(value: str) -> str:
    """把 UID 转成安全的文件/目录名：非字母数字及 ``.-_`` 之外一律替换成下划线。"""
    cleaned = "".join(ch if ch.isalnum() or ch in ".-_" else "_" for ch in value)
    return cleaned or "UNKNOWN"


class InstanceStore:
    """实例存储：负责落盘、写索引，以及给 C-FIND/C-MOVE/Web 提供查询。"""

    def __init__(
        self,
        root: Path,
        db_path: Path,
        deid_name: str | None = None,
        transcode_target: str | None = None,
    ) -> None:
        self.root = Path(root)
        self.db_path = Path(db_path)
        # None 表示关闭脱敏；空字符串表示仅清空 PatientName，非空则作为占位符。
        self.deid_name = deid_name
        # None 表示不转码（默认）；否则为 transcode.TARGETS 中的目标名称。
        self.transcode_target = transcode_target
        # 启动即校验转码目标：目标非法或缺少编码器插件时直接失败。
        ensure_available(transcode_target)

    def init_db(self) -> None:
        """建目录、建表并做旧库迁移；可重复调用。"""
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            self._migrate(conn)
            # 多个进程/线程可能同时初始化；WAL 只是优化项，不能因此让调用方失败。
            # WAL 允许读写在同库上并发进行（读不阻塞写），C-STORE 写入时 Web 仍可查询。
            # 切换到 WAL 需要短暂独占，遇到 database is locked 时重试若干次即可。
            for _ in range(10):
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError:
                    time.sleep(0.3)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """给旧版本数据库补齐后加的列；CREATE TABLE IF NOT EXISTS 不会更新已存在的表。"""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(instances)")}
        for column in _ADDED_COLUMNS:
            if column not in existing:
                conn.execute(f"ALTER TABLE instances ADD COLUMN {column} TEXT")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """每次操作新建连接（sqlite3 连接不能跨线程共享），退出时提交并关闭。

        timeout=15 让并发写入时等待锁而不是立刻抛 database is locked。
        """
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row  # 允许按列名取值，组装 dict 更直观
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _target(self, ds: Dataset) -> Path:
        """按 Study/Series/SOP UID 计算落盘路径，与 DICOM 层级一一对应。"""
        return (
            self.root
            / _safe_component(str(ds.StudyInstanceUID))
            / _safe_component(str(ds.SeriesInstanceUID))
            / f"{_safe_component(str(ds.SOPInstanceUID))}.dcm"
        )

    def _record(self, ds: Dataset, target: Path) -> tuple:
        """构造索引行；顺序必须与 _INSERT_COLUMNS 一致，缺失元素写成空串。"""
        return (
            str(ds.SOPInstanceUID),
            str(ds.StudyInstanceUID),
            str(ds.SeriesInstanceUID),
            _text(ds, "SOPClassUID"),
            _text(ds, "Modality"),
            _text(ds, "PatientID"),
            _text(ds, "PatientName"),
            _text(ds, "PatientBirthDate"),
            _text(ds, "PatientSex"),
            _text(ds, "StudyDate"),
            _text(ds, "StudyTime"),
            _text(ds, "StudyID"),
            _text(ds, "AccessionNumber"),
            _text(ds, "StudyDescription"),
            _text(ds, "SeriesNumber"),
            _text(ds, "SeriesDescription"),
            _text(ds, "InstanceNumber"),
            _text(ds, "NumberOfFrames"),
            str(target),
            Path(os_path(target)).stat().st_size,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def save(self, ds: Dataset) -> Path:
        """把一个实例写到磁盘并登记索引；返回落盘路径。

        构造时配置了脱敏占位符的话，先就地清除身份信息再落盘；配置了
        转码目标的话，随后把像素数据转到目标传输语法。C-STORE、STOW、
        C-GET 等所有入库路径都会经过这里。
        """
        if self.deid_name is not None:
            anonymize(ds, self.deid_name)
        # 脱敏后再转码：转码只改传输语法与像素数据，不影响已清除的身份标签。
        transcode_dataset(ds, self.transcode_target)

        target = self._target(ds)
        target.parent.mkdir(parents=True, exist_ok=True)
        save_dataset(ds, target)

        with self._connect() as conn:
            conn.execute(_INSERT_SQL, self._record(ds, target))
        return target

    def update(self, ds: Dataset, previous: dict[str, Any]) -> Path:
        """用编辑后的数据集覆盖原实例，并同步索引与文件位置。

        与 ``save`` 不同，这里不再执行脱敏/转码，确保用户的显式编辑被原样保留。
        Study/Series UID 变化时文件会移动到新目录，旧文件随后删除。
        """
        target = self._target(ds)
        target.parent.mkdir(parents=True, exist_ok=True)
        save_dataset(ds, target)

        old_path = Path(previous["file_path"])
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM instances WHERE sop_instance_uid = ?",
                (previous["sop_instance_uid"],),
            )
            conn.execute(_INSERT_SQL, self._record(ds, target))

        if os_path(old_path) != os_path(target) and Path(os_path(old_path)).is_file():
            Path(os_path(old_path)).unlink()
        return target

    def all_instances(self) -> list[dict[str, Any]]:
        """返回索引中的全部实例，供 C-FIND 匹配和 C-MOVE 选实例使用。"""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM instances").fetchall()
        return [dict(row) for row in rows]

    def studies(self) -> list[dict[str, Any]]:
        """按检查（Study）聚合：系列数、实例数、首末接收时间，最近接收的排在前面。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT study_uid,
                       MAX(patient_id)   AS patient_id,
                       MAX(patient_name) AS patient_name,
                       MAX(study_date)   AS study_date,
                       COUNT(DISTINCT series_uid) AS series_count,
                       COUNT(*)          AS instance_count,
                       MIN(received_at)  AS first_received_at,
                       MAX(received_at)  AS last_received_at
                FROM instances
                GROUP BY study_uid
                ORDER BY last_received_at DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def series(self, study_uid: str) -> list[dict[str, Any]]:
        """列出某检查下的系列及其实例计数。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT series_uid,
                       MAX(modality)    AS modality,
                       COUNT(*)         AS instance_count,
                       MAX(received_at) AS last_received_at
                FROM instances
                WHERE study_uid = ?
                GROUP BY series_uid
                ORDER BY series_uid
                """,
                (study_uid,),
            ).fetchall()
        return [dict(row) for row in rows]

    def instances(self, study_uid: str, series_uid: str | None = None) -> list[dict[str, Any]]:
        """列出实例；不传 series_uid 时返回整个检查的实例。"""
        sql = (
            "SELECT sop_instance_uid, series_uid, sop_class_uid, modality, "
            "number_of_frames, file_size, file_path, received_at, instance_number "
            "FROM instances WHERE study_uid = ?"
        )
        params: list[Any] = [study_uid]
        if series_uid is not None:
            sql += " AND series_uid = ?"
            params.append(series_uid)
        sql += " ORDER BY series_uid, sop_instance_uid"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def get_instance(self, sop_instance_uid: str) -> dict[str, Any] | None:
        """按 SOPInstanceUID 取单条记录；不存在时返回 None。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM instances WHERE sop_instance_uid = ?",
                (sop_instance_uid,),
            ).fetchone()
        return dict(row) if row else None

    def stats(self) -> dict[str, int]:
        """统计检查/系列/实例总数；系列用 study_uid||'/'||series_uid 去重避免跨检查重名。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(DISTINCT study_uid) AS studies, "
                "COUNT(DISTINCT study_uid || '/' || series_uid) AS series, "
                "COUNT(*) AS instances FROM instances"
            ).fetchone()
        return dict(row)
