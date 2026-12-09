from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian

from dicomhub.config import Settings
from dicomhub.storage import InstanceStore
from dicomhub.web import create_app

STUDY_UID = "1.2.826.0.1.3680043.10.8000.1"
SERIES_UID = f"{STUDY_UID}.1"
SOP_UID = f"{SERIES_UID}.1"


def _dataset(sop_uid: str = SOP_UID, study_uid: str = STUDY_UID) -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = sop_uid
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = sop_uid
    ds.PatientName = "EDIT^Patient"
    ds.PatientID = "EDIT001"
    ds.PatientBirthDate = ""
    ds.PatientSex = ""
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = f"{study_uid}.1"
    ds.Modality = "CT"
    ds.StudyDate = "20261201"
    ds.StudyTime = "120000"
    ds.StudyDescription = "Edit Test"
    ds.SeriesNumber = "1"
    ds.InstanceNumber = "1"
    ds.Rows = 2
    ds.Columns = 2
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.PixelData = np.array([[1, 2], [3, 4]], dtype="<u2").tobytes()
    return ds


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(data_dir=tmp_path, deid_enabled=False)
    store = InstanceStore(
        settings.storage_dir, settings.db_path, None, None
    )
    store.init_db()
    store.save(_dataset())
    with TestClient(create_app(settings, store)) as test_client:
        yield test_client


def test_tag_crud(client: TestClient) -> None:
    response = client.get(f"/api/instances/{SOP_UID}/tags")
    assert response.status_code == 200
    body = response.json()
    values = {item["tag"]: item for item in body["tags"]}
    assert values["00100010"]["value"] == "EDIT^Patient"
    assert values["7FE00010"]["editable"] is False

    response = client.put(
        f"/api/instances/{SOP_UID}/tags",
        json={
            "changes": [
                {"action": "set", "tag": "00100010", "value": "CHANGED^Name"},
                {"action": "set", "tag": "00101010", "vr": "AS", "value": "050Y"},
                {"action": "delete", "tag": "00081030"},
            ]
        },
    )
    assert response.status_code == 200
    values = {item["tag"]: item for item in response.json()["tags"]}
    assert values["00100010"]["value"] == "CHANGED^Name"
    assert values["00101010"]["value"] == "050Y"
    assert "00081030" not in values

    assert client.get("/api/stats").json()["instances"] == 1


def test_protected_tags_rejected(client: TestClient) -> None:
    response = client.put(
        f"/api/instances/{SOP_UID}/tags",
        json={"changes": [{"action": "set", "tag": "00080018", "value": "1.2.3"}]},
    )
    assert response.status_code == 400


def test_batch_anonymize_and_transcode(client: TestClient) -> None:
    response = client.post("/api/batch/anonymize", json={"study_uid": STUDY_UID})
    assert response.status_code == 200
    assert response.json()["processed"] == 1

    tags = client.get(f"/api/instances/{SOP_UID}/tags").json()["tags"]
    values = {item["tag"]: item["value"] for item in tags}
    assert values["00100010"] == "ANONYMOUS"
    assert values["00100020"] == "EDIT001"

    response = client.post(
        "/api/batch/transcode",
        json={"study_uid": STUDY_UID, "target": "explicit-vr-le"},
    )
    assert response.status_code == 200
    assert response.json()["processed"] == 1


def test_batch_convert_png_and_jpeg(client: TestClient) -> None:
    for fmt, magic in (("png", b"\x89PNG"), ("jpeg", b"\xff\xd8\xff")):
        response = client.post(
            "/api/batch/convert", json={"study_uid": STUDY_UID, "format": fmt}
        )
        assert response.status_code == 200
        assert response.headers["x-image-count"] == "1"
        import io
        import zipfile

        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = archive.namelist()
            assert len(names) == 1
            assert archive.read(names[0]).startswith(magic)


def test_raw_image_to_dicom(client: TestClient) -> None:
    pixels = np.array([[10, 20], [30, 40]], dtype="<u2").tobytes()
    response = client.post(
        "/api/images/to-dicom?rows=2&columns=2&patient_id=RAW001",
        content=pixels,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["frames"] == 1
    assert client.get("/api/stats").json()["instances"] == 2

    described = client.get(
        f"/api/instances/{body['sop_instance_uid']}/pixels"
    ).json()
    assert described["rows"] == 2
    assert described["columns"] == 2
