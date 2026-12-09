import logging
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from dicomhub import logs
from dicomhub.config import Settings
from dicomhub.web import create_app


def test_daily_handler_writes_and_cleans(tmp_path: Path) -> None:
    old_day = (date.today() - timedelta(days=10)).isoformat()
    old_file = tmp_path / f"dicomhub-{old_day}.log"
    old_file.write_text("old\n", encoding="utf-8")

    handler = logs.DailyFileHandler(tmp_path, retention_days=3)
    handler.setFormatter(logging.Formatter(logs.FORMAT))
    handler.open_today()
    record = logging.LogRecord(
        "dicomhub.test", logging.WARNING, __file__, 1, "通讯测试 %s", ("PACS",), None
    )
    handler.emit(record)
    handler.close()

    today_file = tmp_path / f"dicomhub-{date.today().isoformat()}.log"
    text = today_file.read_text(encoding="utf-8")
    assert "通讯测试 PACS" in text
    assert "WARNING" in text
    # 超过保留天数的文件被清理。
    assert not old_file.exists()


def test_emit_after_close_is_silent(tmp_path: Path, capsys) -> None:
    handler = logs.DailyFileHandler(tmp_path)
    handler.setFormatter(logging.Formatter(logs.FORMAT))
    handler.open_today()
    handler.close()

    # 关闭后（如进程退出时）迟到的记录应被丢弃，而不是打印 Logging error。
    record = logging.LogRecord(
        "dicomhub.test", logging.INFO, __file__, 1, "关闭后写入", (), None
    )
    handler.emit(record)
    assert capsys.readouterr().err == ""


def test_log_api_lists_filters_and_rejects_traversal(tmp_path: Path) -> None:
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    (tmp_path / "logs").mkdir(parents=True)
    (tmp_path / "logs" / f"dicomhub-{today}.log").write_text(
        "\n".join(
            [
                "2026-12-09 10:00:00,000 INFO    dicomhub.scp: stored 1.2.3",
                "2026-12-09 10:00:01,000 WARNING dicomhub.scu: slow peer",
                "2026-12-09 10:00:02,000 ERROR   dicomhub.web: 通讯失败 PACS",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "logs" / f"dicomhub-{yesterday}.log").write_text(
        "2026-12-08 09:00:00,000 INFO    dicomhub.scp: yesterday\n",
        encoding="utf-8",
    )

    settings = Settings(data_dir=tmp_path, log_retention_days=7)
    with TestClient(create_app(settings)) as client:
        dates = client.get("/api/system/logs/dates")
        assert dates.status_code == 200
        assert dates.json() == {"dates": [today, yesterday], "retention_days": 7}

        # 不传日期时默认读取最新一天。
        latest = client.get("/api/system/logs").json()
        assert latest["date"] == today
        assert latest["total"] == 3

        errors = client.get(
            "/api/system/logs", params={"date": today, "level": "ERROR"}
        ).json()
        assert errors["total"] == 1
        assert "通讯失败" in errors["lines"][0]

        keyword = client.get(
            "/api/system/logs", params={"date": today, "keyword": "slow"}
        ).json()
        assert keyword["total"] == 1

        limited = client.get(
            "/api/system/logs", params={"date": today, "limit": 1}
        ).json()
        assert limited["returned"] == 1
        assert limited["truncated"] is True
        assert "通讯失败" in limited["lines"][0]

        missing = client.get("/api/system/logs", params={"date": "2020-01-01"})
        assert missing.status_code == 404

        traversal = client.get(
            "/api/system/logs", params={"date": "../../windows/win.ini"}
        )
        assert traversal.status_code == 404

        bad_level = client.get(
            "/api/system/logs", params={"date": today, "level": "TRACE"}
        )
        assert bad_level.status_code == 400
