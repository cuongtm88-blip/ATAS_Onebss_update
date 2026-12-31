from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import tempfile
import tomllib
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from PySide6.QtCore import QProcess, QProcessEnvironment, Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from .config import load_config
from .sheets_api import spreadsheet_id


def save_sheet_settings(path: Path, previous: str, changes: dict[str, str]) -> None:
    """Update only the selected TOML keys, preserving unrelated user settings."""
    expected = tomllib.loads(previous)
    expected["google_sheet"].update(changes)
    section = re.search(
        r"(?m)^\s*\[google_sheet\][^\n]*\n(?P<body>[\s\S]*?)(?=^[ \t]*\[|\Z)",
        previous,
    )
    if section is None:
        raise ValueError("Không tìm thấy mục [google_sheet] để lưu cấu hình.")
    body = section["body"]
    for key, value in changes.items():
        encoded = json.dumps(value, ensure_ascii=False)
        pattern = rf"""(?m)^([ \t]*{re.escape(key)}[ \t]*=[ \t]*)(?:"(?:[^"\\]|\\.)*"|'[^']*')([ \t]*(?:\#[^\n]*)?)$"""
        body, count = re.subn(pattern, lambda match: match[1] + encoded + match[2], body)
        if count == 0:
            body = f"{key} = {encoded}\n" + body
    start, end = section.span("body")
    updated = previous[:start] + body + previous[end:]
    if tomllib.loads(updated) != expected:
        raise ValueError("Không thể lưu riêng các trường Google Sheets trong cấu hình hiện tại.")
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(updated)
            handle.flush()
            os.fchmod(handle.fileno(), stat.S_IMODE(path.stat().st_mode))
            if path.read_text(encoding="utf-8") != previous:
                raise ValueError("Cấu hình đã thay đổi. Hãy đóng cửa sổ này và mở lại.")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def pending_sheet_writes(database: Path) -> int:
    if not database.exists():
        return 0
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=1)) as connection:
        # Unsaved staged assignments can also represent an interrupted OneBSS write.
        return connection.execute(
            "SELECT COUNT(*) FROM assignments WHERE sheet_saved = 0"
        ).fetchone()[0]


