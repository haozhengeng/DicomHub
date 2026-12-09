import socket
from pathlib import Path

from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom import AE
from pynetdicom.sop_class import (
    CTImageStorage,
    PatientRootQueryRetrieveInformationModelFind,
    PatientRootQueryRetrieveInformationModelMove,
)

from dicomhub.config import Destination, Settings
from dicomhub.scp import StoreSCP
from dicomhub.storage import InstanceStore

STUDY_UID = "1.2.826.0.1.3680043.10.2000.1"
SERIES_UID = "1.2.826.0.1.3680043.10.2000.1.1"
SOP_UID = "1.2.826.0.1.3680043.10.2000.1.1.1"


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
    ds.PatientBirthDate = "19800101"
    ds.PatientSex = "M"
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.Modality = "CT"
    ds.StudyDate = "20260101"
    ds.StudyDescription = "Chest"
    ds.SeriesNumber = "1"
    ds.InstanceNumber = "1"
    return ds


def _start(settings: Settings) -> tuple[InstanceStore, object]:
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    server = StoreSCP(settings, store).start()
    return store, server


def test_c_find_and_c_move(tmp_path: Path) -> None:
    dest_settings = Settings(
        ae_title="DEST",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path / "dest",
    )
    dest_store, dest_server = _start(dest_settings)

    main_settings = Settings(
        ae_title="MAINSCP",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path / "main",
        destinations={"DEST": Destination("127.0.0.1", dest_settings.dicom_port)},
    )
    main_store, main_server = _start(main_settings)
    main_store.save(_sample_ct())

    try:
        ae = AE(ae_title="QRSCU")
        ae.add_requested_context(PatientRootQueryRetrieveInformationModelFind)
        ae.add_requested_context(PatientRootQueryRetrieveInformationModelMove)
        assoc = ae.associate(
            "127.0.0.1", main_settings.dicom_port, ae_title="MAINSCP"
        )
        assert assoc.is_established

        identifier = Dataset()
        identifier.QueryRetrieveLevel = "STUDY"
        identifier.PatientID = "P001"
        identifier.PatientName = ""
        identifier.StudyInstanceUID = ""
        identifier.StudyDate = "20260101-20261231"

        matches = []
        for status, result in assoc.send_c_find(
            identifier, PatientRootQueryRetrieveInformationModelFind
        ):
            if getattr(status, "Status", None) == 0xFF00:
                matches.append(result)

        assert [str(m.StudyInstanceUID) for m in matches] == [STUDY_UID]
        assert str(matches[0].PatientName) == "Test^Patient"

        move_identifier = Dataset()
        move_identifier.QueryRetrieveLevel = "STUDY"
        move_identifier.StudyInstanceUID = STUDY_UID

        final_status = None
        for status, _ in assoc.send_c_move(
            move_identifier, "DEST", PatientRootQueryRetrieveInformationModelMove
        ):
            final_status = getattr(status, "Status", None)

        assert final_status == 0x0000
        assoc.release()
    finally:
        main_server.shutdown()
        main_server.server_close()
        dest_server.shutdown()
        dest_server.server_close()

    moved = dest_store.instances(STUDY_UID)
    assert len(moved) == 1
    assert moved[0]["sop_instance_uid"] == SOP_UID
