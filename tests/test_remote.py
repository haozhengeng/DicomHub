import socket
import time
from pathlib import Path

from fastapi.testclient import TestClient
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom.sop_class import CTImageStorage

from dicomhub.config import Destination, Settings
from dicomhub.jobs import TERMINAL_STATES, RetrieveManager
from dicomhub.remote import build_find_identifier, echo, find
from dicomhub.scp import StoreSCP
from dicomhub.storage import InstanceStore
from dicomhub.web import create_app

STUDY_UID = "1.2.826.0.1.3680043.10.6000.1"
SERIES_UID = f"{STUDY_UID}.1"
SOP_UID = f"{SERIES_UID}.1"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sample_ct() -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = SOP_UID
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = SOP_UID
    ds.PatientName = "Remote^Patient"
    ds.PatientID = "R001"
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.Modality = "CT"
    ds.StudyDate = "20260701"
    ds.StudyDescription = "Remote Chest"
    ds.InstanceNumber = "1"
    return ds


def _start_remote(tmp_path: Path) -> tuple[Settings, InstanceStore, object]:
    settings = Settings(
        ae_title="REMOTE",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path / "remote",
    )
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    store.save(_sample_ct())
    return settings, store, StoreSCP(settings, store).start()


def _stop(server: object) -> None:
    server.shutdown()
    server.server_close()


def test_find_returns_matches(tmp_path: Path) -> None:
    remote, _, server = _start_remote(tmp_path)
    try:
        result = find(
            Destination("127.0.0.1", remote.dicom_port),
            "REMOTE",
            build_find_identifier("STUDY", {"StudyInstanceUID": STUDY_UID}),
            calling_aet="LOCAL",
        )
    finally:
        _stop(server)

    assert result.status == 0x0000
    assert len(result.matches) == 1
    # DICOM JSON 的键是 8 位十六进制 tag。
    assert result.matches[0]["0020000D"]["Value"] == [STUDY_UID]
    assert result.matches[0]["00100020"]["Value"] == ["R001"]


def test_echo_against_scp(tmp_path: Path) -> None:
    remote, _, server = _start_remote(tmp_path)
    try:
        status = echo(
            Destination("127.0.0.1", remote.dicom_port),
            "REMOTE",
            calling_aet="LOCAL",
        )
    finally:
        _stop(server)

    assert status == 0x0000


def test_api_remote_find(tmp_path: Path) -> None:
    remote, _, server = _start_remote(tmp_path)
    settings = Settings(
        ae_title="LOCAL",
        data_dir=tmp_path / "local",
        destinations={"REMOTE": Destination("127.0.0.1", remote.dicom_port)},
    )
    store = InstanceStore(settings.storage_dir, settings.db_path)

    try:
        with TestClient(create_app(settings, store)) as client:
            echo_response = client.post(
                "/api/remote/echo", json={"source": "REMOTE"}
            )
            assert echo_response.status_code == 200
            assert echo_response.json()["ok"] is True
            assert echo_response.json()["status"] == "0x0000"

            response = client.post(
                "/api/remote/find",
                json={
                    "source": "REMOTE",
                    "level": "STUDY",
                    "filters": {"StudyInstanceUID": STUDY_UID},
                },
            )
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "0x0000"
            assert body["count"] == 1
            assert body["matches"][0]["0020000D"]["Value"] == [STUDY_UID]

            # 未知来源直接拒绝，不会尝试建立关联。
            bad = client.post(
                "/api/remote/find",
                json={"source": "NOPE", "level": "STUDY", "filters": {}},
            )
            assert bad.status_code == 400

            bad_echo = client.post("/api/remote/echo", json={"source": "NOPE"})
            assert bad_echo.status_code == 400
    finally:
        _stop(server)


def test_move_job_pushes_to_local_scp(tmp_path: Path) -> None:
    remote_port = _free_port()
    local_settings = Settings(
        ae_title="LOCAL",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path / "local",
        destinations={"REMOTE": Destination("127.0.0.1", remote_port)},
    )
    local_store = InstanceStore(local_settings.storage_dir, local_settings.db_path)
    local_store.init_db()
    local_server = StoreSCP(local_settings, local_store).start()

    # 远端 PACS 必须登记推送目标 AE -> 本机 SCP 的地址。
    remote_settings = Settings(
        ae_title="REMOTE",
        bind_address="127.0.0.1",
        dicom_port=remote_port,
        data_dir=tmp_path / "remote",
        destinations={
            "LOCAL": Destination("127.0.0.1", local_settings.dicom_port)
        },
    )
    remote_store = InstanceStore(remote_settings.storage_dir, remote_settings.db_path)
    remote_store.init_db()
    remote_store.save(_sample_ct())
    remote_server = StoreSCP(remote_settings, remote_store).start()

    manager = RetrieveManager(local_store, local_settings)
    try:
        job = manager.submit(
            "REMOTE",
            "STUDY",
            {"StudyInstanceUID": STUDY_UID},
            operation="move",
        )
        deadline = time.time() + 20
        result = manager.get_job(job.id)
        while time.time() < deadline:
            result = manager.get_job(job.id)
            if result is not None and result.status in TERMINAL_STATES:
                break
            time.sleep(0.1)
    finally:
        manager.shutdown()
        _stop(local_server)
        _stop(remote_server)

    assert result.status == "completed"
    assert result.operation == "move"
    assert result.completed == 1
    # 推送目标是本机 SCP，因此本地实例数增加 1。
    assert result.received == 1
    assert len(local_store.instances(STUDY_UID)) == 1
