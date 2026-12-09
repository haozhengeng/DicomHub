import json
import socket
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dicomhub import appconfig
from dicomhub.config import Destination, Settings
from dicomhub.remote import echo
from dicomhub.scp import StoreSCP
from dicomhub.storage import InstanceStore
from dicomhub.web import create_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _make_app(tmp_path: Path, scp: StoreSCP | None = None):
    settings = Settings(
        ae_title="LOCAL",
        bind_address="127.0.0.1",
        dicom_port=11112,
        web_port=8000,
        data_dir=tmp_path,
        destinations={"OLD": Destination("10.0.0.1", 104)},
    )
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    return settings, store, create_app(settings, store, scp=scp)


def test_get_config(tmp_path: Path) -> None:
    _, _, app = _make_app(tmp_path)
    with TestClient(app) as client:
        response = client.get("/api/system/config")

    assert response.status_code == 200
    body = response.json()
    assert body["ae_title"] == "LOCAL"
    assert body["dicom_port"] == 11112
    assert body["web_port"] == 8000
    assert body["destinations"] == [
        {"name": "OLD", "host": "10.0.0.1", "port": 104}
    ]
    assert body["scp_running"] is False


def test_invalid_config_is_rejected_atomically(tmp_path: Path) -> None:
    settings, _, app = _make_app(tmp_path)
    with TestClient(app) as client:
        bad_ae = client.put(
            "/api/system/config",
            json={"ae_title": "A" * 17, "dicom_port": 11113, "destinations": []},
        )
        assert bad_ae.status_code == 400

        bad_port = client.put(
            "/api/system/config",
            json={"ae_title": "NEW", "dicom_port": 70000, "destinations": []},
        )
        assert bad_port.status_code == 400

        same_port = client.put(
            "/api/system/config",
            json={"ae_title": "NEW", "dicom_port": 8000, "destinations": []},
        )
        assert same_port.status_code == 400

        duplicate = client.put(
            "/api/system/config",
            json={
                "ae_title": "NEW",
                "dicom_port": 11113,
                "destinations": [
                    {"name": "PACS", "host": "10.0.0.2", "port": 104},
                    {"name": "PACS", "host": "10.0.0.3", "port": 104},
                ],
            },
        )
        assert duplicate.status_code == 400

    # 全部失败后内存配置保持不变。
    assert settings.ae_title == "LOCAL"
    assert settings.dicom_port == 11112
    assert set(settings.destinations) == {"OLD"}
    assert not (tmp_path / "settings.json").exists()


def test_save_config_persists_and_applies(tmp_path: Path) -> None:
    settings, _, app = _make_app(tmp_path)
    with TestClient(app) as client:
        response = client.put(
            "/api/system/config",
            json={
                "ae_title": "newae",
                "dicom_port": 11113,
                "destinations": [
                    {"name": "PACS1", "host": "192.168.1.5", "port": 104}
                ],
            },
        )
        assert response.status_code == 200
        body = response.json()

    assert body["ae_title"] == "NEWAE"
    assert body["dicom_port"] == 11113
    assert body["move_destination"] == "NEWAE"
    assert body["destinations"] == [
        {"name": "PACS1", "host": "192.168.1.5", "port": 104}
    ]
    assert body["restart_required"] is True

    # 远程目标立即生效，无需重启。
    assert settings.destinations["PACS1"] == Destination("192.168.1.5", 104)

    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["ae_title"] == "NEWAE"
    assert saved["dicom_port"] == 11113
    assert saved["destinations"] == [
        {"name": "PACS1", "host": "192.168.1.5", "port": 104}
    ]


def test_saved_config_overrides_env(tmp_path: Path) -> None:
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "ae_title": "FILEAE",
                "dicom_port": 11114,
                "destinations": [
                    {"name": "PACS2", "host": "pacs.local", "port": 11112}
                ],
            }
        ),
        encoding="utf-8",
    )
    settings = Settings(
        data_dir=tmp_path,
        destinations={"ENV": Destination("10.0.0.9", 104)},
    )
    appconfig.load(settings)

    assert settings.ae_title == "FILEAE"
    assert settings.dicom_port == 11114
    assert set(settings.destinations) == {"PACS2"}


def test_update_restarts_running_scp(tmp_path: Path) -> None:
    old_port = _free_port()
    new_port = _free_port()
    settings = Settings(
        ae_title="OLD",
        bind_address="127.0.0.1",
        dicom_port=old_port,
        web_port=8000,
        data_dir=tmp_path,
    )
    store = InstanceStore(settings.storage_dir, settings.db_path)
    store.init_db()
    scp = StoreSCP(settings, store)
    scp.start()

    try:
        with TestClient(create_app(settings, store, scp=scp)) as client:
            response = client.put(
                "/api/system/config",
                json={"ae_title": "NEW", "dicom_port": new_port, "destinations": []},
            )
            assert response.status_code == 200
            body = response.json()
            assert body["scp_running"] is True
            assert body["restart_required"] is False

            # 新端口按新 AE Title 提供服务，旧端口已关闭。
            assert (
                echo(Destination("127.0.0.1", new_port), "NEW", calling_aet="CHECK")
                == 0x0000
            )
            with pytest.raises(Exception):
                echo(
                    Destination("127.0.0.1", old_port),
                    "NEW",
                    calling_aet="CHECK",
                )
    finally:
        scp.stop()
