import asyncio
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import tomllib
from unittest.mock import AsyncMock, patch

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from ats_onebss.config import load_config
from ats_onebss.ledger import Ledger
from ats_onebss.sheets_api import SheetsApi, SheetsApiError
from ats_onebss.sheets_settings_ui import SheetsSettingsDialog, pending_sheet_writes

URL = "https://docs.google.com/spreadsheets/d/fixture/edit"


@pytest.fixture(scope="module")
def app():
    # Other GUI tests in this repo do not start a Qt event loop.
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


@pytest.fixture
def fixture(tmp_path, app):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""
[onebss]
url = "https://example.invalid"
[rules]
file = "rules.xlsx"
[google_sheet]
# preserve comment
url = "{URL}" # workbook
sheet_name = "Tháng 12/2026"

[runtime]
database = "ledger.db"
""")
    active = [False]
    script = tmp_path / "worker.py"
    script.write_text("""
import json, pathlib, sys, time
mode, job = sys.argv[1:3]
if mode == "wait":
    time.sleep(60)
elif job == "sheets-check":
    if mode == "revoked":
        print(json.dumps({"error": "Không xác thực được Google Sheets API."}))
        sys.exit(1)
    print(json.dumps({"title": "Workbook thử nghiệm"}))
elif mode == "ok":
    pathlib.Path(sys.argv[-1]).write_text("fake-new-token")
else:
    sys.exit(1)
""")
    def dialog(mode="ok"):
        return SheetsSettingsDialog(cfg, lambda job: [sys.executable, str(script), mode, job], lambda: active[0])
    return cfg, dialog, active


def wait_for_job(dialog):
    for _ in range(200):
        if not dialog.job:
            return
        QTest.qWait(20)
    pytest.fail("Worker did not finish")


def choose_client(dialog, tmp_path, monkeypatch):
    client = tmp_path / "client.json"
    client.write_text(json.dumps({"installed": {"client_id": "fake"}}))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(client), ""))
    dialog.choose_file.click()
    assert dialog.client_file.text() == str(client)


def test_connection_method_and_url_are_saved_without_migrating_other_fields(fixture):
    cfg, make_dialog, _ = fixture
    original = tomllib.loads(cfg.read_text())
    dialog = make_dialog()
    assert dialog.method.currentData() == "clipboard" and dialog.oauth.isHidden()
    dialog.method.setCurrentIndex(dialog.method.findData("api"))
    assert not dialog.oauth.isHidden()
    dialog.url.setText(URL.replace("fixture", "changed"))
    dialog._save()
    assert dialog.result() == QDialog.Accepted
    config = load_config(cfg)
    assert config.sheet_write_method == "api" and "/changed/" in config.sheet_url
    assert config.sheet_credentials_file == cfg.parent/"google-sheets-token.json"
    expected = original
    expected["google_sheet"].update(url=config.sheet_url, write_method="api")
    assert tomllib.loads(cfg.read_text()) == expected
    assert "# preserve comment" in cfg.read_text() and "# workbook" in cfg.read_text()
    reloaded = make_dialog()
    assert reloaded.method.currentData() == "api"
    reloaded.method.setCurrentIndex(reloaded.method.findData("clipboard"))
    assert reloaded.oauth.isHidden()
    reloaded._save()
    assert load_config(cfg).sheet_write_method == "clipboard"


@pytest.mark.parametrize(("mode","expected"), [
    ("ok", "Đã xác thực Google"), ("fail", "thất bại"),
    ("wait", "Đã hủy"), ("timeout", "hết thời gian"),
])
def test_oauth_worker_keeps_old_token_on_failure_or_cancel(fixture, monkeypatch, mode, expected):
    cfg, make_dialog, _ = fixture
    token = cfg.parent/"google-sheets-token.json"
    token.write_text("fake-old-token")
    dialog = make_dialog("wait" if mode == "timeout" else mode)
    dialog.method.setCurrentIndex(dialog.method.findData("api"))
    choose_client(dialog, cfg.parent, monkeypatch)
    dialog.authorize.click()
    assert dialog.job and not dialog.url.isEnabled()
    if mode == "wait":
        dialog.cancel_job.click()
    elif mode == "timeout":
        dialog.timer.start(20)
    wait_for_job(dialog)
    assert expected in dialog.auth_status.text()
    assert token.read_text() == ("fake-new-token" if mode == "ok" else "fake-old-token")
    if mode == "ok":
        assert stat.S_IMODE(token.stat().st_mode) == 0o600
    assert not list(cfg.parent.glob(".sheets-oauth-*"))


@pytest.mark.parametrize(("mode","expected"), [
    ("ok", "Kết nối thành công: Workbook thử nghiệm"), ("revoked", "Không xác thực được"),
])
def test_connection_status_with_existing_token(fixture, mode, expected):
    cfg, make_dialog, _ = fixture
    (cfg.parent/"google-sheets-token.json").write_text("fake")
    original = cfg.read_bytes()
    dialog = make_dialog(mode)
    dialog.method.setCurrentIndex(dialog.method.findData("api"))
    assert "Có token" in dialog.auth_status.text()
    assert "Chưa kiểm tra" in dialog.connection_status.text()
    dialog.check.click()
    wait_for_job(dialog)
    assert expected in dialog.connection_status.text()
    assert cfg.read_bytes() == original
    dialog.url.setText(URL.replace("fixture","other"))
    assert "Chưa kiểm tra" in dialog.connection_status.text()


def test_running_worker_and_pending_sheet_rows_guard_save(fixture, monkeypatch):
    cfg, make_dialog, active = fixture
    original = cfg.read_bytes()
    active[0] = True
    dialog = make_dialog()
    assert not dialog.method.isEnabled() and not dialog.url.isEnabled()
    dialog.url.setText(URL.replace("fixture","other"))
    dialog._save()
    assert cfg.read_bytes() == original
    active[0] = False
    db = Ledger(cfg.parent/"ledger.db")
    with db.connect() as conn:
        conn.execute("""INSERT INTO assignments
            (ticket_key,transaction_id,subscriber_id,service,assignee,points,rule_row,created_at,onebss_saved)
            VALUES ('a','a','b','Fiber','Giả','1',1,'now',1)""")
    assert pending_sheet_writes(db.path) == 1
    with patch.object(QMessageBox,"warning",return_value=QMessageBox.No) as warning:
        dialog._save()
    assert "Còn 1 dòng" in warning.call_args.args[2]
    assert cfg.read_bytes() == original


@pytest.mark.parametrize("returned", ["fixture", "different"])
def test_metadata_check_only_performs_get_and_validates_id(tmp_path, returned):
    api = SheetsApi(URL, tmp_path/"token.json", 3000)
    api._request = AsyncMock(return_value={"spreadsheetId": returned, "properties":{"title":"Fixture"}})
    if returned == "fixture":
        assert asyncio.run(api.workbook_title()) == "Fixture"
    else:
        with pytest.raises(SheetsApiError, match="workbook đích"):
            asyncio.run(api.workbook_title())
    api._request.assert_awaited_once_with("GET", "", params={"fields":"spreadsheetId,properties(title)"})
