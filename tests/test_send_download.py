import io
import socket
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom.sop_class import CTImageStorage

from dicomhub.config import Destination, Settings
from dicomhub.scp import StoreSCP
from dicomhub.storage import InstanceStore
from dicomhub.web import create_app

STUDY_UID = "1.2.826.0.1.3680043.10.7100.1"
SERIES_UID = f"{STUDY_UID}.1"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sample_ct(sop_uid: str) -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = sop_uid
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = sop_uid
    ds.PatientName = "Web^Send"
    ds.PatientID = "WEB001"
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.Modality = "CT"
    return ds


def _local_store(tmp_path: Path) -> tuple[Settings, InstanceStore]:
    settings = Settings(ae_title="LOCAL", data_dir=tmp_path / "local")
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    for index in (1, 2):
        store.save(_sample_ct(f"{SERIES_UID}.{index}"))
    return settings, store


def _receiver(tmp_path: Path) -> tuple[Settings, InstanceStore, StoreSCP]:
    settings = Settings(
        ae_title="RECV",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path / "receiver",
    )
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    scp = StoreSCP(settings, store)
    scp.start()
    return settings, store, scp


def test_web_send_study_to_remote(tmp_path: Path) -> None:
    receiver_settings, receiver_store, scp = _receiver(tmp_path)
    try:
        settings, store = _local_store(tmp_path)
        settings.destinations = {
            "RECV": Destination("127.0.0.1", receiver_settings.dicom_port)
        }
        with TestClient(create_app(settings, store)) as client:
            response = client.post(
                "/api/remote/send",
                json={"source": "RECV", "level": "STUDY", "study_uid": STUDY_UID},
            )
    finally:
        scp.stop()

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["sent"] == 2
    assert body["failed"] == 0
    assert len(body["items"]) == 2
    assert len(receiver_store.instances(STUDY_UID)) == 2


def test_web_send_validates_payload(tmp_path: Path) -> None:
    settings, store = _local_store(tmp_path)
    settings.destinations = {"RECV": Destination("127.0.0.1", 104)}

    with TestClient(create_app(settings, store)) as client:
        unknown = client.post(
            "/api/remote/send",
            json={"source": "NOPE", "level": "STUDY", "study_uid": STUDY_UID},
        )
        assert unknown.status_code == 400

        missing_study = client.post(
            "/api/remote/send", json={"source": "RECV", "level": "STUDY"}
        )
        assert missing_study.status_code == 400

        missing_series = client.post(
            "/api/remote/send",
            json={"source": "RECV", "level": "SERIES", "study_uid": STUDY_UID},
        )
        assert missing_series.status_code == 400

        no_instances = client.post(
            "/api/remote/send",
            json={"source": "RECV", "level": "STUDY", "study_uid": "9.9.9"},
        )
        assert no_instances.status_code == 404


def test_download_series_zip(tmp_path: Path) -> None:
    settings, store = _local_store(tmp_path)

    with TestClient(create_app(settings, store)) as client:
        response = client.get(
            f"/api/studies/{STUDY_UID}/series/{SERIES_UID}/download"
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/zip")

        archive = zipfile.ZipFile(io.BytesIO(response.content))
        assert len(archive.namelist()) == 2
        assert all(name.endswith(".dcm") for name in archive.namelist())

        missing = client.get("/api/studies/9.9.9/series/9.9.9.1/download")
        assert missing.status_code == 404
