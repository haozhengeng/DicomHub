import socket
from pathlib import Path

from fastapi.testclient import TestClient
from pydicom.dataset import Dataset

from dicomhub import worklist
from dicomhub.config import Destination, Settings
from dicomhub.scp import StoreSCP
from dicomhub.storage import InstanceStore
from dicomhub.web import create_app
from dicomhub.worklist import WorklistStore


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _register(store: WorklistStore, **overrides) -> dict:
    payload = {
        "patient_id": "P001",
        "patient_name": "张三",
        "patient_sex": "M",
        "patient_birth_date": "1980-01-02",
        "accession_number": "ACC001",
        "modality": "CT",
        "sps_start_date": "2026-12-09",
        "sps_start_time": "14:30",
        "station_ae": "CT1",
        "study_description": "胸部平扫",
        "requested_procedure_description": "胸部 CT",
    }
    payload.update(overrides)
    return store.add_item(payload)


def _mwl_identifier(station: str, day: str, modality: str) -> Dataset:
    sps = Dataset()
    sps.ScheduledStationAETitle = station
    sps.ScheduledProcedureStepStartDate = day
    sps.Modality = modality
    identifier = Dataset()
    identifier.ScheduledProcedureStepSequence = [sps]
    return identifier


def test_worklist_store_crud_and_match(tmp_path: Path) -> None:
    store = WorklistStore(tmp_path / "worklist.sqlite3")
    store.init_db()

    item = _register(store)
    assert item["sps_start_date"] == "20261209"
    assert item["sps_start_time"] == "143000"
    assert item["study_instance_uid"]
    assert item["sps_id"]
    assert item["requested_procedure_id"]

    assert len(store.list_items()) == 1
    assert len(store.match(_mwl_identifier("CT1", "20261209", "CT"))) == 1
    assert len(store.match(_mwl_identifier("MR1", "20261209", "CT"))) == 0
    # 日期范围与通配符匹配。
    assert len(store.match(_mwl_identifier("CT*", "20261201-20261231", "CT"))) == 1

    updated = store.update_item(item["id"], {"sps_status": "COMPLETED"})
    assert updated is not None
    assert updated["sps_status"] == "COMPLETED"
    assert len(store.list_items("COMPLETED")) == 1
    assert len(store.list_items("SCHEDULED")) == 0

    assert store.delete_item(item["id"]) is True
    assert store.get_item(item["id"]) is None


def test_worklist_rejects_invalid_payload(tmp_path: Path) -> None:
    store = WorklistStore(tmp_path / "worklist.sqlite3")
    store.init_db()
    for payload, message in (
        ({"patient_id": "", "patient_name": "张三", "modality": "CT",
          "sps_start_date": "20261209"}, "患者 ID"),
        ({"patient_id": "P1", "patient_name": "", "modality": "CT",
          "sps_start_date": "20261209"}, "患者姓名"),
        ({"patient_id": "P1", "patient_name": "张三", "modality": "CT",
          "sps_start_date": "2026-13-40"}, "日期"),
        ({"patient_id": "P1", "patient_name": "张三", "modality": "",
          "sps_start_date": "20261209"}, "模态"),
    ):
        try:
            store.add_item(payload)
        except ValueError as exc:
            assert message in str(exc)
        else:
            raise AssertionError(f"expected ValueError for {payload}")


def test_mwl_scp_returns_registered_item(tmp_path: Path) -> None:
    settings = Settings(
        ae_title="MWLSCP",
        bind_address="127.0.0.1",
        dicom_port=_free_port(),
        data_dir=tmp_path / "scp",
    )
    wl = WorklistStore(settings.worklist_db_path)
    wl.init_db()
    _register(wl)

    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    scp = StoreSCP(settings, store)
    scp.start()
    try:
        matches = worklist.query(
            Destination("127.0.0.1", settings.dicom_port),
            "MWLSCP",
            {"date": "20261209", "modality": "CT"},
        )
        assert len(matches) == 1
        assert matches[0]["00100020"]["Value"] == ["P001"]
        assert matches[0]["00080050"]["Value"] == ["ACC001"]
        # 步骤序列里应包含执行 AE 与登记状态。
        steps = matches[0]["00400100"]["Value"][0]
        assert steps["00400009"]["Value"] == [wl.list_items()[0]["sps_id"]]

        empty = worklist.query(
            Destination("127.0.0.1", settings.dicom_port),
            "MWLSCP",
            {"date": "20261210"},
        )
        assert empty == []
    finally:
        scp.stop()


def test_worklist_api_crud(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        created = client.post(
            "/api/worklist",
            json={
                "patient_id": "API001",
                "patient_name": "李四",
                "modality": "MR",
                "sps_start_date": "2026-12-10",
            },
        )
        assert created.status_code == 200
        item = created.json()
        assert item["sps_status"] == "SCHEDULED"

        listed = client.get("/api/worklist").json()
        assert listed["count"] == 1

        updated = client.put(
            f"/api/worklist/{item['id']}", json={"sps_status": "ARRIVED"}
        )
        assert updated.status_code == 200
        assert updated.json()["sps_status"] == "ARRIVED"

        invalid = client.put(
            f"/api/worklist/{item['id']}", json={"sps_status": "UNKNOWN"}
        )
        assert invalid.status_code == 400

        deleted = client.delete(f"/api/worklist/{item['id']}")
        assert deleted.status_code == 200
        assert client.get("/api/worklist").json()["count"] == 0

        unknown_source = client.post(
            "/api/worklist/query", json={"source": "NOPE"}
        )
        assert unknown_source.status_code == 400
