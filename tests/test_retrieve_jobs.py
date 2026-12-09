import socket
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom.sop_class import CTImageStorage

from dicomhub.config import Destination, Settings
from dicomhub.jobs import TERMINAL_STATES, RetrieveManager
from dicomhub.scp import StoreSCP
from dicomhub.storage import InstanceStore
from dicomhub.web import create_app

STUDY_A = "1.2.826.0.1.3680043.10.5000.1"
STUDY_B = "1.2.826.0.1.3680043.10.5000.2"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sample_ct(study_uid: str) -> Dataset:
    series_uid = f"{study_uid}.1"
    sop_uid = f"{series_uid}.1"
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = sop_uid
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = sop_uid
    ds.PatientName = "Queue^Patient"
    ds.PatientID = "Q001"
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.Modality = "CT"
    ds.StudyDate = "20260501"
    ds.InstanceNumber = "1"
    return ds


def _start_remote(tmp_path: Path) -> tuple[Settings, object]:
    settings = Settings(
        ae_title="REMOTE",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path / "remote",
    )
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    store.save(_sample_ct(STUDY_A))
    store.save(_sample_ct(STUDY_B))
    return settings, StoreSCP(settings, store).start()


def _local_settings(tmp_path: Path, remote_port: int) -> Settings:
    return Settings(
        ae_title="LOCAL",
        data_dir=tmp_path / "local",
        destinations={"REMOTE": Destination("127.0.0.1", remote_port)},
    )


def _wait(manager: RetrieveManager, job_id: str, timeout: float = 20) -> object:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = manager.get_job(job_id)
        if job is not None and job.status in TERMINAL_STATES:
            return job
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not finish in time")


def test_manager_runs_jobs_concurrently(tmp_path: Path) -> None:
    remote, server = _start_remote(tmp_path)
    settings = _local_settings(tmp_path, remote.dicom_port)
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    manager = RetrieveManager(store, settings, max_workers=2)

    try:
        jobs = [
            manager.submit("REMOTE", "STUDY", {"StudyInstanceUID": uid})
            for uid in (STUDY_A, STUDY_B)
        ]
        results = [_wait(manager, job.id) for job in jobs]
    finally:
        manager.shutdown()
        server.shutdown()
        server.server_close()

    assert [result.status for result in results] == ["completed", "completed"]
    assert [result.received for result in results] == [1, 1]
    assert len(store.instances(STUDY_A)) == 1
    assert len(store.instances(STUDY_B)) == 1


def test_manager_validates_requests(tmp_path: Path) -> None:
    settings = Settings(
        ae_title="LOCAL",
        data_dir=tmp_path / "local",
        destinations={"SRC": Destination("127.0.0.1", 11112)},
    )
    manager = RetrieveManager(
        InstanceStore(settings.storage_dir, settings.db_path), settings
    )
    try:
        with pytest.raises(ValueError):
            manager.submit("NOPE", "STUDY", {"StudyInstanceUID": "1.2.3"})
        with pytest.raises(ValueError):
            manager.submit("SRC", "STUDY", {})
    finally:
        manager.shutdown()


def test_api_submit_and_poll(tmp_path: Path) -> None:
    remote, server = _start_remote(tmp_path)
    settings = _local_settings(tmp_path, remote.dicom_port)
    store = InstanceStore(settings.storage_dir, settings.db_path)

    try:
        with TestClient(create_app(settings, store)) as client:
            response = client.post(
                "/api/retrieves",
                json={
                    "source": "REMOTE",
                    "level": "STUDY",
                    "filters": {"StudyInstanceUID": STUDY_A},
                },
            )
            assert response.status_code == 202
            job_id = response.json()["id"]

            deadline = time.time() + 20
            while time.time() < deadline:
                job = client.get(f"/api/retrieves/{job_id}").json()
                if job["status"] in TERMINAL_STATES:
                    break
                time.sleep(0.1)

            assert job["status"] == "completed"
            assert job["received"] == 1
            assert job["status_code"] == "0x0000"
            assert client.get("/api/retrieves").json()[0]["id"] == job_id

            response = client.post(
                "/api/retrieves",
                json={"source": "NOPE", "level": "STUDY", "filters": {}},
            )
            assert response.status_code == 400
            assert client.get("/api/retrieves/unknown").status_code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_jobs_survive_restart(tmp_path: Path) -> None:
    settings = Settings(
        ae_title="LOCAL",
        data_dir=tmp_path / "local",
        destinations={"DEAD": Destination("127.0.0.1", _free_port())},
    )
    store = InstanceStore(settings.storage_dir, settings.db_path)

    manager = RetrieveManager(store, settings)
    job = manager.submit("DEAD", "STUDY", {"StudyInstanceUID": STUDY_A})
    result = _wait(manager, job.id)
    assert result.status == "failed"
    manager.shutdown()

    revived = RetrieveManager(store, settings)
    try:
        restored = revived.get_job(job.id)
        assert restored is not None
        assert restored.status == "failed"
        assert revived.list_jobs()[0]["id"] == job.id
    finally:
        revived.shutdown()


def test_unfinished_jobs_marked_interrupted_on_startup(tmp_path: Path) -> None:
    settings = Settings(ae_title="LOCAL", data_dir=tmp_path / "local")
    store = InstanceStore(settings.storage_dir, settings.db_path)
    RetrieveManager(store, settings).shutdown()

    with sqlite3.connect(settings.jobs_db_path) as conn:
        conn.execute(
            "INSERT INTO retrieve_jobs (id, source, level, filters, status, "
            "created_at, received, completed, failed, warning, message) "
            "VALUES ('stale', 'SRC', 'STUDY', '{}', 'running', "
            "'2026-01-01T00:00:00+00:00', 3, 0, 0, 0, '')"
        )

    revived = RetrieveManager(store, settings)
    try:
        job = revived.get_job("stale")
        assert job is not None
        assert job.status == "interrupted"
        assert job.finished_at is not None
    finally:
        revived.shutdown()


def test_old_jobs_table_gains_operation_column(tmp_path: Path) -> None:
    settings = Settings(ae_title="LOCAL", data_dir=tmp_path / "local")
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()

    # 模拟旧版本数据库：表里没有 operation 列。
    settings.jobs_db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(settings.jobs_db_path) as conn:
        conn.execute(
            """
            CREATE TABLE retrieve_jobs (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                level TEXT NOT NULL,
                filters TEXT NOT NULL,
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
        conn.execute(
            "INSERT INTO retrieve_jobs (id, source, level, filters, status, "
            "created_at, received, completed, failed, warning, message) "
            "VALUES ('old', 'SRC', 'STUDY', '{}', 'completed', "
            "'2026-01-01T00:00:00+00:00', 1, 1, 0, 0, '')"
        )

    manager = RetrieveManager(store, settings)
    try:
        job = manager.get_job("old")
        assert job is not None
        assert job.operation == "get"
    finally:
        manager.shutdown()
