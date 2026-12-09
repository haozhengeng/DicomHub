import socket
from pathlib import Path

import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from pynetdicom.sop_class import CTImageStorage

from dicomhub.config import Settings
from dicomhub.dicomio import save_dataset
from dicomhub.scp import StoreSCP
from dicomhub.scu import send
from dicomhub.storage import InstanceStore

STUDY_UID = "1.2.826.0.1.3680043.10.7000.1"
SERIES_UID = f"{STUDY_UID}.1"
SOP_UID = f"{SERIES_UID}.1"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sample_ct(sop_uid: str = SOP_UID) -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = sop_uid
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = sop_uid
    ds.PatientName = "Send^Patient"
    ds.PatientID = "S001"
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.Modality = "CT"
    ds.StudyDate = "20260801"
    return ds


def test_send_c_store_to_scp(tmp_path: Path) -> None:
    settings = Settings(
        ae_title="RECEIVER",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path / "receiver",
    )
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    server = StoreSCP(settings, store).start()

    try:
        # 先把两个实例写成文件，模拟从本地磁盘发起发送。
        paths = []
        for index in (1, 2):
            path = tmp_path / f"instance-{index}.dcm"
            save_dataset(_sample_ct(f"{SOP_UID}.{index}"), path)
            paths.append(path)

        result = send(
            "127.0.0.1",
            settings.dicom_port,
            "RECEIVER",
            paths,
            calling_aet="SENDER",
        )
    finally:
        server.shutdown()
        server.server_close()

    assert result.sent == 2
    assert result.failed == 0
    assert [item.status for item in result.items] == [0x0000, 0x0000]
    assert len(store.instances(STUDY_UID)) == 2


def test_send_rejects_unreachable_target(tmp_path: Path) -> None:
    path = tmp_path / "instance.dcm"
    save_dataset(_sample_ct(), path)

    # 没有任何服务监听的端口：建立关联会失败。
    with pytest.raises(RuntimeError):
        send("127.0.0.1", _free_port(), "NOPE", [path], calling_aet="SENDER")
