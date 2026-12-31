import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from ats_onebss.gui import ATSOneBSSWindow
from ats_onebss.ledger import Ledger


def test_dispatch_ui_tracks_persisted_and_remote_pause_without_writes(tmp_path):
    app = QApplication.instance() or QApplication([])
    ledger = Ledger(tmp_path / "north.db")
    window = SimpleNamespace(
        database_path=ledger.path,
        pause_dispatch_button=QPushButton(),
        status_label=QLabel("Đã dừng"),
        process=SimpleNamespace(state=lambda: QProcess.Running),
        process_mode="run",
        _selected_region=lambda: SimpleNamespace(name="Miền Bắc"),
        _append_log=lambda _: None,
    )
    window._refresh_dispatch_pause = lambda: ATSOneBSSWindow._refresh_dispatch_pause(window)
    window.pause_dispatch_button.clicked.connect(
        lambda: ATSOneBSSWindow._toggle_dispatch_pause(window)
    )

    for _ in range(3):
        window._refresh_dispatch_pause()
        assert not ledger.dispatch_paused()
        assert "Đang tự động" in window.status_label.text()
    assert ledger.dispatch_pause_status()[1] is None

    ledger.set_dispatch_paused(True, source="Telegram /dung")
    remote_change = ledger.dispatch_pause_status()[1]
    for state in (QProcess.NotRunning, QProcess.Running, QProcess.NotRunning, QProcess.Running):
        window.process.state = lambda: state
        window._refresh_dispatch_pause()
        assert window.pause_dispatch_button.text() == "Tiếp tục giao"
        assert ledger.dispatch_pause_status() == (True, remote_change)
    assert "Đang tạm dừng" in window.status_label.text()

    window.pause_dispatch_button.click()
    assert not ledger.dispatch_paused()
    assert "Giao diện" in ledger.dispatch_pause_status()[1]
    window.pause_dispatch_button.click()
    assert Ledger(ledger.path, initialize=False).dispatch_paused()
    assert app is QApplication.instance()


def test_tab_refresh_and_programmatic_button_changes_do_not_pause(tmp_path, monkeypatch):
    from ats_onebss import gui

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(gui, "user_data_root", lambda: tmp_path)
    monkeypatch.setattr(gui, "load_app_region_catalog", lambda _: SimpleNamespace(regions=()))
    monkeypatch.setattr(gui.ATSOneBSSWindow, "_select_initial_region", lambda _: None)
    window = ATSOneBSSWindow(tmp_path)
    try:
        window.database_path = tmp_path / "north.db"
        ledger = Ledger(window.database_path)
        window.pause_dispatch_button.setChecked(True)
        assert not ledger.dispatch_paused()
        ledger.set_dispatch_paused(True, source="Telegram /dung")
        window.skipped_timer.timeout.emit()
        assert window.pause_dispatch_button.text() == "Tiếp tục giao"
        window._refresh_skipped_csv(force=True)
        window.assigned_timer.timeout.emit()
        assert ledger.dispatch_paused()
        window.pause_dispatch_button.click()
        assert not ledger.dispatch_paused()
    finally:
        window.close()
    assert app is QApplication.instance()