class SheetsSettingsDialog(QDialog):
    def __init__(
        self, config_path: Path, command: Callable[[str], list[str]],
        worker_running: Callable[[], bool], parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.config_path = config_path
        self.config = load_config(config_path)
        self.previous = config_path.read_text(encoding="utf-8")
        self.command = command
        self.worker_running = worker_running
        self.job = ""
        self.cancel_reason = ""
        self.token_stage: tempfile.TemporaryDirectory | None = None
        self.setWindowTitle("Kết nối Google Sheets")
        self.setMinimumWidth(720)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setFormAlignment(Qt.AlignLeft | Qt.AlignTop)
        form.setLabelAlignment(Qt.AlignLeft)
        self.method = QComboBox()
        self.method.addItem("Google Sheets API", "api")
        self.method.addItem("Clipboard", "clipboard")
        self.method.setCurrentIndex(self.method.findData(self.config.sheet_write_method))
        form.addRow("Phương thức:", self.method)
        self.url = QLineEdit(self.config.sheet_url)
        self.url.setPlaceholderText("https://docs.google.com/spreadsheets/d/…")
        form.addRow("Đường dẫn:", self.url)
        layout.addLayout(form)

        self.oauth = QWidget()
        auth_form = QFormLayout(self.oauth)
        auth_form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        auth_form.setFormAlignment(Qt.AlignLeft | Qt.AlignTop)
        auth_form.setLabelAlignment(Qt.AlignLeft)
        auth_form.setContentsMargins(0, 0, 0, 0)
        raw = tomllib.loads(self.previous)["google_sheet"]
        self.client_file = QLineEdit(str(raw.get("oauth_client_file", "")))
        self.client_file.setReadOnly(True)
        self.client_file.setPlaceholderText("Chọn tệp Desktop OAuth để cấp quyền")
        self.choose_file = QPushButton("Chọn tệp…")
        file_row = QHBoxLayout()
        file_row.addWidget(self.client_file)
        file_row.addWidget(self.choose_file)
        auth_form.addRow("OAuth Client JSON:", file_row)
        self.auth_status = self._status_label()
        self.connection_status = self._status_label()
        auth_form.addRow("Xác thực Google:", self.auth_status)
        auth_form.addRow("Kiểm tra kết nối:", self.connection_status)
        actions = QHBoxLayout()
        self.authorize = QPushButton("Xác thực Google")
        self.check = QPushButton("Kiểm tra kết nối")
        self.cancel_job = QPushButton("Hủy thao tác")
        for button in (self.authorize, self.check, self.cancel_job):
            actions.addWidget(button)
        actions.addStretch(1)
        auth_form.addRow(actions)
        layout.addWidget(self.oauth)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Save).setText("Lưu cấu hình")
        self.buttons.button(QDialogButtonBox.Cancel).setText("Đóng")
        layout.addWidget(self.buttons)

        self.process = QProcess(self)
        self.process.finished.connect(self._finished)
        self.process.errorOccurred.connect(self._process_error)
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(lambda: self._cancel("Đã hết thời gian chờ."))
        self.method.currentIndexChanged.connect(self._update_controls)
        self.url.textChanged.connect(self._reset_connection)
        self.choose_file.clicked.connect(self._choose_client)
        self.authorize.clicked.connect(self._authorize)
        self.check.clicked.connect(self._check)
        self.cancel_job.clicked.connect(lambda: self._cancel("Đã hủy thao tác."))
        self.buttons.accepted.connect(self._save)
        self.buttons.rejected.connect(self.reject)
        self._update_auth_status()
        self._reset_connection()

    @staticmethod
    def _status_label() -> QLabel:
        label = QLabel()
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setMinimumHeight(22)
        return label

    def _has_token(self) -> bool:
        return bool(self.config.sheet_credentials_file and self.config.sheet_credentials_file.is_file())

    def _update_auth_status(self) -> None:
        self.auth_status.setText(
            "Có token lưu trên máy." if self._has_token() else "Chưa có token trên máy."
        )
        self.authorize.setText("Xác thực lại Google" if self._has_token() else "Xác thực Google")

    def _reset_connection(self) -> None:
        self.connection_status.setText("Chưa kiểm tra workbook này.")
        self._update_controls()

    def _update_controls(self, *_args) -> None:
        use_api = self.method.currentData() == "api"
        busy = bool(self.job)
        editable = not busy and not self.worker_running()
        self.oauth.setVisible(use_api)
        self.method.setEnabled(editable)
        self.url.setEnabled(editable)
        self.choose_file.setEnabled(editable)
        self.authorize.setEnabled(editable and bool(self.client_file.text()))
        self.check.setEnabled(editable and self._has_token())
        self.cancel_job.setVisible(busy)
        self.cancel_job.setEnabled(busy and not self.cancel_reason)
        self.buttons.button(QDialogButtonBox.Save).setEnabled(editable)

    def _choose_client(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Chọn OAuth Client JSON", "", "JSON (*.json)")
        if path:
            self.client_file.setText(path)
            self._update_controls()

    def _authorize(self) -> None:
        if self.job or self.worker_running() or self.method.currentData() != "api":
            return
        target = self.config.sheet_credentials_file
        client = Path(self.client_file.text())
        try:
            with client.open(encoding="utf-8") as handle:
                if not isinstance(json.load(handle).get("installed"), dict):
                    raise ValueError
        except (OSError, AttributeError, ValueError):
            self.auth_status.setText("Hãy chọn tệp OAuth Client JSON loại Desktop app hợp lệ.")
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            self.token_stage = tempfile.TemporaryDirectory(prefix=".sheets-oauth-", dir=target.parent)
        except OSError:
            self.auth_status.setText("Không tạo được tệp xác thực tại thư mục cấu hình.")
            return
        # Keep the current token until authentication finishes successfully.
        stage = Path(self.token_stage.name) / "token.json"
        self._reset_connection()
        self.auth_status.setText("Đang chờ đăng nhập và cấp quyền trong trình duyệt hệ thống…")
        self._start("sheets-authorize", [str(client), "--token-file", str(stage)], 195_000)

    def _check(self) -> None:
        if self.job or self.worker_running() or self.method.currentData() != "api" or not self._has_token():
            return
        url = self.url.text().strip()
        try:
            spreadsheet_id(url)
        except ValueError as error:
            self.connection_status.setText(str(error))
            return
        self.connection_status.setText("Đang đọc thông tin workbook…")
        self._start("sheets-check", ["--url", url], self.config.timeout_ms + 15_000)

    def _start(self, job: str, args: list[str], timeout: int) -> None:
        self.job = job
        self.cancel_reason = ""
        self._update_controls()
        env = QProcessEnvironment.systemEnvironment()
        env.remove("ATS_ONEBSS_TELEGRAM_TOKEN")
        self.process.setProcessEnvironment(env)
        program, *arguments = self.command(job)
        self.timer.start(timeout)
        self.process.start(program, arguments + args)

    def _cancel(self, reason: str) -> None:
        if self.job and not self.cancel_reason:
            self.cancel_reason = reason
            self._update_controls()
            self.process.kill()

    def _process_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.FailedToStart:
            self.cancel_reason = "Không khởi động được tiến trình Google Sheets."
            self._finished(1, QProcess.CrashExit)

    def _finished(self, code: int, exit_status: QProcess.ExitStatus) -> None:
        self.timer.stop()
        job, self.job = self.job, ""
        output = bytes(self.process.readAllStandardOutput())
        self.process.readAllStandardError()
        success = not self.cancel_reason and code == 0 and exit_status == QProcess.NormalExit
        if job == "sheets-authorize":
            if success:
                try:
                    staged = Path(self.token_stage.name) / "token.json"
                    staged.chmod(0o600)
                    os.replace(staged, self.config.sheet_credentials_file)
                except (AttributeError, OSError):
                    success = False
            if self.token_stage:
                self.token_stage.cleanup()
                self.token_stage = None
            self._update_auth_status()
            if success:
                self.auth_status.setText("Đã xác thực Google. Có token lưu trên máy.")
            else:
                reason = self.cancel_reason or "Xác thực Google thất bại. Hãy kiểm tra tệp JSON và quyền cấp trong trình duyệt."
                existing = " Token hiện có được giữ nguyên." if self._has_token() else ""
                self.auth_status.setText(reason + existing)
        elif job == "sheets-check":
            try:
                result = json.loads(output)
            except (UnicodeDecodeError, ValueError):
                result = {}
            title = result.get("title") if isinstance(result, dict) else None
            error = result.get("error") if isinstance(result, dict) else None
            if success and isinstance(title, str) and title:
                self.connection_status.setText(f"Kết nối thành công: {title}")
            else:
                self.connection_status.setText(
                    self.cancel_reason or error or "Không xác nhận được kết nối Google Sheets API."
                )
        self._update_controls()

    def _save(self) -> None:
        if self.job or self.worker_running():
            return
        method = self.method.currentData()
        url = self.url.text().strip()
        try:
            spreadsheet_id(url)
            changes = {"write_method": method, "url": url}
            if self.client_file.text() and method == "api":
                changes["oauth_client_file"] = self.client_file.text()
            if (method, url) != (self.config.sheet_write_method, self.config.sheet_url):
                try:
                    pending = pending_sheet_writes(self.config.database)
                except sqlite3.Error:
                    warning = "Không kiểm tra được hàng đợi đồng bộ. Hãy đối soát trước khi đổi kết nối."
                else:
                    warning = (
                        f"Còn {pending} dòng chờ đồng bộ hoặc chưa xác nhận. "
                        "Hãy đối soát trên workbook cũ trước khi đổi kết nối."
                    ) if pending else ""
                if warning and QMessageBox.warning(
                    self, "Đối soát phiếu trước khi đổi kết nối", warning + "\n\nVẫn lưu cấu hình mới?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                ) != QMessageBox.Yes:
                    return
            if self.worker_running():
                return
            save_sheet_settings(self.config_path, self.previous, changes)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Không lưu được cấu hình Google Sheets", str(error))
            return
        self.accept()

    def reject(self) -> None:
        if self.job:
            self._cancel("Đã hủy thao tác.")
            return
        super().reject()
