import socket
from pathlib import Path

from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom import AE
from pynetdicom.sop_class import CTImageStorage

from dicomhub.config import Settings
from dicomhub.scp import StoreSCP
from dicomhub.storage import InstanceStore

STUDY_UID = "1.2.826.0.1.3680043.10.1000.1"
SERIES_UID = "1.2.826.0.1.3680043.10.1000.1.1"
SOP_UID = "1.2.826.0.1.3680043.10.1000.1.1.1"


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
    ds.PatientName = "Test^Patient"
    ds.PatientID = "P001"
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.Modality = "CT"
    ds.StudyDate = "20260101"
    return ds


def test_receives_c_store(tmp_path: Path) -> None:
    settings = Settings(
        ae_title="TESTSCP",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path,
    )
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    scp = StoreSCP(settings, store)

    server = scp.start()
    try:
        ae = AE(ae_title="TESTSCU")
        ae.add_requested_context(CTImageStorage)

        assoc = ae.associate(
            "127.0.0.1", settings.dicom_port, ae_title="TESTSCP"
        )
        assert assoc.is_established
        status = assoc.send_c_store(_sample_ct())
        assert status.Status == 0x0000
        assoc.release()
    finally:
        server.shutdown()
        server.server_close()

    rows = store.instances(STUDY_UID)
    assert len(rows) == 1
    assert Path(rows[0]["file_path"]).is_file()
    assert store.stats() == {"studies": 1, "series": 1, "instances": 1}
