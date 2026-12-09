import socket
from pathlib import Path

from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom.sop_class import CTImageStorage

from dicomhub.config import Destination, Settings
from dicomhub.retrieve import build_identifier, pull
from dicomhub.scp import StoreSCP
from dicomhub.storage import InstanceStore

STUDY_UID = "1.2.826.0.1.3680043.10.4000.1"
SERIES_UID = "1.2.826.0.1.3680043.10.4000.1.1"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sample_ct(suffix: str) -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = f"{SERIES_UID}.{suffix}"
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = f"{SERIES_UID}.{suffix}"
    ds.PatientName = "Get^Patient"
    ds.PatientID = "G001"
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.Modality = "CT"
    ds.StudyDate = "20260401"
    ds.InstanceNumber = suffix
    return ds


def test_c_get_pull(tmp_path: Path) -> None:
    remote_settings = Settings(
        ae_title="REMOTE",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path / "remote",
    )
    remote_store = InstanceStore(remote_settings.storage_dir, remote_settings.db_path)
    remote_store.init_db()
    remote_store.save(_sample_ct("1"))
    remote_store.save(_sample_ct("2"))
    server = StoreSCP(remote_settings, remote_store).start()

    local_settings = Settings(ae_title="LOCAL", data_dir=tmp_path / "local")
    local_store = InstanceStore(local_settings.storage_dir, local_settings.db_path)
    local_store.init_db()

    try:
        identifier = build_identifier("STUDY", {"StudyInstanceUID": STUDY_UID})
        result = pull(
            local_store,
            Destination("127.0.0.1", remote_settings.dicom_port),
            identifier,
            calling_aet="LOCAL",
            called_aet="REMOTE",
        )
    finally:
        server.shutdown()
        server.server_close()

    assert result.status == 0x0000
    assert result.received == 2
    assert len(local_store.instances(STUDY_UID)) == 2
