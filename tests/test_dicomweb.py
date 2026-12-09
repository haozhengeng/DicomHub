from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom.sop_class import CTImageStorage

from dicomhub.config import Settings
from dicomhub.dicomio import save_dataset
from dicomhub.storage import InstanceStore
from dicomhub.web import create_app

STUDY_UID = "1.2.826.0.1.3680043.10.3000.1"
SERIES_UID = "1.2.826.0.1.3680043.10.3000.1.1"
SOP_UID = "1.2.826.0.1.3680043.10.3000.1.1.1"


def _sample_ct() -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = SOP_UID
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = SOP_UID
    ds.PatientName = "Web^Patient"
    ds.PatientID = "WEB1"
    ds.PatientBirthDate = "19900101"
    ds.PatientSex = "F"
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.Modality = "CT"
    ds.StudyDate = "20260202"
    ds.StudyDescription = "Head"
    ds.AccessionNumber = "ACC1"
    ds.SeriesNumber = "2"
    ds.SeriesDescription = "Axial"
    ds.InstanceNumber = "1"
    return ds


def _client(tmp_path: Path) -> TestClient:
    settings = Settings(ae_title="WEB", data_dir=tmp_path)
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    store.save(_sample_ct())
    return TestClient(create_app(settings, store))


def test_qido_rs(tmp_path: Path) -> None:
    client = _client(tmp_path)

    response = client.get(
        "/dicomweb/studies",
        params={"PatientID": "WEB1", "StudyDate": "20260101-20261231"},
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["0020000D"]["Value"] == [STUDY_UID]
    assert body[0]["00100020"]["Value"] == ["WEB1"]
    assert body[0]["00201206"]["Value"] == [1]
    assert body[0]["00201208"]["Value"] == [1]

    response = client.get("/dicomweb/studies", params={"PatientName": "NOPE*"})
    assert response.status_code == 204

    response = client.get(f"/dicomweb/studies/{STUDY_UID}/series")
    assert response.status_code == 200
    series = response.json()
    assert len(series) == 1
    assert series[0]["0020000E"]["Value"] == [SERIES_UID]
    assert series[0]["00201209"]["Value"] == [1]
    response = client.get(f"/dicomweb/studies/{STUDY_UID}/series/{SERIES_UID}/instances")
    assert response.status_code == 200
    instances = response.json()
    assert instances[0]["00080018"]["Value"] == [SOP_UID]


def test_wado_rs(tmp_path: Path) -> None:
    client = _client(tmp_path)

    response = client.get(f"/dicomweb/studies/{STUDY_UID}/metadata")
    assert response.status_code == 200
    metadata = response.json()
    assert len(metadata) == 1
    assert metadata[0]["0020000D"]["Value"] == [STUDY_UID]
    assert "7FE00010" not in metadata[0]

    url = f"/dicomweb/studies/{STUDY_UID}/series/{SERIES_UID}/instances/{SOP_UID}"
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("multipart/related")
    assert b"Content-Type: application/dicom" in response.content

    response = client.get(url, headers={"Accept": "application/dicom"})
    assert response.status_code == 200
    assert response.content[128:132] == b"DICM"

    response = client.get(f"/dicomweb/studies/{STUDY_UID}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("multipart/related")


def _frame_ct() -> Dataset:
    ds = _sample_ct()
    ds.Rows = 2
    ds.Columns = 2
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.PixelData = np.array([[0, 1000], [2000, 3000]], dtype=np.uint16).tobytes()
    return ds


def _multipart_body(payloads: list[bytes], boundary: str) -> bytes:
    body = b""
    for payload in payloads:
        body += (
            f"--{boundary}\r\nContent-Type: application/dicom\r\n\r\n".encode("ascii")
            + payload
            + b"\r\n"
        )
    return body + f"--{boundary}--\r\n".encode("ascii")


def test_stow_rs(tmp_path: Path) -> None:
    settings = Settings(ae_title="WEB", data_dir=tmp_path)
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    client = TestClient(create_app(settings, store))

    payloads = []
    for suffix in ("2", "3"):
        ds = _sample_ct()
        sop_uid = f"{SOP_UID}.{suffix}"
        ds.file_meta.MediaStorageSOPInstanceUID = sop_uid
        ds.SOPInstanceUID = sop_uid
        path = save_dataset(ds, tmp_path / f"{suffix}.dcm")
        payloads.append(path.read_bytes())

    boundary = "dicomhub-boundary"
    response = client.post(
        "/dicomweb/studies",
        content=_multipart_body(payloads, boundary),
        headers={
            "Content-Type": (
                f'multipart/related; type="application/dicom"; boundary={boundary}'
            )
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["00081199"]["Value"]) == 2
    assert store.stats()["instances"] == 2


def test_wado_frames(tmp_path: Path) -> None:
    settings = Settings(ae_title="WEB", data_dir=tmp_path)
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    store.save(_frame_ct())
    client = TestClient(create_app(settings, store))

    url = f"/dicomweb/studies/{STUDY_UID}/series/{SERIES_UID}/instances/{SOP_UID}/frames/1"
    response = client.get(url, headers={"Accept": "image/png"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG")

    response = client.get(url, headers={"Accept": "image/jpeg"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"

    response = client.get(url.replace("/frames/1", "/frames/9"))
    assert response.status_code == 404
