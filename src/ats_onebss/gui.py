from __future__ import annotations

import codecs
import csv
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sqlite3
import sys
import threading
import time
import tomllib
import unicodedata
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QObject,
    QDate,
    QItemSelectionModel,
    QProcess,
    QProcessEnvironment,
    Qt,
    QTimer,
    QUrl,
    QLockFile,
    Signal,
)
from PySide6.QtGui import (
    QCloseEvent,
    QDesktopServices,
    QFont,
    QIcon,
    QPixmap,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHeaderView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QSpinBox,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .attendance_ui import AttendanceCalendarDialog
from .config import load_config
from .credentials import (
    CredentialStoreError,
    load_credentials,
    load_ingest_api_token,
    save_credentials,
    save_ingest_api_token,
)
from .ledger import Ledger
from .sheets_settings_ui import SheetsSettingsDialog
from .regions import Region, RegionCatalog, RegionError, load_regions
from .rules import load_project_rules, load_rules
from .telegram import (
    TELEGRAM_CHAT_ID_ENV,
    TELEGRAM_REGION_ENV,
    TELEGRAM_TOKEN_ENV,
    TelegramError,
    load_bot_token,
    save_bot_token,
    send_message,
)
from .updater import (
    UpdateError,
    UpdateRelease,
    detect_install_target,
    download_asset,
    latest_update,
    launch_installer,
    stage_update,
)
from .ingest import INGEST_API_TOKEN_ENV


APP_NAME = "ATS OneBSS"
MONTHLY_TARGET_RATIOS_ENV = "ATS_ONEBSS_MONTHLY_MEMBER_TARGET_RATIOS"
RESOURCE_FILES = (
    "regions.toml",
    "config.toml",
    "project_rules.toml",
    "Giao phiếu.xlsx",
    "attendance_calendar.json",
)
PACKAGED_RESOURCE_ALIASES = {
    # Keep non-ASCII workbook names out of the signed macOS bundle. macOS
    # normalizes those names while extracting ZIPs, which invalidates the
    # ad-hoc resource seal. The runtime copy keeps the existing public name.
    "Giao phiếu.xlsx": "assignment_rules.xlsx",
}
PREVIOUS_BUNDLED_RULES_SHA256 = {
    # Workbook bundled by 0.9.75, used to safely migrate default installs.
    "35758b27561e4d8617dbabfc4f6eb11c43c0029a8f95d2e5d1875d7dfa415f46",
    # Workbook bundled by 0.9.86 under the legacy demo2 filename.
    "ad727fefa63633abd6ea6833aa55451b3733b4010ec2ecbf5eedee50d125e4ae",
}


def resource_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return Path(__file__).resolve().parents[2]


def user_data_root() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "ATS-OneBSS"
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        return base / "ATS-OneBSS"
    return Path.home() / ".config" / "ATS-OneBSS"


def remote_supervisor_processes(region_key: str) -> list[dict[str, str]]:
    """Return ATS OneBSS Telegram listeners for a region, without matching this UI."""
    if sys.platform != "darwin":
        return []
    result = subprocess.run(
        ["/bin/ps", "-axo", "pid=,command="],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    processes: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(maxsplit=1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid, command = parts
        try:
            argv = shlex.split(command)
        except ValueError:
            continue
        if "--supervisor" not in argv:
            continue
        index = argv.index("--supervisor")
        if index + 1 >= len(argv) or argv[index + 1] != region_key:
            continue
        executable = Path(argv[0]).name
        frozen_listener = executable.startswith("ATS-OneBSS-")
        source_listener = (
            "-m" in argv
            and "ats_onebss.gui_main" in argv
            and Path(argv[0]).name.startswith(("python", "uv"))
        )
        if not (frozen_listener or source_listener):
            continue
        version_match = re.search(r"ATS-OneBSS-(\d+\.\d+\.\d+)", executable)
        version = version_match.group(1) if version_match else "mã nguồn"
        started = subprocess.run(
            ["/bin/ps", "-p", pid, "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        ).stdout.strip()
        processes.append({"pid": pid, "version": version, "started": started})
    return processes


def sync_missing_project_rules(runtime_path: Path, packaged_path: Path) -> Path | None:
    """Merge new North rules and explicitly versioned route updates."""
    runtime_path = Path(runtime_path)
    packaged_path = Path(packaged_path)
    if (
        not runtime_path.is_file()
        or not packaged_path.is_file()
        or runtime_path.resolve() == packaged_path.resolve()
    ):
        return None
    runtime_text = runtime_path.read_text(encoding="utf-8-sig")
    packaged_text = packaged_path.read_text(encoding="utf-8-sig")
    try:
        runtime_data = tomllib.loads(runtime_text)
        packaged_data = tomllib.loads(packaged_text)
    except tomllib.TOMLDecodeError:
        return None
    def rule_name_key(value: object) -> str:
        return unicodedata.normalize("NFC", str(value or "")).strip().casefold()

    def split_blocks(value: str) -> tuple[str, list[str]]:
        markers = list(re.finditer(r"(?m)^\[\[projects\]\]\s*$", value))
        return value[:markers[0].start()] if markers else value, [
            value[match.start():markers[index + 1].start() if index + 1 < len(markers) else len(value)]
            for index, match in enumerate(markers)
        ]

    runtime_prefix, runtime_blocks = split_blocks(runtime_text)
    _packaged_prefix, packaged_blocks = split_blocks(packaged_text)
    if len(runtime_blocks) != len(runtime_data.get("projects", [])) or len(packaged_blocks) != len(packaged_data.get("projects", [])):
        return None
    existing_names = {
        rule_name_key(item.get("name", ""))
        for item in runtime_data.get("projects", []) if item.get("name")
    }

    def first_contains(item: dict) -> str:
        value = item.get("contains", "")
        return rule_name_key(value[0] if isinstance(value, list) and value else value)

    packaged_items = packaged_data.get("projects", [])
    additions: list[str] = []
    for item, block in zip(packaged_items, packaged_blocks, strict=True):
        name = rule_name_key(item.get("name", ""))
        # BTC has two independently routed aliases with the same display name.
        exists = (
            any(rule_name_key(old.get("name")) == name and
                first_contains(old) == first_contains(item)
                for old in runtime_data.get("projects", []))
            if name == rule_name_key("Dự án BTC") else name in existing_names
        )
        if name and not exists:
            additions.append(block.strip())

    changed = False
    for index, item in enumerate(runtime_data.get("projects", [])):
        name = rule_name_key(item.get("name", ""))
        packaged = next((candidate for candidate in packaged_items
            if rule_name_key(candidate.get("name", "")) == name
            and first_contains(candidate) == first_contains(item)), None)
        if packaged is None:
            continue
        revision = packaged.get("routes_revision")
        if (
            name == rule_name_key("Dự án TPB_FTI")
            and isinstance(revision, int)
            and revision > item.get("routes_revision", 0)
        ):
            runtime_blocks[index] = packaged_blocks[packaged_items.index(packaged)]
            changed = True
            continue
        block = runtime_blocks[index]
        groups = packaged.get("required_service_groups", [])
        if groups and not item.get("required_service_groups") and not item.get("service_groups"):
            line = "required_service_groups = " + json.dumps(groups, ensure_ascii=False) + "\n"
            block, count = re.subn(r"(?m)^(priority\s*=\s*\d+\s*\n)",
                lambda match: match.group(1) + line, block, count=1)
            changed |= bool(count)
        old_aliases = item.get("contains", "")
        new_aliases = packaged.get("contains", "")
        if isinstance(old_aliases, list) and isinstance(new_aliases, list):
            missing = [value for value in new_aliases if rule_name_key(value) not in
                {rule_name_key(old) for old in old_aliases}]
            if missing:
                merged = old_aliases + missing
                replacement = "contains = [\n" + "".join(
                    "  " + json.dumps(value, ensure_ascii=False) + ",\n"
                    for value in merged) + "]"
                block, count = re.subn(r"contains\s*=\s*\[[^]]*\]", replacement,
                    block, count=1, flags=re.S)
                changed |= bool(count)
        runtime_blocks[index] = block
    # A malformed/partial packaged file should not silently erase custom data.
    if len(runtime_data.get("projects", [])) and not packaged_blocks:
        return None
    if not additions and not changed:
        return None

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = runtime_path.with_name(f"{runtime_path.name}.backup-{stamp}")
    suffix = 1
    while backup.exists():
        backup = runtime_path.with_name(f"{runtime_path.name}.backup-{stamp}-{suffix}")
        suffix += 1
    staging = runtime_path.with_name(f".{runtime_path.name}.syncing")
    shutil.copy2(runtime_path, backup)
    try:
        updated = runtime_prefix + "".join(runtime_blocks)
        if additions:
            updated = updated.rstrip() + "\n\n" + "\n\n".join(additions) + "\n"
        # Validate the merged TOML before atomically replacing the runtime copy.
        tomllib.loads(updated)
        staging.write_text(updated, encoding="utf-8")
        staging.replace(runtime_path)
    finally:
        if staging.exists():
            staging.unlink()
    return backup


def editable_rules_file() -> Path | None:
    """Return a newer Excel rule file kept beside a development .app bundle."""
    if not getattr(sys, "frozen", False):
        return None
    executable = Path(sys.executable).resolve()
    app_bundle = next((parent for parent in executable.parents if parent.suffix == ".app"), None)
    if app_bundle is None:
        return None
    candidate = app_bundle.parent.parent / "Giao phiếu.xlsx"
    return candidate if candidate.is_file() else None


def prepare_runtime_root() -> Path:
    source = resource_root()
    if not getattr(sys, "frozen", False):
        return source

    target = user_data_root()
    target.mkdir(parents=True, exist_ok=True)
    runtime_rules = target / "Giao phiếu.xlsx"
    bundled_rules_marker = target / ".bundled_rules_sha256"
    for relative in RESOURCE_FILES:
        source_file = source / relative
        if not source_file.exists():
            wanted_name = unicodedata.normalize("NFC", source_file.name)
            try:
                source_file = next(
                    item for item in source_file.parent.iterdir()
                    if unicodedata.normalize("NFC", item.name) == wanted_name
                )
            except (FileNotFoundError, StopIteration):
                alias = PACKAGED_RESOURCE_ALIASES.get(relative)
                if alias:
                    source_file = source / alias
        target_file = target / relative
        should_copy = source_file.exists() and not target_file.exists()
        if source_file.exists() and target_file.exists() and relative == runtime_rules.name:
            source_hash = hashlib.sha256(source_file.read_bytes()).hexdigest()
            runtime_hash = hashlib.sha256(target_file.read_bytes()).hexdigest()
            try:
                managed_hash = bundled_rules_marker.read_text(encoding="ascii").strip()
            except OSError:
                managed_hash = ""
            if not managed_hash and runtime_hash in PREVIOUS_BUNDLED_RULES_SHA256:
                managed_hash = runtime_hash
            if managed_hash and runtime_hash == managed_hash and runtime_hash != source_hash:
                should_copy = True
            elif managed_hash and runtime_hash != managed_hash:
                bundled_rules_marker.unlink(missing_ok=True)
        if should_copy:
            target_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_file, target_file)
            if relative == runtime_rules.name:
                bundled_rules_marker.write_text(
                    hashlib.sha256(source_file.read_bytes()).hexdigest(),
                    encoding="ascii",
                )
    # Older releases configured the legacy demo2 filename. Preserve that
    # workbook as user data, but migrate the active config to the canonical
    # filename so future packages never recreate demo2.
    legacy_rules = target / "Giao phiếu_demo2.xlsx"
    config_path = target / "config.toml"
    if config_path.is_file():
        config_text = config_path.read_text(encoding="utf-8-sig")
        if 'file = "Giao phiếu_demo2.xlsx"' in config_text:
            if not runtime_rules.is_file() and legacy_rules.is_file():
                shutil.copy2(legacy_rules, runtime_rules)
            if runtime_rules.is_file():
                config_path.write_text(
                    config_text.replace(
                        'file = "Giao phiếu_demo2.xlsx"',
                        'file = "Giao phiếu.xlsx"',
                        1,
                    ),
                    encoding="utf-8",
                )
    sync_missing_project_rules(
        target / "project_rules.toml", source / "project_rules.toml"
    )
    # In the development layout the editable file is next to ``dist`` while
    # the running app reads its private Application Support copy.  Refresh
    # only when that editable source is newer, so a manual runtime adjustment
    # is never overwritten by an older bundled default.
    editable_rules = editable_rules_file()
    if editable_rules and (
        not runtime_rules.exists()
        or editable_rules.stat().st_mtime_ns > runtime_rules.stat().st_mtime_ns
    ):
        shutil.copy2(editable_rules, runtime_rules)
        bundled_rules_marker.unlink(missing_ok=True)
    return target


def load_app_region_catalog(
    runtime_catalog_path: str | Path,
    packaged_catalog_path: str | Path | None = None,
) -> RegionCatalog:
    """Keep user region settings while filling newer bundled updater feeds."""
    catalog = load_regions(runtime_catalog_path)
    defaults_path = Path(packaged_catalog_path or resource_root() / "regions.toml")
    if not defaults_path.is_file():
        return catalog
    defaults = load_regions(defaults_path)
    default_regions = {region.key: region for region in defaults.regions}
    regions = []
    for region in catalog.regions:
        packaged = default_regions.get(region.key)
        if packaged is None:
            continue
        updates = {
            "update_repository": region.update_repository
            or packaged.update_repository,
        }
        # A newly enabled region in an app update should become available to
        # existing installs whose runtime catalog still has the old placeholder.
        if packaged.enabled and not region.enabled:
            try:
                relative_config = packaged.config_path.relative_to(defaults.root)
                runtime_config = catalog.root / relative_config
            except ValueError:
                runtime_config = region.config_path
            if runtime_config.is_file():
                updates.update(
                    enabled=True,
                    config_path=runtime_config,
                    description=packaged.description or region.description,
                )
        regions.append(replace(region, **updates))
    default_region = (
        catalog.default_region
        if any(region.key == catalog.default_region for region in regions)
        else defaults.default_region
    )
    return RegionCatalog(catalog.root, default_region, tuple(regions))


def install_rules_file(source: str | Path, target: str | Path) -> Path | None:
    """Validate and atomically replace the active Excel rule file.

    The worker is stopped by the UI before this function is available, so the
    next run sees either the complete previous workbook or the complete new
    workbook.  A timestamped backup keeps the prior active rules recoverable.
    """
    source_path = Path(source).expanduser().resolve()
    target_path = Path(target).expanduser().resolve()
    if source_path.suffix.casefold() != ".xlsx":
        raise ValueError("Chỉ hỗ trợ file Excel có đuôi .xlsx.")
    if not source_path.is_file():
        raise ValueError(f"Không tìm thấy file Giao phiếu: {source_path}")

    rules = load_rules(source_path)
    if not rules:
        raise ValueError("File Giao phiếu không có quy tắc dịch vụ nào.")
    if source_path == target_path:
        raise ValueError(
            "Bạn đang chọn chính file quy tắc đang chạy. "
            "Hãy chọn bản Excel đã chỉnh sửa ở vị trí khác để nhập."
        )

    target_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = target_path.with_name(
        f".{target_path.stem}.importing{target_path.suffix}"
    )
    try:
        shutil.copy2(source_path, staging_path)
        # Validate the copied bytes too, before the active file is replaced.
        if not load_rules(staging_path):
            raise ValueError("File Giao phiếu không có quy tắc dịch vụ nào.")
        backup_path = None
        if target_path.exists():
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_path = target_path.with_name(
                f"{target_path.name}.backup-{stamp}"
            )
            shutil.copy2(target_path, backup_path)
        staging_path.replace(target_path)
        return backup_path
    finally:
        if staging_path.exists():
            staging_path.unlink()


def worker_command(
    config_path: Path,
    command: str,
    excluded: tuple[str, ...],
    poll_interval_minutes: int | None = None,
    allow_outside_working_hours: bool = False,
) -> list[str]:
    if getattr(sys, "frozen", False):
        result = [sys.executable, "--worker"]
    else:
        result = [sys.executable, "-m", "ats_onebss.gui_main", "--worker"]
    result.extend(["--config", str(config_path)])
    if poll_interval_minutes is not None:
        result.extend(["--poll-interval-minutes", str(poll_interval_minutes)])
    if allow_outside_working_hours:
        result.append("--allow-outside-working-hours")
    result.append(command)
    if command in {"run", "watch", "once", "sync", "calendar-sync"}:
        result.append("--yes")
    if command in {"plan", "run", "watch", "once"}:
        for name in excluded:
            result.extend(["--exclude", name])
    return result


def region_member_names(region: Region) -> tuple[str, ...]:
    if not region.enabled:
        return ()
    config = load_config(region.config_path)
    rules = load_rules(config.rules_file)
    result: list[str] = []
    seen: set[str] = set()

    def add(name: str | None) -> None:
        if not name:
            return
        cleaned = name.strip()
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)

    for rule in rules:
        for member in rule.members:
            add(member.name)
    for project in load_project_rules(config.project_rules_file):
        add(project.fixed_assignee)
        for name in project.fixed_assignees:
            add(name)
        for route in project.routes:
            for name in route.candidate_assignees:
                add(name)
    return tuple(result)


def read_skipped_csv(path: Path) -> tuple[list[str], list[list[str]]]:
    """Read skipped rows as text, preserving IDs and Vietnamese characters."""
    if not path.is_file():
        return [], []
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        rows = list(reader)
    if not rows:
        return [], []
    width = len(rows[0])
    return rows[0], [row + [""] * (width - len(row)) for row in rows[1:]]


class TelegramSignals(QObject):
    completed = Signal(bool, str)


class UpdateSignals(QObject):
    checked = Signal(object, str)
    staged = Signal(object, str)


class Card(QFrame):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("card")


class MonthlyTargetRatiosDialog(QDialog):
    """Edit relative load targets for one calendar month."""

    def __init__(
        self,
        members: tuple[str, ...],
        defaults: dict[str, str],
        saved: dict[str, dict[str, str]],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Hệ số tải mục tiêu theo tháng")
        self.resize(520, 620)
        self.members = members
        self.defaults = defaults
        self.saved = saved
        self._editors: list[QDoubleSpinBox] = []

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Hệ số này là mức tải mục tiêu tương đối của từng nhân sự, "
            "không phải phần trăm. Ví dụ 1,20 nghĩa là mục tiêu cao hơn "
            "mức chuẩn; 0,80 nghĩa là thấp hơn. Không cần cộng các hệ số "
            "thành 100%. Giá trị chỉ áp dụng cho tháng đang chọn."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        period = QHBoxLayout()
        period.addWidget(QLabel("Tháng:"))
        self.month_combo = QComboBox()
        for month in range(1, 13):
            self.month_combo.addItem(f"{month:02d}", month)
        self.month_combo.setCurrentIndex(datetime.now().month - 1)
        period.addWidget(self.month_combo)
        period.addWidget(QLabel("Năm:"))
        self.year_spin = QSpinBox()
        self.year_spin.setRange(2020, 2100)
        self.year_spin.setValue(datetime.now().year)
        period.addWidget(self.year_spin)
        period.addStretch(1)
        layout.addLayout(period)

        self.table = QTableWidget(len(members), 2)
        self.table.setHorizontalHeaderLabels(["Nhân sự", "Hệ số mục tiêu"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        for row, name in enumerate(members):
            self.table.setItem(row, 0, QTableWidgetItem(name))
            editor = QDoubleSpinBox()
            editor.setRange(0.01, 10.0)
            editor.setDecimals(2)
            editor.setSingleStep(0.05)
            editor.setValue(float(defaults.get(name, "1.00")))
            editor.setToolTip("Hệ số > 1 tăng mục tiêu tương đối; < 1 giảm mục tiêu.")
            self.table.setCellWidget(row, 1, editor)
            self._editors.append(editor)
        layout.addWidget(self.table, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Cancel
        )
        self.reset_button = buttons.addButton(
            "Dùng hệ số mặc định", QDialogButtonBox.ResetRole
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.reset_button.clicked.connect(self._reset_defaults)
        layout.addWidget(buttons)
        self.month_combo.currentIndexChanged.connect(self._load_month)
        self.year_spin.valueChanged.connect(self._load_month)
        self._load_month()

    def _month_key(self) -> str:
        return f"{self.year_spin.value():04d}-{int(self.month_combo.currentData()):02d}"

    def _load_month(self, *_args) -> None:
        values = self.saved.get(self._month_key(), {})
        for name, editor in zip(self.members, self._editors):
            try:
                editor.setValue(float(values.get(name, self.defaults.get(name, "1.00"))))
            except (TypeError, ValueError):
                editor.setValue(1.0)

    def _reset_defaults(self) -> None:
        for name, editor in zip(self.members, self._editors):
            try:
                editor.setValue(float(self.defaults.get(name, "1.00")))
            except (TypeError, ValueError):
                editor.setValue(1.0)

    def values(self) -> dict[str, str]:
        return {name: f"{editor.value():.2f}" for name, editor in zip(self.members, self._editors)}

    def month_key(self) -> str:
        return self._month_key()


class ATSOneBSSWindow(QMainWindow):
    def __init__(self, runtime_root: Path):
        super().__init__()
        self.runtime_root = runtime_root
        self.catalog_path = runtime_root / "regions.toml"
        self.catalog: RegionCatalog = load_app_region_catalog(self.catalog_path)
        self.region_by_index: list[Region] = []
        self.member_names: tuple[str, ...] = ()
        self.default_member_target_ratios: dict[str, str] = {}
        self.process = QProcess(self)
        self._sheets_dialog_open = False
        self.process_mode = ""
        self._login_ready_to_auto_start = False
        self._output_decoder = codecs.getincrementaldecoder("utf-8")(
            errors="replace"
        )
        self._session_output_buffer = ""
        self._session_expiry_epoch = None
        self._session_expiry_unknown = False
        self._session_expired = False
        self.caffeinate_process: subprocess.Popen[bytes] | None = None
        self.settings_path = user_data_root() / "gui-settings.json"
        self.settings = self._load_settings()
        self.log_path = user_data_root() / "logs" / "ats-onebss.log"
        self.skipped_csv_path: Path | None = None
        self.skipped_csv_stamp: tuple[int, int] | None = None
        self.database_path: Path | None = None
        self.attendance_calendar_path: Path | None = None
        self.telegram_signals = TelegramSignals(self)
        self.update_signals = UpdateSignals(self)
        self._update_busy = False
        self._remote_update_request_id: str | None = None
        self.closing_after_stop = False
        self.worker_state_path: Path | None = None

        self.setWindowTitle(f"{APP_NAME} {__version__}")
        logo_path = resource_root() / "assets" / "vinaphone-logo.png"
        if logo_path.exists():
            self.setWindowIcon(QIcon(str(logo_path)))
        self.resize(1100, 740)
        self.setMinimumSize(900, 620)
        self._apply_styles()
        self._build_ui()
        self._connect_process()
        self.telegram_signals.completed.connect(self._telegram_test_completed)
        self.update_signals.checked.connect(self._version_check_completed)
        self.update_signals.staged.connect(self._update_download_completed)
        self.skipped_timer = QTimer(self)
        self.skipped_timer.setInterval(2000)
        self.skipped_timer.timeout.connect(self._refresh_dispatch_pause)
        self.skipped_timer.timeout.connect(self._refresh_skipped_csv)
        self.skipped_timer.start()
        self.assigned_timer = QTimer(self)
        self.assigned_timer.setInterval(5000)
        self.assigned_timer.timeout.connect(self._refresh_assigned)
        self.assigned_timer.start()
        self.session_timer = QTimer(self)
        self.session_timer.setInterval(1000)
        self.session_timer.timeout.connect(self._update_session_countdown)
        self.session_timer.start()
        self.remote_resume_timer = QTimer(self)
        self.remote_resume_timer.setInterval(1500)
        self.remote_resume_timer.timeout.connect(self._check_remote_resume_request)
        self.remote_resume_timer.start()
        self._select_initial_region()

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow { background: #f2f5f8; }
            QLabel#title { color: #12395b; font-size: 25px; font-weight: 700; }
            QLabel#subtitle { color: #607080; font-size: 13px; }
            QLabel#status { color: #1261a0; font-size: 14px; font-weight: 700; }
            QFrame#card {
                background: white;
                border: 1px solid #d9e2ea;
                border-radius: 10px;
            }
            QPushButton {
                min-height: 32px;
                padding: 2px 13px;
                border-radius: 6px;
            }
            QPushButton#primary {
                color: white;
                background: #0866c6;
                font-weight: 700;
            }
            QPushButton#primary:disabled { background: #9ab7d3; }
            QPlainTextEdit, QListWidget, QTableWidget, QLineEdit {
                background: #f8fafc;
                border: 1px solid #dbe3ea;
                border-radius: 6px;
            }
            QTabWidget::pane {
                border: 1px solid #dbe3ea;
                border-radius: 6px;
                background: white;
            }
            QTabBar::tab {
                min-height: 28px;
                padding: 3px 13px;
            }
            QComboBox { min-height: 30px; padding-left: 8px; }
            """
        )

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        page = QVBoxLayout(central)
        page.setContentsMargins(24, 20, 24, 20)
        page.setSpacing(14)

        header = QHBoxLayout()
        logo = QLabel()
        logo_path = resource_root() / "assets" / "vinaphone-logo.png"
        if logo_path.exists():
            logo_pixmap = QPixmap(str(logo_path))
            logo.setPixmap(
                logo_pixmap.scaled(
                    225, 55, Qt.KeepAspectRatio, Qt.SmoothTransformation
                )
            )
            logo.setAccessibleName("VinaPhone")
            header.addWidget(logo)
        title = QLabel("ATS OneBSS")
        title.setObjectName("title")
        header.addWidget(title, 0, Qt.AlignVCenter)
        header.addStretch(1)
        version = QLabel(f"Phiên bản {__version__}")
        version.setObjectName("subtitle")
        header.addWidget(version, 0, Qt.AlignBottom)
        page.addLayout(header)
        subtitle = QLabel(
            "Tự động giao phiếu theo quy tắc và cân bằng điểm riêng cho từng miền"
        )
        subtitle.setObjectName("subtitle")
        page.addWidget(subtitle)

        control_card = Card()
        control_layout = QVBoxLayout(control_card)
        control_layout.setContentsMargins(16, 14, 16, 14)
        control_layout.setSpacing(11)

        region_row = QHBoxLayout()
        region_row.addWidget(QLabel("Miền hoạt động:"))
        self.region_combo = QComboBox()
        self.region_combo.setMinimumWidth(270)
        for region in self.catalog.regions:
            suffix = "" if region.enabled else " — chưa cấu hình"
            self.region_combo.addItem(f"{region.name}{suffix}")
            self.region_by_index.append(region)
        region_row.addWidget(self.region_combo)
        region_row.addSpacing(14)
        region_row.addWidget(QLabel("Chu kỳ:"))
        self.cycle_minutes = QSpinBox()
        self.cycle_minutes.setRange(1, 1440)
        self.cycle_minutes.setSuffix(" phút")
        self.cycle_minutes.setValue(15)
        self.cycle_minutes.setToolTip(
            "Khoảng thời gian chờ giữa hai chu kỳ tự động."
        )
        region_row.addWidget(self.cycle_minutes)
        self.update_rules_button = QPushButton("Cập nhật Giao phiếu")
        self.update_rules_button.setToolTip(
            "Chọn file Giao phiếu mới cho miền đang hoạt động. "
            "File sẽ được kiểm tra trước khi thay thế."
        )
        region_row.addWidget(self.update_rules_button)
        self.update_version_button = QPushButton("Kiểm tra phiên bản")
        self.update_version_button.setToolTip(
            "Kiểm tra GitHub Release của miền đang chọn và cài bản mới nếu có."
        )
        region_row.addWidget(self.update_version_button)
        region_row.addStretch(1)
        self.status_label = QLabel("Đã dừng")
        self.status_label.setObjectName("status")
        region_row.addWidget(self.status_label)
        control_layout.addLayout(region_row)

        self.region_description = QLabel()
        self.region_description.setObjectName("subtitle")
        description_row = QHBoxLayout()
        description_row.addWidget(self.region_description, 1)
        self.sheets_settings_button = QPushButton("Kết nối Google Sheets")
        self.sheets_settings_button.clicked.connect(self._edit_sheets_settings)
        description_row.addWidget(self.sheets_settings_button)
        self.session_countdown_label = QLabel("Phiên OneBSS: chưa xác định")
        self.session_countdown_label.setObjectName("subtitle")
        self.session_countdown_label.setMinimumWidth(230)
        self.session_countdown_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        description_row.addWidget(self.session_countdown_label)
        control_layout.addLayout(description_row)

        buttons = QHBoxLayout()
        self.login_button = QPushButton("Đăng nhập")
        self.finish_login_button = QPushButton("Hoàn tất đăng nhập")
        self.plan_button = QPushButton("Chạy thử")
        self.start_button = QPushButton("Bắt đầu tự động")
        self.start_button.setObjectName("primary")
        self.stop_button = QPushButton("Dừng")
        buttons.addWidget(self.login_button)
        buttons.addWidget(self.finish_login_button)
        buttons.addWidget(self.plan_button)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        buttons.addStretch(1)
        self.keep_awake = QCheckBox("Giữ máy không Sleep khi đang chạy")
        self.keep_awake.setChecked(True)
        buttons.addWidget(self.keep_awake)
        self.allow_outside_working_hours = QCheckBox("Giao phiếu ngoài giờ")
        self.allow_outside_working_hours.setToolTip(
            "Khi bật, app vẫn giao ngoài khung 08:00–12:00, 13:00–17:00, "
            "cuối tuần và ngày nghỉ theo lịch. Lịch nghỉ nhân sự vẫn được áp dụng."
        )
        buttons.addWidget(self.allow_outside_working_hours)
        control_layout.addLayout(buttons)
        page.addWidget(control_card)

        splitter = QSplitter(Qt.Horizontal)
        staff_card = Card()
        staff_layout = QVBoxLayout(staff_card)
        staff_layout.setContentsMargins(14, 13, 14, 14)
        staff_title = QLabel("Nhân sự tạm nghỉ")
        staff_title.setStyleSheet("font-weight: 700; font-size: 14px;")
        staff_layout.addWidget(staff_title)
        staff_help = QLabel(
            "Chọn nhân sự không nhận phiếu, kể cả phiếu dự án. "
            "Danh sách được lưu riêng theo miền."
        )
        staff_help.setWordWrap(True)
        staff_help.setObjectName("subtitle")
        staff_layout.addWidget(staff_help)
        self.member_list = QListWidget()
        self.member_list.setSelectionMode(QListWidget.MultiSelection)
        staff_layout.addWidget(self.member_list, 1)
        self.attendance_calendar_button = QPushButton("Lịch nghỉ & ngày làm việc")
        self.attendance_calendar_button.clicked.connect(self._edit_attendance_calendar)
        staff_layout.addWidget(self.attendance_calendar_button)
        self.member_target_ratios_button = QPushButton("Hệ số tải mục tiêu theo tháng")
        self.member_target_ratios_button.setToolTip(
            "Đặt mức tải mục tiêu tương đối riêng cho từng nhân sự theo tháng."
        )
        self.member_target_ratios_button.clicked.connect(self._edit_monthly_target_ratios)
        staff_layout.addWidget(self.member_target_ratios_button)
        splitter.addWidget(staff_card)

        detail_card = Card()
        detail_layout = QVBoxLayout(detail_card)
        detail_layout.setContentsMargins(14, 10, 14, 14)
        self.detail_tabs = QTabWidget()

        log_page = QWidget()
        log_layout = QVBoxLayout(log_page)
        log_layout.setContentsMargins(8, 8, 8, 8)
        log_tools = QHBoxLayout()
        self.copy_log_button = QPushButton("Sao chép nhật ký")
        self.open_log_button = QPushButton("Mở file nhật ký")
        log_tools.addWidget(self.copy_log_button)
        log_tools.addWidget(self.open_log_button)
        log_tools.addStretch(1)
        log_layout.addLayout(log_tools)
        self.log_text = QPlainTextEdit()
        self.log_text.setReadOnly(True)
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)
        mono.setPointSize(10)
        self.log_text.setFont(mono)
        self.log_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        log_layout.addWidget(self.log_text, 1)
        self.detail_tabs.addTab(log_page, "Nhật ký hoạt động")

        skipped_page = QWidget()
        skipped_layout = QVBoxLayout(skipped_page)
        skipped_layout.setContentsMargins(8, 8, 8, 8)
        skipped_tools = QHBoxLayout()
        self.skipped_status = QLabel("Chưa có dữ liệu phiếu chưa giao")
        self.skipped_status.setObjectName("subtitle")
        skipped_tools.addWidget(self.skipped_status)
        skipped_tools.addStretch(1)
        self.refresh_skipped_button = QPushButton("Làm mới")
        self.refresh_skipped_button.setToolTip(
            "Đọc lại danh sách từ OneBSS và đánh giá lại lý do; không giao phiếu."
        )
        self.read_unassigned_button = QPushButton("Đọc phiếu")
        self.read_unassigned_button.setToolTip(
            "Đọc lại danh sách Chưa giao trên OneBSS và cập nhật bảng; không tự giao phiếu."
        )
        self.pause_dispatch_button = QPushButton("Tạm dừng giao")
        self.pause_dispatch_button.setAutoDefault(False)
        self.pause_dispatch_button.setToolTip(
            "Tạm dừng trước lô phiếu tiếp theo để rà soát và chỉ định người nhận."
        )
        self.open_skipped_button = QPushButton("Mở file CSV")
        skipped_tools.addWidget(self.pause_dispatch_button)
        skipped_tools.addWidget(self.read_unassigned_button)
        skipped_tools.addWidget(self.refresh_skipped_button)
        skipped_tools.addWidget(self.open_skipped_button)
        skipped_layout.addLayout(skipped_tools)
        override_tools = QHBoxLayout()
        override_tools.addWidget(QLabel("Chỉ định người nhận cho phiếu đang chọn:"))
        self.skipped_assignee_combo = QComboBox()
        self.skipped_assignee_combo.setMinimumWidth(190)
        self.skipped_assignee_combo.setToolTip(
            "Chọn một hoặc nhiều phiếu; tất cả sẽ được chỉ định cho nhân sự này, "
            "không phụ thuộc nhóm quy tắc"
        )
        self.assign_skipped_button = QPushButton("Chỉ định người nhận")
        self.cancel_skipped_override_button = QPushButton("Hủy chỉ định")
        override_tools.addWidget(self.skipped_assignee_combo)
        override_tools.addWidget(self.assign_skipped_button)
        override_tools.addWidget(self.cancel_skipped_override_button)
        override_tools.addStretch(1)
        skipped_layout.addLayout(override_tools)
        self.skipped_table = QTableWidget()
        self.skipped_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.skipped_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.skipped_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.skipped_table.setAlternatingRowColors(True)
        self.skipped_table.setWordWrap(False)
        self.skipped_table.verticalHeader().setVisible(False)
        skipped_splitter = QSplitter(Qt.Vertical)
        skipped_splitter.addWidget(self.skipped_table)
        self.skipped_detail_text = QPlainTextEdit()
        self.skipped_detail_text.setReadOnly(True)
        self.skipped_detail_text.setPlaceholderText(
            "Chọn một phiếu để xem đầy đủ nội dung và lý do chưa giao."
        )
        skipped_splitter.addWidget(self.skipped_detail_text)
        skipped_splitter.setStretchFactor(0, 3)
        skipped_splitter.setStretchFactor(1, 2)
        skipped_layout.addWidget(skipped_splitter, 1)
        self.detail_tabs.addTab(skipped_page, "Phiếu chưa giao")

        assigned_page = QWidget()
        assigned_layout = QVBoxLayout(assigned_page)
        assigned_tools = QHBoxLayout()
        assigned_tools.addWidget(QLabel("Ngày giao:"))
        self.assigned_date = QDateEdit()
        self.assigned_date.setCalendarPopup(True)
        self.assigned_date.setDate(QDate.currentDate())
        self.assigned_date.dateChanged.connect(lambda _date: self._refresh_assigned())
        assigned_tools.addWidget(self.assigned_date)
        self.refresh_assigned_button = QPushButton("Làm mới")
        assigned_tools.addWidget(self.refresh_assigned_button)
        assigned_tools.addStretch(1)
        assigned_layout.addLayout(assigned_tools)
        assigned_filter_layout = QHBoxLayout()
        self.assigned_filters: list[QLineEdit] = []
        filter_hints = (
            "Lọc mã giao dịch", "Lọc mã thuê bao", "Lọc dịch vụ",
            "Lọc tên KH / thuê bao", "Lọc người nhận", "Lọc thời điểm",
        )
        for hint in filter_hints:
            field = QLineEdit()
            field.setPlaceholderText(hint)
            field.textChanged.connect(self._apply_assigned_filters)
            self.assigned_filters.append(field)
            assigned_filter_layout.addWidget(field, 1)
        assigned_layout.addLayout(assigned_filter_layout)
        self.assigned_table = QTableWidget()
        self.assigned_table.setColumnCount(6)
        self.assigned_table.setHorizontalHeaderLabels(
            [
                "Mã giao dịch", "Mã thuê bao", "Dịch vụ",
                "Tên KH / Tên thuê bao", "Người nhận", "Thời điểm giao",
            ]
        )
        self.assigned_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.assigned_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.assigned_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        header = self.assigned_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        for column, width in enumerate((190, 145, 150, 300, 165, 210)):
            self.assigned_table.setColumnWidth(column, width)
        header.setStretchLastSection(False)
        assigned_layout.addWidget(self.assigned_table, 1)
        reassign_tools = QHBoxLayout()
        reassign_tools.addWidget(QLabel("Giao lại cho:"))
        self.reassign_assignee_combo = QComboBox()
        reassign_tools.addWidget(self.reassign_assignee_combo)
        self.reassign_ticket_button = QPushButton("Giao lại phiếu")
        reassign_tools.addWidget(self.reassign_ticket_button)
        reassign_tools.addStretch(1)
        assigned_layout.addLayout(reassign_tools)
        self.detail_tabs.addTab(assigned_page, "Phiếu đã giao")

        telegram_page = QWidget()
        telegram_layout = QVBoxLayout(telegram_page)
        telegram_layout.setContentsMargins(16, 14, 16, 14)
        telegram_help = QLabel(
            "Gửi cảnh báo khi phiên OneBSS sắp hết hạn hoặc đã hết hạn, "
            "chu kỳ gặp lỗi, hay tiến trình dừng bất thường. "
            "Bot Token được lưu trong Keychain macOS, không ghi vào file cấu hình. "
            "Trên macOS, gửi /resume để khởi động lại từ xa; chỉ Chat ID đã cấu hình được phép."
        )
        telegram_help.setWordWrap(True)
        telegram_help.setObjectName("subtitle")
        telegram_layout.addWidget(telegram_help)
        telegram_form = QFormLayout()
        self.telegram_enabled = QCheckBox("Bật thông báo lỗi cho miền này")
        telegram_form.addRow("Trạng thái:", self.telegram_enabled)
        self.telegram_token = QLineEdit()
        self.telegram_token.setEchoMode(QLineEdit.Password)
        self.telegram_token.setPlaceholderText("123456789:AA...")
        telegram_form.addRow("Bot Token:", self.telegram_token)
        self.telegram_chat_id = QLineEdit()
        self.telegram_chat_id.setPlaceholderText("Ví dụ: 123456789 hoặc -100...")
        telegram_form.addRow("Chat ID:", self.telegram_chat_id)
        telegram_layout.addLayout(telegram_form)
        telegram_buttons = QHBoxLayout()
        self.save_telegram_button = QPushButton("Lưu cấu hình")
        self.test_telegram_button = QPushButton("Gửi tin thử")
        self.telegram_result = QLabel("")
        self.telegram_result.setWordWrap(True)
        telegram_buttons.addWidget(self.save_telegram_button)
        telegram_buttons.addWidget(self.test_telegram_button)
        telegram_buttons.addWidget(self.telegram_result, 1)
        telegram_layout.addLayout(telegram_buttons)
        listener_row = QHBoxLayout()
        listener_row.addWidget(QLabel("Listener điều khiển từ xa:"))
        self.telegram_listener_status = QLabel("Chưa kiểm tra")
        self.telegram_listener_status.setWordWrap(True)
        listener_row.addWidget(self.telegram_listener_status, 1)
        self.check_telegram_listener_button = QPushButton("Kiểm tra")
        self.stop_telegram_listener_button = QPushButton("Dừng listener")
        self.start_telegram_listener_button = QPushButton(
            f"Chạy bản {__version__}"
        )
        listener_row.addWidget(self.check_telegram_listener_button)
        listener_row.addWidget(self.stop_telegram_listener_button)
        listener_row.addWidget(self.start_telegram_listener_button)
        telegram_layout.addLayout(listener_row)
        telegram_layout.addStretch(1)
        self.detail_tabs.addTab(telegram_page, "Telegram")

        ingest_page = QWidget()
        ingest_layout = QVBoxLayout(ingest_page)
        ingest_layout.setContentsMargins(16, 14, 16, 14)
        ingest_help = QLabel(
            "Gửi phiếu đã giao lên API đồng thời với Google Sheets. "
            "Trạng thái mặc định là ‘Chưa xử lý’; Tỉnh và Tên dự án được gửi "
            "nếu có. Token được lưu trong Keychain macOS hoặc mã hóa bằng "
            "Windows DPAPI, không ghi vào file cấu hình hay nhật ký."
        )
        ingest_help.setWordWrap(True)
        ingest_help.setObjectName("subtitle")
        ingest_layout.addWidget(ingest_help)
        ingest_form = QFormLayout()
        self.ingest_enabled = QCheckBox("Bật gửi phiếu lên API cho miền này")
        ingest_form.addRow("Trạng thái:", self.ingest_enabled)
        self.ingest_token = QLineEdit()
        self.ingest_token.setEchoMode(QLineEdit.Password)
        self.ingest_token.setPlaceholderText("X-Ingest-Token")
        ingest_form.addRow("API Token:", self.ingest_token)
        ingest_layout.addLayout(ingest_form)
        ingest_buttons = QHBoxLayout()
        self.save_ingest_button = QPushButton("Lưu cấu hình API")
        self.ingest_result = QLabel("")
        self.ingest_result.setWordWrap(True)
        ingest_buttons.addWidget(self.save_ingest_button)
        ingest_buttons.addWidget(self.ingest_result, 1)
        ingest_layout.addLayout(ingest_buttons)
        ingest_layout.addStretch(1)
        self.detail_tabs.addTab(ingest_page, "API nhận phiếu")

        login_page = QWidget()
        login_layout = QVBoxLayout(login_page)
        login_layout.setContentsMargins(16, 14, 16, 14)
        login_help = QLabel(
            "Thông tin được lưu trong Keychain macOS hoặc kho bảo vệ Windows, "
            "không ghi vào cấu hình hay nhật ký. Khi OneBSS yêu cầu OTP, bot "
            "chỉ chấp nhận mã gửi từ Chat ID Telegram đã cấu hình."
        )
        login_help.setWordWrap(True)
        login_help.setObjectName("subtitle")
        login_layout.addWidget(login_help)
        login_form = QFormLayout()
        self.onebss_username = QLineEdit()
        self.onebss_username.setPlaceholderText("Tài khoản OneBSS")
        login_form.addRow("Tài khoản:", self.onebss_username)
        self.onebss_password = QLineEdit()
        self.onebss_password.setEchoMode(QLineEdit.Password)
        self.onebss_password.setPlaceholderText("Mật khẩu OneBSS")
        login_form.addRow("Mật khẩu:", self.onebss_password)
        login_layout.addLayout(login_form)
        login_buttons = QHBoxLayout()
        self.save_onebss_credentials_button = QPushButton("Lưu thông tin đăng nhập")
        self.onebss_credentials_result = QLabel("")
        self.onebss_credentials_result.setWordWrap(True)
        login_buttons.addWidget(self.save_onebss_credentials_button)
        login_buttons.addWidget(self.onebss_credentials_result, 1)
        login_layout.addLayout(login_buttons)
        login_layout.addStretch(1)
        self.detail_tabs.addTab(login_page, "Đăng nhập OneBSS")

        detail_layout.addWidget(self.detail_tabs, 1)
        splitter.addWidget(detail_card)
        splitter.setSizes([310, 740])
        splitter.setStretchFactor(1, 1)
        page.addWidget(splitter, 1)

        self.region_combo.currentIndexChanged.connect(self._on_region_changed)
        self.login_button.clicked.connect(lambda: self._start("login"))
        self.finish_login_button.clicked.connect(self._finish_login)
        self.plan_button.clicked.connect(lambda: self._start("plan"))
        self.start_button.clicked.connect(lambda: self._start("run"))
        self.stop_button.clicked.connect(self._stop)
        self.member_list.itemSelectionChanged.connect(self._save_settings)
        self.cycle_minutes.valueChanged.connect(lambda _value: self._save_settings())
        self.allow_outside_working_hours.toggled.connect(
            lambda _checked: self._save_settings()
        )
        self.update_rules_button.clicked.connect(self._update_rules_file)
        self.update_version_button.clicked.connect(self._check_version_update)
        self.copy_log_button.clicked.connect(self._copy_log)
        self.open_log_button.clicked.connect(self._open_log_file)
        self.refresh_skipped_button.clicked.connect(
            self._request_unassigned_read
        )
        self.read_unassigned_button.clicked.connect(self._request_unassigned_read)
        self.pause_dispatch_button.clicked.connect(self._toggle_dispatch_pause)
        self.refresh_assigned_button.clicked.connect(self._refresh_assigned)
        self.reassign_ticket_button.clicked.connect(self._queue_reassignment)
        self.open_skipped_button.clicked.connect(self._open_skipped_csv)
        self.skipped_table.itemSelectionChanged.connect(self._show_skipped_detail)
        self.assign_skipped_button.clicked.connect(self._assign_selected_skipped)
        self.cancel_skipped_override_button.clicked.connect(
            self._cancel_selected_skipped_override
        )
        self.save_telegram_button.clicked.connect(self._save_telegram_settings)
        self.test_telegram_button.clicked.connect(self._test_telegram)
        self.check_telegram_listener_button.clicked.connect(
            self._refresh_telegram_listener_status
        )
        self.stop_telegram_listener_button.clicked.connect(
            self._stop_telegram_listener
        )
        self.start_telegram_listener_button.clicked.connect(
            self._start_telegram_listener
        )
        self.save_onebss_credentials_button.clicked.connect(
            self._save_onebss_credentials
        )
        self.save_ingest_button.clicked.connect(self._save_ingest_settings)
        self._set_process_controls(False)

    def _connect_process(self) -> None:
        self.process.setProcessChannelMode(QProcess.MergedChannels)
        self.process.readyReadStandardOutput.connect(self._read_process_output)
        self.process.finished.connect(self._process_finished)
        self.process.errorOccurred.connect(self._process_error)

    def _load_settings(self) -> dict:
        try:
            return json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {"regions": {}}

    def _save_settings(self) -> None:
        region = self._selected_region()
        if region:
            self.settings.setdefault("regions", {}).setdefault(region.key, {})[
                "excluded_members"
            ] = list(self._selected_exclusions())
            self.settings["regions"][region.key]["poll_interval_minutes"] = (
                self.cycle_minutes.value()
            )
            self.settings["regions"][region.key]["allow_outside_working_hours"] = (
                self.allow_outside_working_hours.isChecked()
            )
            self.settings["last_region"] = region.key
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.settings_path.with_suffix(".tmp")
        temp_path.write_text(
            json.dumps(self.settings, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp_path.replace(self.settings_path)

    def _select_initial_region(self) -> None:
        wanted = str(self.settings.get("last_region", self.catalog.default_region))
        first_launch = "last_region" not in self.settings
        enabled_regions = [region for region in self.region_by_index if region.enabled]
        if first_launch and len(enabled_regions) > 1:
            labels = [region.name for region in enabled_regions]
            default_index = next(
                (i for i, region in enumerate(enabled_regions)
                 if region.key == self.catalog.default_region),
                0,
            )
            selected, accepted = QInputDialog.getItem(
                self,
                "Chọn miền mặc định",
                "Chọn miền ATS OneBSS sẽ mở mặc định:",
                labels,
                default_index,
                False,
            )
            if accepted:
                selected_region = next(
                    (region for region in enabled_regions if region.name == selected),
                    enabled_regions[default_index],
                )
                wanted = selected_region.key
        index = next(
            (
                item_index
                for item_index, region in enumerate(self.region_by_index)
                if region.key == wanted
            ),
            next(
                item_index
                for item_index, region in enumerate(self.region_by_index)
                if region.key == self.catalog.default_region
            ),
        )
        self.region_combo.setCurrentIndex(index)
        self._load_region(self.region_by_index[index])
        if first_launch:
            self._save_settings()

    def _selected_region(self) -> Region | None:
        index = self.region_combo.currentIndex()
        if 0 <= index < len(self.region_by_index):
            return self.region_by_index[index]
        return None

    def _on_region_changed(self, index: int) -> None:
        if not (0 <= index < len(self.region_by_index)):
            return
        if self.process.state() != QProcess.NotRunning:
            QMessageBox.warning(
                self,
                "Đang chạy",
                "Hãy dừng miền hiện tại trước khi chuyển sang miền khác.",
            )
            current_key = str(
                self.settings.get("last_region", self.catalog.default_region)
            )
            previous = next(
                i
                for i, region in enumerate(self.region_by_index)
                if region.key == current_key
            )
            self.region_combo.blockSignals(True)
            self.region_combo.setCurrentIndex(previous)
            self.region_combo.blockSignals(False)
            return
        self._load_region(self.region_by_index[index])

    def _load_region(self, region: Region) -> None:
        self.region_description.setText(region.description)
        self.member_list.clear()
        self.member_names = ()
        self.skipped_csv_path = None
        self.skipped_csv_stamp = None
        self.database_path = None
        self.attendance_calendar_path = None
        self.default_member_target_ratios = {}
        self.attendance_calendar_button.setVisible(False)
        default_interval = 15
        saved_outside_hours = (
            self.settings.get("regions", {})
            .get(region.key, {})
            .get("allow_outside_working_hours", False)
        )
        self.allow_outside_working_hours.blockSignals(True)
        self.allow_outside_working_hours.setChecked(bool(saved_outside_hours))
        self.allow_outside_working_hours.blockSignals(False)
        if region.enabled:
            try:
                self.member_names = region_member_names(region)
                config = load_config(region.config_path)
                self.default_member_target_ratios = {
                    name: f"{ratio:.2f}"
                    for name, ratio in config.member_target_ratios.items()
                }
                default_interval = config.poll_interval_minutes
                self.database_path = config.database
                self.attendance_calendar_path = config.attendance_calendar_file
                self.attendance_calendar_button.setVisible(
                    self.attendance_calendar_path is not None
                )
                self.skipped_csv_path = config.preview_csv.with_name(
                    "preview_skipped.csv"
                )
                self.log_path = user_data_root() / "logs" / f"{region.key}.log"
            except Exception as error:
                self._append_log(f"Không đọc được nhân sự {region.name}: {error}")
            excluded = set(
                self.settings.get("regions", {})
                .get(region.key, {})
                .get("excluded_members", [])
            )
            for name in self.member_names:
                item = QListWidgetItem(name)
                self.member_list.addItem(item)
                item.setSelected(name in excluded)
        saved_interval = (
            self.settings.get("regions", {})
            .get(region.key, {})
            .get("poll_interval_minutes", default_interval)
        )
        try:
            self.cycle_minutes.setValue(int(saved_interval))
        except (TypeError, ValueError):
            self.cycle_minutes.setValue(default_interval)
        self._load_telegram_settings(region)
        self._load_onebss_credentials(region)
        self._load_ingest_settings(region)
        self._refresh_skipped_csv(force=True)
        self.skipped_assignee_combo.clear()
        self.skipped_assignee_combo.addItems(self.member_names)
        self.reassign_assignee_combo.clear()
        self.reassign_assignee_combo.addItems(self.member_names)
        self._refresh_dispatch_pause()
        self._refresh_assigned()
        self.settings["last_region"] = region.key
        self._set_process_controls(False)

    def _edit_sheets_settings(self) -> None:
        region = self._selected_region()
        if region is None or not region.enabled or self._update_busy or self.process.state() != QProcess.NotRunning:
            return
        try:
            dialog = SheetsSettingsDialog(
                region.config_path,
                lambda operation: worker_command(region.config_path, operation, ()),
                lambda: self.process.state() != QProcess.NotRunning or self._update_busy,
                self,
            )
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Không mở được cấu hình Google Sheets", str(error))
            return
        self._sheets_dialog_open = True
        try:
            if dialog.exec() == QDialog.Accepted:
                self._append_log("Đã lưu cấu hình kết nối Google Sheets.")
        finally:
            self._sheets_dialog_open = False
            dialog.deleteLater()

    def _edit_attendance_calendar(self) -> None:
        region = self._selected_region()
        if self.attendance_calendar_path is None or region is None:
            return
        try:
            dialog = AttendanceCalendarDialog(
                self.attendance_calendar_path, self.member_names, region.name, self
            )
        except (OSError, ValueError) as error:
            QMessageBox.critical(self, "Không đọc được lịch", str(error))
            return
        if dialog.exec() == QDialog.Accepted:
            self._append_log(
                f"Đã lưu lịch làm việc {region.name}; đang đồng bộ lên Google Sheet..."
            )
            QTimer.singleShot(100, lambda: self._start("calendar-sync"))

    def _edit_monthly_target_ratios(self) -> None:
        region = self._selected_region()
        if region is None or not region.enabled:
            return
        if self.process.state() != QProcess.NotRunning:
            QMessageBox.warning(
                self, "Đang chạy", "Hãy dừng tác vụ trước khi sửa hệ số tải."
            )
            return
        region_settings = self.settings.setdefault("regions", {}).setdefault(
            region.key, {}
        )
        monthly = region_settings.setdefault("monthly_member_target_ratios", {})
        dialog = MonthlyTargetRatiosDialog(
            self.member_names,
            self.default_member_target_ratios,
            monthly,
            self,
        )
        if dialog.exec() == QDialog.Accepted:
            monthly[dialog.month_key()] = dialog.values()
            self._save_settings()
            self._append_log(
                f"Đã lưu hệ số tải mục tiêu tương đối cho {dialog.month_key()} ({region.name})."
            )

    def _selected_exclusions(self) -> tuple[str, ...]:
        return tuple(item.text() for item in self.member_list.selectedItems())

    def _update_rules_file(self) -> None:
        """Import a validated workbook for the selected region while stopped."""
        region = self._selected_region()
        if not region or not region.enabled:
            return
        if self.process.state() != QProcess.NotRunning:
            QMessageBox.warning(
                self,
                "Đang chạy",
                "Hãy dừng tác vụ trước khi cập nhật file Giao phiếu.",
            )
            return
        try:
            config = load_config(region.config_path)
        except Exception as error:
            QMessageBox.critical(self, "Không đọc được cấu hình", str(error))
            return
        editable_rules = editable_rules_file()
        preferred_source = (
            editable_rules
            if editable_rules and editable_rules.resolve() != config.rules_file.resolve()
            else config.rules_file.parent
        )
        source, _selected_filter = QFileDialog.getOpenFileName(
            self,
            "Chọn file Giao phiếu",
            str(preferred_source),
            "Excel Workbook (*.xlsx)",
        )
        if not source:
            return
        try:
            backup = install_rules_file(source, config.rules_file)
            rule_count = len(load_rules(config.rules_file))
        except Exception as error:
            QMessageBox.critical(
                self,
                "Không cập nhật được Giao phiếu",
                f"File không được thay thế. Lý do: {error}",
            )
            return
        backup_message = (
            f"\nBản trước: {backup.name}" if backup else ""
        )
        source_path = Path(source).expanduser().resolve()
        self._append_log(
            f"Đã cập nhật file Giao phiếu cho {region.name}: "
            f"{rule_count} quy tắc dịch vụ.\n"
            f"Nguồn: {source_path}\n"
            f"Đang dùng: {config.rules_file}{backup_message}"
        )
        QMessageBox.information(
            self,
            "Đã cập nhật Giao phiếu",
            f"Đã kiểm tra và cập nhật {rule_count} quy tắc cho {region.name}."
            f"\nQuy tắc mới sẽ được áp dụng khi bắt đầu tác vụ tiếp theo."
            f"\nNguồn: {source_path}"
            f"\nĐang dùng: {config.rules_file}"
            f"{backup_message}",
        )

    def _write_remote_update_result(self, message: str) -> bool:
        request_id = self._remote_update_request_id
        if not request_id:
            return False
        region = self._selected_region()
        if not region:
            return False
        path = user_data_root() / f"remote-result-{region.key}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"request_id": request_id, "message": message}, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary.replace(path)
        self._remote_update_request_id = None
        return True

    def _check_version_update(self, remote_request_id: str | None = None) -> None:
        self._remote_update_request_id = remote_request_id
        region = self._selected_region()
        if not region or not region.enabled:
            self._write_remote_update_result("Không thể cập nhật: miền đang chọn chưa được cấu hình.")
            return
        if self.process.state() != QProcess.NotRunning:
            message = "App đang chạy; hãy dừng giao phiếu rồi yêu cầu cập nhật lại."
            self._write_remote_update_result(message)
            if not remote_request_id:
                QMessageBox.warning(self, "Đang chạy", "Hãy dừng tác vụ trước khi cập nhật ứng dụng.")
            return
        if not region.update_repository:
            message = f"Chưa cấu hình kho cập nhật cho {region.name}."
            self._write_remote_update_result(message)
            if not remote_request_id:
                QMessageBox.information(self, "Chưa cấu hình", message)
            return
        if self._update_busy:
            self._write_remote_update_result("App đang xử lý một yêu cầu cập nhật khác.")
            return
        self._update_busy = True
        self.update_version_button.setText("Đang kiểm tra…")
        self._set_process_controls(False)
        repository = region.update_repository
        current_version = __version__
        self._append_log(
            f"Đang kiểm tra phiên bản {current_version} trên GitHub ({repository})…"
        )

        def check() -> None:
            try:
                release = latest_update(repository, current_version)
                self.update_signals.checked.emit(release, "")
            except Exception as error:
                self.update_signals.checked.emit(None, str(error))

        threading.Thread(target=check, name="ats-version-check", daemon=True).start()

    def _version_check_completed(self, release: object, error: str) -> None:
        if error:
            self._append_log(f"Kiểm tra phiên bản thất bại: {error}")
            remote = self._write_remote_update_result(f"Không kiểm tra được phiên bản: {error}")
            if not remote:
                QMessageBox.warning(self, "Không kiểm tra được phiên bản", error)
            self._update_busy = False
            self.update_version_button.setText("Kiểm tra phiên bản")
            self._set_process_controls(self.process.state() != QProcess.NotRunning)
            return
        if release is None:
            self._append_log(
                f"Không tìm thấy bản phát hành mới trên GitHub; "
                f"phiên bản hiện tại là {__version__}."
            )
            message = f"Không có bản mới hơn. Phiên bản hiện tại: {__version__}."
            remote = self._write_remote_update_result(message)
            if not remote:
                QMessageBox.information(self, "Không có bản mới", message)
            self._update_busy = False
            self.update_version_button.setText("Kiểm tra phiên bản")
            self._set_process_controls(self.process.state() != QProcess.NotRunning)
            return

        assert isinstance(release, UpdateRelease)
        notes = release.notes or "Không có ghi chú phát hành."
        if not self._remote_update_request_id:
            prompt = QMessageBox(self)
            prompt.setWindowTitle("Có phiên bản mới")
            prompt.setIcon(QMessageBox.Information)
            prompt.setText(
                f"Có phiên bản {release.version} (hiện tại {__version__}).\n"
                "Tải và cài đặt ngay?"
            )
            prompt.setInformativeText(notes[:4000])
            prompt.setTextFormat(Qt.PlainText)
            prompt.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            prompt.setDefaultButton(QMessageBox.No)
            if prompt.exec() != QMessageBox.Yes:
                self._append_log(f"Đã hoãn cập nhật lên {release.version}.")
                self._update_busy = False
                self.update_version_button.setText("Kiểm tra phiên bản")
                self._set_process_controls(self.process.state() != QProcess.NotRunning)
                return
        try:
            target = detect_install_target()
        except UpdateError as target_error:
            self._append_log(f"Không thể tự cài bản mới: {target_error}")
            remote = self._write_remote_update_result(f"Không thể tự cài bản mới: {target_error}")
            if not remote:
                QMessageBox.warning(self, "Không thể tự cài đặt", str(target_error))
            self._update_busy = False
            self.update_version_button.setText("Kiểm tra phiên bản")
            self._set_process_controls(self.process.state() != QProcess.NotRunning)
            return

        self.update_version_button.setText("Đang tải…")
        self._append_log(
            f"Đang tải ATS OneBSS {release.version}; xác minh SHA-256 trước khi cài."
        )

        def download_and_stage() -> None:
            try:
                archive = download_asset(release, user_data_root() / "updates")
                result = stage_update(archive, target, release.version)
                self.update_signals.staged.emit(result, "")
            except Exception as stage_error:
                self.update_signals.staged.emit(None, str(stage_error))

        threading.Thread(
            target=download_and_stage,
            name=f"ats-update-{release.version}",
            daemon=True,
        ).start()

    def _update_download_completed(self, result: object, error: str) -> None:
        if error:
            self._append_log(f"Tải/cài đặt bản mới thất bại: {error}")
            remote = self._write_remote_update_result(f"Tải/cài đặt bản mới thất bại: {error}")
            if not remote:
                QMessageBox.critical(self, "Không cập nhật được", error)
            self._update_busy = False
            self.update_version_button.setText("Kiểm tra phiên bản")
            self._set_process_controls(self.process.state() != QProcess.NotRunning)
            return
        if not isinstance(result, tuple) or len(result) != 2:
            remote = self._write_remote_update_result("Lỗi cập nhật: không nhận được gói cài đặt hợp lệ.")
            self._update_busy = False
            self.update_version_button.setText("Kiểm tra phiên bản")
            self._set_process_controls(self.process.state() != QProcess.NotRunning)
            if not remote:
                QMessageBox.critical(self, "Lỗi cập nhật", "Không nhận được gói cài đặt hợp lệ.")
            return
        staged_app, backup_path = result
        try:
            target = detect_install_target()
            launch_installer(
                staged_app,
                backup_path,
                target,
                script_directory=user_data_root() / "updates",
            )
        except Exception as install_error:
            self._append_log(f"Không thể khởi chạy trình cài bản mới: {install_error}")
            remote = self._write_remote_update_result(f"Không thể khởi chạy trình cài bản mới: {install_error}")
            if not remote:
                QMessageBox.critical(self, "Không cập nhật được", str(install_error))
            self._update_busy = False
            self.update_version_button.setText("Kiểm tra phiên bản")
            self._set_process_controls(self.process.state() != QProcess.NotRunning)
            return
        self._append_log(
            f"Đã chuẩn bị bản cập nhật. Trình cài sẽ thay thế ứng dụng sau khi thoát; "
            f"bản sao lưu: {backup_path}."
        )
        remote = self._write_remote_update_result(
            "Đã tải và xác minh gói cập nhật. Trình cài đang thay thế ứng dụng; "
            "hãy kiểm tra phiên bản sau khi app mở lại."
        )
        if not remote:
            QMessageBox.information(
                self,
                "Đang cập nhật",
                "Gói đã tải và xác minh. Ứng dụng sẽ đóng, được cập nhật rồi mở lại.",
            )
        QTimer.singleShot(300, QApplication.instance().quit)

    def _start(self, mode: str) -> None:
        if self._sheets_dialog_open:
            self._append_log("Hãy đóng phần Kết nối Google Sheets trước khi chạy tác vụ.")
            return
        region = self._selected_region()
        if not region or not region.enabled:
            QMessageBox.information(
                self,
                "Chưa cấu hình",
                "Miền này chưa có nhân sự và quy tắc nên chưa thể chạy.",
            )
            return
        if self.process.state() != QProcess.NotRunning:
            QMessageBox.warning(
                self, "Đang chạy", "Một tác vụ ATS OneBSS đang hoạt động."
            )
            return
        try:
            load_config(region.config_path)
            self._save_settings()
        except Exception as error:
            if self.worker_state_path:
                self.worker_state_path.unlink(missing_ok=True)
                self.worker_state_path = None
            QMessageBox.critical(self, "Cấu hình không hợp lệ", str(error))
            return
        try:
            self._persist_telegram_settings(show_result=False)
        except TelegramError as error:
            if self.worker_state_path:
                self.worker_state_path.unlink(missing_ok=True)
                self.worker_state_path = None
            QMessageBox.warning(self, "Telegram chưa hợp lệ", str(error))
            self.detail_tabs.setCurrentIndex(2)
            return
        try:
            self._persist_ingest_settings(show_result=False)
        except CredentialStoreError as error:
            if self.worker_state_path:
                self.worker_state_path.unlink(missing_ok=True)
                self.worker_state_path = None
            QMessageBox.warning(self, "API Token chưa hợp lệ", str(error))
            self.detail_tabs.setCurrentIndex(3)
            return

        command = worker_command(
            region.config_path,
            mode,
            self._selected_exclusions(),
            self.cycle_minutes.value() if mode in {"run", "watch"} else None,
            self.allow_outside_working_hours.isChecked(),
        )
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("PYTHONUNBUFFERED", "1")
        environment.insert("PYTHONIOENCODING", "utf-8")
        if self.telegram_enabled.isChecked():
            token = self.telegram_token.text().strip()
            chat_id = self.telegram_chat_id.text().strip()
            environment.insert(TELEGRAM_TOKEN_ENV, token)
            environment.insert(TELEGRAM_CHAT_ID_ENV, chat_id)
            environment.insert(TELEGRAM_REGION_ENV, region.name)
        if self.ingest_enabled.isChecked():
            environment.insert(
                INGEST_API_TOKEN_ENV, self.ingest_token.text().strip()
            )
        environment.insert("ATS_ONEBSS_REGION_KEY", region.key)
        monthly_ratios = (
            self.settings.get("regions", {}).get(region.key, {}).get(
                "monthly_member_target_ratios", {}
            )
        )
        environment.insert(
            MONTHLY_TARGET_RATIOS_ENV,
            json.dumps(monthly_ratios, ensure_ascii=False),
        )
        self.process.setProcessEnvironment(environment)
        self.process_mode = mode
        self._login_ready_to_auto_start = False
        self.closing_after_stop = False
        self._output_decoder = codecs.getincrementaldecoder("utf-8")(
            errors="replace"
        )
        self._session_output_buffer = ""
        self._session_expiry_epoch = None
        self._session_expiry_unknown = False
        self._session_expired = False
        self.worker_state_path = user_data_root() / f"{region.key}-worker-state.json"
        self.worker_state_path.write_text(
            json.dumps({"starting": True}), encoding="utf-8"
        )
        self.process.start(command[0], command[1:])
        if not self.process.waitForStarted(5000):
            self.process_mode = ""
            self.worker_state_path.unlink(missing_ok=True)
            self.worker_state_path = None
            QMessageBox.critical(
                self,
                "Không khởi động được",
                self.process.errorString() or "Không tạo được tiến trình nền.",
            )
            return
        self.worker_state_path.write_text(
            json.dumps({"pid": int(self.process.processId())}), encoding="utf-8"
        )

        label = {
            "login": "Đang chờ đăng nhập",
            "plan": "Đang chạy thử",
            "run": "Đang tự động giao phiếu",
        }.get(mode, "Đang hoạt động")
        self.status_label.setText(f"{region.name}: {label}")
        self._append_log("\n" + "=" * 68)
        self._append_log(f"Khởi động {label.lower()} cho {region.name}...")
        if self._selected_exclusions():
            self._append_log(
                "Tạm không giao cho: " + ", ".join(self._selected_exclusions())
            )
        self._set_process_controls(True)
        self._refresh_dispatch_pause()
        self._start_caffeinate_if_needed()

    def _start_caffeinate_if_needed(self) -> None:
        if (
            sys.platform != "darwin"
            or not self.keep_awake.isChecked()
            or self.process.state() == QProcess.NotRunning
        ):
            return
        try:
            self.caffeinate_process = subprocess.Popen(
                [
                    "/usr/bin/caffeinate",
                    "-ims",
                    "-w",
                    str(int(self.process.processId())),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._append_log("Đã bật chế độ giữ máy Mac không Sleep.")
        except OSError as error:
            self._append_log(f"Không bật được caffeinate: {error}")

    def _read_process_output(self) -> None:
        raw = bytes(self.process.readAllStandardOutput())
        if not raw:
            return
        output = self._output_decoder.decode(raw, final=False)
        self._consume_worker_output(output)

    def _consume_worker_output(self, output: str, final: bool = False) -> None:
        self._session_output_buffer += output
        lines = self._session_output_buffer.splitlines(keepends=True)
        self._session_output_buffer = ""
        if lines and not lines[-1].endswith(("\n", "\r")) and not final:
            self._session_output_buffer = lines.pop()
        visible: list[str] = []
        for line in lines:
            clean = line.strip()
            expiry = re.fullmatch(
                r"ATS_ONEBSS_SESSION_EXPIRY=(\d+|unknown)", clean
            )
            if expiry:
                raw_expiry = expiry.group(1)
                self._session_expiry_epoch = (
                    int(raw_expiry) if raw_expiry.isdigit() else None
                )
                self._session_expiry_unknown = raw_expiry == "unknown"
                self._session_expired = False
                continue
            if clean == "ATS_ONEBSS_SESSION_STATE=expired":
                self._session_expired = True
                continue
            if clean == "ATS_ONEBSS_LOGIN_READY=1":
                self._login_ready_to_auto_start = True
                self._append_log(
                    "OneBSS và Google Sheets đã sẵn sàng; tự động lưu phiên..."
                )
                self._finish_login()
                continue
            visible.append(line)
        if visible:
            self._write_log_chunk("".join(visible))
        self._update_session_countdown()

    def _update_session_countdown(self) -> None:
        if self.process.state() == QProcess.NotRunning:
            self.session_countdown_label.setText("Phiên OneBSS: —")
        elif self._session_expired:
            self.session_countdown_label.setText("Phiên OneBSS: đã hết hạn")
        elif self._session_expiry_epoch is not None:
            remaining = max(
                0, self._session_expiry_epoch - int(datetime.now().timestamp())
            )
            hours, remainder = divmod(remaining, 3600)
            minutes, seconds = divmod(remainder, 60)
            self.session_countdown_label.setText(
                f"Phiên OneBSS còn: {hours:02d}:{minutes:02d}:{seconds:02d}"
            )
        elif self._session_expiry_unknown:
            self.session_countdown_label.setText(
                "Phiên OneBSS: máy chủ không công bố hạn token"
            )
        else:
            self.session_countdown_label.setText("Phiên OneBSS: đang kiểm tra")

    def _append_log(self, message: str) -> None:
        self._write_log_chunk(message + "\n")

    def _write_log_chunk(self, chunk: str) -> None:
        if not chunk:
            return
        cursor = self.log_text.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(chunk)
        scrollbar = self.log_text.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(chunk)
        except OSError:
            pass

    def _copy_log(self) -> None:
        QApplication.clipboard().setText(self.log_text.toPlainText())

    def _open_log_file(self) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.log_path.touch(exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.log_path)))
        except OSError as error:
            QMessageBox.warning(self, "Không mở được nhật ký", str(error))

    def _refresh_skipped_csv(self, force: bool = False) -> None:
        if self.database_path and self.database_path.is_file():
            try:
                ledger = Ledger(self.database_path, initialize=False)
                read_status_reader = getattr(ledger, "unassigned_read_status", None)
                read_status = read_status_reader() if callable(read_status_reader) else {}
                records = ledger.unassigned_rows()
                overrides = ledger.manual_overrides()
                headers = ["Mã giao dịch", "Mã thuê bao", "Dịch vụ", "Tên thuê bao", "Tên KH", "Tỉnh LĐ", "Lý do", "Đọc lúc", "Chỉ định riêng"]
                rows = [[r["transaction_id"], r["subscriber_id"], r["service"], r["subscriber_name"], r["customer_name"], r["labor_province"], r["reason"], r["read_at"], overrides.get(f'{r["transaction_id"]}|{r["subscriber_id"]}', "")] for r in records]
                snapshot = tuple(
                    (str(record.get("ticket_key", "")), *map(str, row))
                    for record, row in zip(records, rows, strict=True)
                )
                status_text = {
                    "queued": "Đang chờ đọc",
                    "reading": "Đang đọc",
                    "done": f"Đã đọc {read_status.get('count', 0)} phiếu",
                    "error": f"Lỗi đọc: {read_status.get('error', '')}",
                }.get(str(read_status.get("status", "")), "")
                suffix = f" · {status_text}" if status_text else ""
                if snapshot == getattr(self, "_skipped_snapshot", None):
                    self.skipped_status.setText(
                        f"{len(rows)} phiếu chưa giao — danh sách OneBSS hiện tại{suffix}"
                    )
                    return
                selected_keys = {
                    item.data(Qt.UserRole)
                    for index in self.skipped_table.selectionModel().selectedRows()
                    if (item := self.skipped_table.item(index.row(), 0)) is not None
                    and item.data(Qt.UserRole)
                }
                current_key = None
                current_item = self.skipped_table.item(self.skipped_table.currentRow(), 0)
                if current_item is not None:
                    current_key = current_item.data(Qt.UserRole)
                self._skipped_snapshot = snapshot
                self.skipped_table.setSortingEnabled(False)
                self.skipped_table.clear()
                self.skipped_table.setColumnCount(len(headers))
                self.skipped_table.setRowCount(len(rows))
                self.skipped_table.setHorizontalHeaderLabels(headers)
                for ri, row in enumerate(rows):
                    for ci, value in enumerate(row):
                        item = QTableWidgetItem(str(value))
                        if ci == 0:
                            item.setData(
                                Qt.UserRole,
                                (records[ri]["transaction_id"], records[ri]["subscriber_id"]),
                            )
                        self.skipped_table.setItem(ri, ci, item)
                self.skipped_table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
                for ci in range(8): self.skipped_table.setColumnWidth(ci, 145)
                self.skipped_table.horizontalHeader().setSectionResizeMode(8, QHeaderView.Stretch)
                row_by_key = {
                    (str(record["transaction_id"]), str(record["subscriber_id"])): row_index
                    for row_index, record in enumerate(records)
                }
                for key in selected_keys:
                    if key in row_by_key:
                        self.skipped_table.selectRow(row_by_key[key])
                if current_key in row_by_key:
                    self.skipped_table.setCurrentCell(row_by_key[current_key], 0)
                self.skipped_status.setText(
                    f"{len(rows)} phiếu chưa giao — danh sách OneBSS hiện tại{suffix}"
                )
                self.open_skipped_button.setEnabled(False)
                self.skipped_csv_stamp = None
                return
            except Exception as error:
                self.skipped_status.setText(f"Không đọc được danh sách phiếu: {error}")
                return
        path = self.skipped_csv_path
        if path is None or not path.is_file():
            if force or self.skipped_table.rowCount():
                self.skipped_table.clear()
                self.skipped_table.setRowCount(0)
                self.skipped_table.setColumnCount(0)
                self.skipped_detail_text.clear()
            self.skipped_status.setText("Chưa có file preview_skipped.csv")
            self.open_skipped_button.setEnabled(False)
            self.skipped_csv_stamp = None
            return
        try:
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            if not force and stamp == self.skipped_csv_stamp:
                return
            headers, rows = read_skipped_csv(path)
        except (OSError, csv.Error) as error:
            self.skipped_status.setText(f"Không đọc được CSV: {error}")
            return
        self.skipped_table.setSortingEnabled(False)
        self.skipped_table.clear()
        overrides = (
            Ledger(self.database_path, initialize=False).manual_overrides()
            if self.database_path else {}
        )
        display_headers = [*headers, "Chỉ định riêng"]
        self.skipped_table.setColumnCount(len(display_headers))
        self.skipped_table.setRowCount(len(rows))
        self.skipped_table.setHorizontalHeaderLabels(display_headers)
        for row_index, row in enumerate(rows):
            for column_index, value in enumerate(row[: len(headers)]):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if column_index == 0:
                    item.setData(
                        Qt.UserRole,
                        (row[0] if row else "", row[1] if len(row) > 1 else ""),
                    )
                self.skipped_table.setItem(row_index, column_index, item)
            transaction_id = row[0] if row else ""
            subscriber_id = row[1] if len(row) > 1 else ""
            assignee = overrides.get(f"{transaction_id}|{subscriber_id}", "")
            self.skipped_table.setItem(
                row_index, len(headers), QTableWidgetItem(assignee)
            )
        header = self.skipped_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        for column in range(min(4, len(headers))):
            header.resizeSection(column, 145)
        if headers:
            header.setSectionResizeMode(len(headers) - 1, QHeaderView.Stretch)
        self.skipped_table.setSortingEnabled(True)
        self.skipped_status.setText(
            f"{len(rows)} phiếu chưa giao — {path.name}"
        )
        self.open_skipped_button.setEnabled(True)
        self.skipped_csv_stamp = stamp
        if rows:
            self.skipped_table.selectRow(0)
        else:
            self.skipped_detail_text.clear()

    def _request_unassigned_read(self) -> None:
        if (
            self.process.state() == QProcess.NotRunning
            or self.process_mode != "run"
            or not self.database_path
        ):
            QMessageBox.information(
                self, "Cần chạy tự động",
                "Hãy bật chạy tự động để ứng dụng đọc danh sách từ OneBSS.",
            )
            return
        try:
            ledger = Ledger(self.database_path, initialize=False)
            if not ledger.request_unassigned_read():
                QMessageBox.information(
                    self, "Đang xử lý", "Yêu cầu đọc phiếu đã nằm trong hàng đợi."
                )
                return
            self._append_log(
                "Đã đưa yêu cầu đọc lại và đánh giá Phiếu chưa giao vào hàng đợi; "
                "không giao phiếu."
            )
            self._refresh_skipped_csv(force=True)
        except Exception as error:
            QMessageBox.warning(self, "Không đưa được yêu cầu vào hàng đợi", str(error))

    def _selected_skipped_ticket(self) -> tuple[str, str] | None:
        tickets = self._selected_skipped_tickets()
        return tickets[0] if tickets else None

    def _selected_skipped_tickets(self) -> list[tuple[str, str]]:
        rows = sorted({index.row() for index in self.skipped_table.selectionModel().selectedRows()})
        if not rows and self.skipped_table.currentRow() >= 0:
            rows = [self.skipped_table.currentRow()]
        if not rows:
            return []
        headers = {
            self.skipped_table.horizontalHeaderItem(column).text(): column
            for column in range(self.skipped_table.columnCount())
            if self.skipped_table.horizontalHeaderItem(column)
        }
        tickets: list[tuple[str, str]] = []
        for row in rows:
            identity_item = self.skipped_table.item(row, 0)
            identity = identity_item.data(Qt.UserRole) if identity_item else None
            if identity and len(identity) == 2:
                transaction_id, subscriber_id = map(str, identity)
                if not transaction_id.strip():
                    QMessageBox.warning(
                        self, "Thiếu thông tin phiếu",
                        f"Dòng {row + 1} không có Mã giao dịch nên không thể chỉ định an toàn.",
                    )
                    return []
                tickets.append((transaction_id.strip(), subscriber_id.strip()))
                continue
            transaction_column = headers.get("Mã giao dịch")
            subscriber_column = headers.get("Mã thuê bao")
            transaction_item = (
                self.skipped_table.item(row, transaction_column)
                if transaction_column is not None else None
            )
            subscriber_item = (
                self.skipped_table.item(row, subscriber_column)
                if subscriber_column is not None else None
            )
            transaction_id = transaction_item.text().strip() if transaction_item else ""
            subscriber_id = subscriber_item.text().strip() if subscriber_item else ""
            if not transaction_id:
                QMessageBox.warning(
                    self, "Thiếu thông tin phiếu",
                    f"Dòng {row + 1} không có Mã giao dịch nên không thể chỉ định an toàn.",
                )
                return []
            tickets.append((transaction_id, subscriber_id))
        return list(dict.fromkeys(tickets))

    def _assign_selected_skipped(self) -> None:
        if not self.database_path:
            return
        tickets = self._selected_skipped_tickets()
        assignee = self.skipped_assignee_combo.currentText().strip()
        if not tickets or not assignee:
            return
        preview = "\n".join(
            f"• {transaction_id} / {subscriber_id or '—'}"
            for transaction_id, subscriber_id in tickets[:8]
        )
        if len(tickets) > 8:
            preview += f"\n… và {len(tickets) - 8} phiếu khác"
        answer = QMessageBox.question(
            self, "Xác nhận chỉ định người nhận",
            f"Chỉ định {len(tickets)} phiếu đang chọn cho {assignee}?\n{preview}\n\n"
            "Phiếu sẽ được ưu tiên giao cho nhân sự này ở lượt xử lý tiếp theo, "
            "kể cả khi trái với quy tắc phân nhóm.",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            Ledger(self.database_path, initialize=False).set_manual_overrides(
                tickets, assignee
            )
        except Exception as error:
            QMessageBox.warning(self, "Không lưu được chỉ định", str(error))
            return
        self._append_log(
            f"Đã chỉ định riêng {len(tickets)} phiếu cho {assignee}; "
            "sẽ áp dụng ở lượt xử lý tiếp theo."
        )
        self._refresh_skipped_csv(force=True)

    def _cancel_selected_skipped_override(self) -> None:
        if not self.database_path:
            return
        ticket = self._selected_skipped_ticket()
        if not ticket:
            return
        try:
            Ledger(self.database_path, initialize=False).remove_manual_override(
                ticket[0], ticket[1]
            )
        except Exception as error:
            QMessageBox.warning(self, "Không hủy được chỉ định", str(error))
            return
        self._append_log(f"Đã hủy chỉ định riêng cho phiếu {ticket[0]} / {ticket[1]}.")
        self._refresh_skipped_csv(force=True)

    def _show_skipped_detail(self) -> None:
        """Show every field of the selected skipped ticket without truncation."""
        row = self.skipped_table.currentRow()
        if row < 0:
            self.skipped_detail_text.clear()
            return
        details: list[str] = []
        for column in range(self.skipped_table.columnCount()):
            header = self.skipped_table.horizontalHeaderItem(column)
            item = self.skipped_table.item(row, column)
            label = header.text() if header else f"Cột {column + 1}"
            value = item.text() if item else ""
            details.append(f"{label}: {value or '—'}")
        self.skipped_detail_text.setPlainText("\n\n".join(details))

    def _open_skipped_csv(self) -> None:
        if self.skipped_csv_path and self.skipped_csv_path.is_file():
            QDesktopServices.openUrl(
                QUrl.fromLocalFile(str(self.skipped_csv_path))
            )

    def _refresh_dispatch_pause(self) -> None:
        region = self._selected_region()
        try:
            paused, _ = (
                Ledger(self.database_path, initialize=False).dispatch_pause_status()
                if self.database_path else (False, None)
            )
        except sqlite3.Error:
            self.pause_dispatch_button.setEnabled(False)
            self.pause_dispatch_button.setText("Chưa đọc được trạng thái giao")
            return
        self._dispatch_paused_displayed = paused
        self.pause_dispatch_button.setEnabled(bool(self.database_path))
        self.pause_dispatch_button.setText("Tiếp tục giao" if paused else "Tạm dừng giao")
        if (
            region and self.process_mode == "run"
            and self.process.state() != QProcess.NotRunning
            and self.status_label.text() != "Đang dừng an toàn..."
        ):
            status = "Đang tạm dừng giao phiếu" if paused else "Đang tự động giao phiếu"
            self.status_label.setText(f"{region.name}: {status}")

    def _toggle_dispatch_pause(self) -> None:
        if not self.database_path:
            return
        try:
            message = Ledger(self.database_path, initialize=False).set_dispatch_paused(
                not self._dispatch_paused_displayed, source="Giao diện Phiếu chưa giao",
            )
            if message:
                self._append_log(message)
        except Exception as error:
            QMessageBox.warning(self, "Không đổi được trạng thái giao", str(error))
        finally:
            self._refresh_dispatch_pause()

    def _refresh_assigned(self) -> None:
        if not self.database_path or not self.database_path.is_file():
            if self.assigned_table.rowCount():
                self.assigned_table.setRowCount(0)
            self._assigned_snapshot = ()
            return
        day = self.assigned_date.date().toString("yyyy-MM-dd")
        rows = Ledger(self.database_path, initialize=False).assigned_rows(day)
        snapshot = tuple(
            tuple(str(record.get(key, "")) for key in (
                "ledger_key", "transaction_id", "subscriber_id", "service",
                "customer_name", "subscriber_name", "assignee", "created_at",
            ))
            for record in rows
        )
        if snapshot == getattr(self, "_assigned_snapshot", None):
            return
        selected_keys = {
            item.data(Qt.UserRole)[0]
            for row_index in self.assigned_table.selectionModel().selectedRows()
            if (item := self.assigned_table.item(row_index.row(), 0)) is not None
            and item.data(Qt.UserRole)
        }
        self._assigned_snapshot = snapshot
        self.assigned_table.setRowCount(len(rows))
        row_by_key: dict[str, int] = {}
        for ri, record in enumerate(rows):
            row_by_key[record["ledger_key"]] = ri
            display_name = " — ".join(
                value for value in (
                    record.get("customer_name", ""),
                    record.get("subscriber_name", ""),
                ) if value
            )
            values = [
                record["transaction_id"], record["subscriber_id"],
                record["service"], display_name, record["assignee"],
                record["created_at"],
            ]
            for ci, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if ci == 0:
                    item.setData(Qt.UserRole, (record["ledger_key"], record["assignee"]))
                self.assigned_table.setItem(ri, ci, item)
        selection = self.assigned_table.selectionModel()
        for ledger_key in selected_keys & row_by_key.keys():
            index = self.assigned_table.model().index(row_by_key[ledger_key], 0)
            selection.select(
                index,
                QItemSelectionModel.SelectionFlag.Select
                | QItemSelectionModel.SelectionFlag.Rows,
            )
        self._apply_assigned_filters()

    def _apply_assigned_filters(self, *_args) -> None:
        if not hasattr(self, "assigned_filters"):
            return
        terms = [
            unicodedata.normalize("NFC", field.text()).strip().casefold()
            for field in self.assigned_filters
        ]
        for row in range(self.assigned_table.rowCount()):
            visible = True
            for column, term in enumerate(terms):
                if not term:
                    continue
                item = self.assigned_table.item(row, column)
                value = unicodedata.normalize(
                    "NFC", item.text() if item else ""
                ).casefold()
                if term not in value:
                    visible = False
                    break
            self.assigned_table.setRowHidden(row, not visible)
            if not visible:
                index = self.assigned_table.model().index(row, 0)
                self.assigned_table.selectionModel().select(
                    index,
                    QItemSelectionModel.SelectionFlag.Deselect
                    | QItemSelectionModel.SelectionFlag.Rows,
                )

    def _queue_reassignment(self) -> None:
        selection_model = self.assigned_table.selectionModel()
        all_selected_rows = selection_model.selectedRows()
        selected_rows = [
            index for index in all_selected_rows
            if not self.assigned_table.isRowHidden(index.row())
        ]
        hidden_selection_count = len(all_selected_rows) - len(selected_rows)
        for index in all_selected_rows:
            if self.assigned_table.isRowHidden(index.row()):
                selection_model.select(
                    index,
                    QItemSelectionModel.SelectionFlag.Deselect
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
        selected: list[tuple[str, str, str]] = []
        for row_index in selected_rows:
            item = self.assigned_table.item(row_index.row(), 0)
            data = item.data(Qt.UserRole) if item else None
            if data:
                selected.append((str(data[0]), str(data[1]), item.text()))
        requested = self.reassign_assignee_combo.currentText().strip()
        if not selected or not requested:
            QMessageBox.information(
                self, "Chọn phiếu", "Hãy chọn một hoặc nhiều phiếu và nhân sự nhận mới."
            )
            return
        changes = [(key, previous) for key, previous, _ticket in selected if previous != requested]
        already_assigned = len(selected) - len(changes)
        if not changes:
            QMessageBox.information(
                self, "Không cần giao lại", "Các phiếu chọn đã được giao cho nhân sự này."
            )
            return
        ticket_list = ", ".join(ticket for _key, _previous, ticket in selected[:5])
        if len(selected) > 5:
            ticket_list += f" và {len(selected) - 5} phiếu khác"
        already_note = (
            f"\nBỏ qua {already_assigned} phiếu đã thuộc người nhận này."
            if already_assigned else ""
        )
        hidden_note = (
            f"\nBỏ qua {hidden_selection_count} dòng đang bị ẩn bởi bộ lọc."
            if hidden_selection_count else ""
        )
        confirmation = (
            f"Giao lại {len(changes)} phiếu cho {requested}?\n"
            f"{ticket_list}{already_note}{hidden_note}\n"
            "App sẽ cập nhật OneBSS, gửi SMS theo thao tác giao của OneBSS "
            "và sửa đúng các dòng Google Sheet."
        )
        if QMessageBox.question(
            self, "Xác nhận giao lại", confirmation,
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
        ) != QMessageBox.Yes:
            return
        try:
            queued = Ledger(
                self.database_path, initialize=False
            ).queue_reassignments(changes, requested)
            self._append_log(
                f"Đã đưa {queued}/{len(changes)} yêu cầu giao lại cho {requested} "
                "vào hàng đợi nền."
            )
        except Exception as error:
            QMessageBox.warning(self, "Không tạo được yêu cầu", str(error))

    def _load_telegram_settings(self, region: Region) -> None:
        values = (
            self.settings.get("regions", {})
            .get(region.key, {})
            .get("telegram", {})
        )
        self.telegram_enabled.setChecked(bool(values.get("enabled", False)))
        self.telegram_chat_id.setText(str(values.get("chat_id", "")))
        self.telegram_result.clear()
        token = ""
        if region.enabled:
            try:
                token = load_bot_token(region.key)
            except TelegramError as error:
                self._append_log(f"Không đọc được Telegram token: {error}")
        self.telegram_token.setText(token)
        for widget in (
            self.telegram_enabled,
            self.telegram_token,
            self.telegram_chat_id,
            self.save_telegram_button,
            self.test_telegram_button,
            self.check_telegram_listener_button,
            self.stop_telegram_listener_button,
            self.start_telegram_listener_button,
        ):
            widget.setEnabled(region.enabled)
        self._ensure_remote_supervisor(region)

    def _refresh_telegram_listener_status(self) -> list[dict[str, str]]:
        region = self._selected_region()
        processes: list[dict[str, str]] = []
        if region and region.enabled:
            try:
                processes = remote_supervisor_processes(region.key)
            except (OSError, subprocess.SubprocessError) as error:
                self.telegram_listener_status.setText(
                    f"Không kiểm tra được tiến trình listener: {error}"
                )
                self.telegram_listener_status.setStyleSheet("color: #b42318;")
                self.stop_telegram_listener_button.setEnabled(False)
                self.start_telegram_listener_button.setEnabled(False)
                return []
        if not processes:
            self.telegram_listener_status.setText("Đang dừng")
            self.telegram_listener_status.setStyleSheet("color: #607080;")
        else:
            details = [
                f"v{item['version']} · PID {item['pid']}"
                + (f" · chạy từ {item['started']}" if item["started"] else "")
                for item in processes
            ]
            stale = any(item["version"] != __version__ for item in processes)
            self.telegram_listener_status.setText(
                ("Cần khởi động lại: " if stale else "Đang chạy: ")
                + "; ".join(details)
            )
            self.telegram_listener_status.setStyleSheet(
                "color: #b42318;" if stale else "color: #16794b;"
            )
        enabled = bool(region and region.enabled and sys.platform == "darwin")
        self.stop_telegram_listener_button.setEnabled(enabled and bool(processes))
        self.start_telegram_listener_button.setEnabled(enabled and not processes)
        return processes

    def _start_telegram_listener(self) -> None:
        region = self._selected_region()
        if not region or not region.enabled or sys.platform != "darwin":
            return
        try:
            processes = remote_supervisor_processes(region.key)
            if processes:
                self._refresh_telegram_listener_status()
                self.telegram_result.setStyleSheet("color: #b42318;")
                self.telegram_result.setText(
                    "Listener đang chạy. Hãy dừng listener hiện tại trước khi chạy bản mới."
                )
                return
            values = (
                self.settings.get("regions", {}).get(region.key, {}).get("telegram", {})
            )
            if not values.get("enabled") or not values.get("chat_id"):
                raise TelegramError("Hãy bật Telegram và lưu Bot Token cùng Chat ID trước.")
            if not load_bot_token(region.key):
                raise TelegramError("Không tìm thấy Bot Token trong kho bảo mật.")
            command = (
                [sys.executable, "--supervisor", region.key]
                if getattr(sys, "frozen", False)
                else [
                    sys.executable, "-m", "ats_onebss.gui_main",
                    "--supervisor", region.key,
                ]
            )
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            QTimer.singleShot(1200, self._confirm_telegram_listener_started)
            self.telegram_result.setStyleSheet("color: #607080;")
            self.telegram_result.setText(
                f"Đang khởi động listener phiên bản {__version__}..."
            )
        except (OSError, TelegramError, subprocess.SubprocessError) as error:
            self.telegram_result.setStyleSheet("color: #b42318;")
            self.telegram_result.setText(f"Không khởi động được listener: {error}")

    def _confirm_telegram_listener_started(self) -> None:
        processes = self._refresh_telegram_listener_status()
        current = [item for item in processes if item["version"] == __version__]
        if current:
            self.telegram_result.setStyleSheet("color: #16794b;")
            self.telegram_result.setText(
                f"Listener phiên bản {__version__} đang chạy (PID {current[0]['pid']})."
            )
        else:
            self.telegram_result.setStyleSheet("color: #b42318;")
            self.telegram_result.setText(
                "Chưa xác nhận được listener mới. Kiểm tra log hoặc cấu hình Telegram."
            )

    def _stop_telegram_listener(self) -> None:
        region = self._selected_region()
        if not region or not region.enabled or sys.platform != "darwin":
            return
        processes = self._refresh_telegram_listener_status()
        if not processes:
            return
        answer = QMessageBox.question(
            self,
            "Dừng Telegram listener?",
            "Bot sẽ tạm thời không nhận lệnh từ xa. Bạn có thể chạy lại listener "
            "phiên bản hiện tại ngay trong tab này.",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return
        errors: list[str] = []
        for item in processes:
            try:
                os.kill(int(item["pid"]), signal.SIGTERM)
            except ProcessLookupError:
                continue
            except (OSError, ValueError) as error:
                errors.append(f"PID {item['pid']}: {error}")
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            remaining = remote_supervisor_processes(region.key)
            if not remaining:
                break
            time.sleep(0.2)
        remaining = remote_supervisor_processes(region.key)
        if remaining:
            errors.append(
                "Listener chưa dừng: "
                + ", ".join(f"PID {item['pid']}" for item in remaining)
            )
        self._refresh_telegram_listener_status()
        if errors:
            self.telegram_result.setStyleSheet("color: #b42318;")
            self.telegram_result.setText("; ".join(errors))
        else:
            self.telegram_result.setStyleSheet("color: #16794b;")
            self.telegram_result.setText("Đã dừng Telegram listener.")

    def _ensure_remote_supervisor(self, region: Region) -> None:
        if sys.platform != "darwin" or not region.enabled:
            return
        values = (
            self.settings.get("regions", {})
            .get(region.key, {})
            .get("telegram", {})
        )
        if not values.get("enabled") or not values.get("chat_id"):
            return
        try:
            if not load_bot_token(region.key):
                return
        except TelegramError as error:
            self._append_log(f"Không khởi động được giám sát Telegram: {error}")
            return
        try:
            running = remote_supervisor_processes(region.key)
        except (OSError, subprocess.SubprocessError) as error:
            self._append_log(f"Không kiểm tra được listener Telegram: {error}")
            return
        if running:
            self._refresh_telegram_listener_status()
            versions = ", ".join(
                f"v{item['version']} (PID {item['pid']})" for item in running
            )
            if any(item["version"] != __version__ for item in running):
                self._append_log(
                    f"Listener Telegram cũ vẫn đang chạy: {versions}. Dừng listener "
                    "trong tab Telegram rồi khởi động bản hiện tại."
                )
            return
        command = (
            [sys.executable, "--supervisor", region.key]
            if getattr(sys, "frozen", False)
            else [
                sys.executable, "-m", "ats_onebss.gui_main",
                "--supervisor", region.key,
            ]
        )
        try:
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            self._append_log(
                f"Đang khởi động listener Telegram phiên bản {__version__} ({region.name})."
            )
            QTimer.singleShot(1200, self._confirm_telegram_listener_started)
        except OSError as error:
            self._append_log(f"Không khởi động được giám sát Telegram: {error}")

    def _check_remote_resume_request(self) -> None:
        data_root = user_data_root()
        # Remote updates are accepted only while the assignment worker is idle.
        # Reject explicitly instead of leaving a Telegram command hanging.
        for request_path in sorted(data_root.glob("remote-command-*.json")):
            try:
                request = json.loads(request_path.read_text(encoding="utf-8"))
                region_key = str(request.get("region", ""))
                request_id = str(request.get("request_id", ""))
                action = str(request.get("action", ""))
            except (OSError, ValueError, TypeError):
                request_path.unlink(missing_ok=True)
                continue
            region = next(
                (item for item in self.region_by_index if item.key == region_key), None
            )
            request_path.unlink(missing_ok=True)
            if action != "update" or not request_id:
                continue
            if not region or not region.enabled:
                self._write_remote_result_for_region(
                    region_key, request_id, "Không thể cập nhật: miền chưa được cấu hình."
                )
                continue
            if self.process.state() != QProcess.NotRunning:
                self._write_remote_result_for_region(
                    region_key, request_id,
                    "App đang giao phiếu; hãy dừng và chờ tác vụ kết thúc rồi thử cập nhật lại.",
                )
                continue
            index = self.region_by_index.index(region)
            if self.region_combo.currentIndex() != index:
                self.region_combo.setCurrentIndex(index)
            self._append_log(f"Nhận lệnh cập nhật từ Telegram cho {region.name}.")
            QTimer.singleShot(
                300, lambda rid=request_id: self._check_version_update(rid)
            )
            return

        if self.process.state() != QProcess.NotRunning:
            return
        for request_path in sorted(data_root.glob("remote-resume-*.json")):
            try:
                request = json.loads(request_path.read_text(encoding="utf-8"))
                region_key = str(request.get("region", ""))
            except (OSError, ValueError, TypeError):
                request_path.unlink(missing_ok=True)
                continue
            region = next(
                (item for item in self.region_by_index if item.key == region_key), None
            )
            if not region or not region.enabled:
                request_path.unlink(missing_ok=True)
                continue
            request_path.unlink(missing_ok=True)
            index = self.region_by_index.index(region)
            if self.region_combo.currentIndex() != index:
                self.region_combo.setCurrentIndex(index)
            self._append_log(f"Nhận lệnh /resume từ Telegram cho {region.name}.")
            QTimer.singleShot(300, lambda: self._start("run"))
            return

    def _write_remote_result_for_region(
        self, region_key: str, request_id: str, message: str
    ) -> None:
        path = user_data_root() / f"remote-result-{region_key}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"request_id": request_id, "message": message}, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary.replace(path)

    def _load_onebss_credentials(self, region: Region) -> None:
        self.onebss_credentials_result.clear()
        username = password = ""
        if region.enabled:
            try:
                username, password = load_credentials(region.key)
            except CredentialStoreError as error:
                self._append_log(f"Không đọc được thông tin đăng nhập OneBSS: {error}")
        self.onebss_username.setText(username)
        self.onebss_password.setText(password)
        for widget in (
            self.onebss_username,
            self.onebss_password,
            self.save_onebss_credentials_button,
        ):
            widget.setEnabled(region.enabled)

    def _load_ingest_settings(self, region: Region) -> None:
        values = (
            self.settings.get("regions", {})
            .get(region.key, {})
            .get("ingest_api", {})
        )
        self.ingest_enabled.setChecked(bool(values.get("enabled", False)))
        self.ingest_result.clear()
        token = ""
        if region.enabled:
            try:
                token = load_ingest_api_token(region.key)
            except CredentialStoreError as error:
                self._append_log(f"Không đọc được API Token: {error}")
        self.ingest_token.setText(token)
        for widget in (self.ingest_enabled, self.ingest_token, self.save_ingest_button):
            widget.setEnabled(region.enabled)

    def _persist_ingest_settings(self, show_result: bool) -> None:
        region = self._selected_region()
        if not region or not region.enabled:
            return
        token = self.ingest_token.text().strip()
        enabled = self.ingest_enabled.isChecked()
        if enabled and not token:
            raise CredentialStoreError("Hãy nhập API Token trước khi bật gửi API.")
        if token:
            save_ingest_api_token(region.key, token)
        region_settings = self.settings.setdefault("regions", {}).setdefault(
            region.key, {}
        )
        region_settings["ingest_api"] = {"enabled": enabled}
        self._save_settings()
        if show_result:
            self.ingest_result.setStyleSheet("color: #16794b;")
            self.ingest_result.setText("Đã lưu cấu hình API an toàn cho miền này.")

    def _save_ingest_settings(self) -> None:
        try:
            self._persist_ingest_settings(show_result=True)
        except CredentialStoreError as error:
            self.ingest_result.setStyleSheet("color: #b42318;")
            self.ingest_result.setText(str(error))

    def _save_onebss_credentials(self) -> None:
        region = self._selected_region()
        if not region or not region.enabled:
            return
        try:
            save_credentials(
                region.key,
                self.onebss_username.text(),
                self.onebss_password.text(),
            )
        except CredentialStoreError as error:
            self.onebss_credentials_result.setStyleSheet("color: #b42318;")
            self.onebss_credentials_result.setText(str(error))
            return
        self.onebss_credentials_result.setStyleSheet("color: #16794b;")
        self.onebss_credentials_result.setText("Đã lưu trong kho bảo mật của hệ điều hành.")

    def _persist_telegram_settings(self, show_result: bool) -> None:
        region = self._selected_region()
        if not region or not region.enabled:
            return
        token = self.telegram_token.text().strip()
        chat_id = self.telegram_chat_id.text().strip()
        enabled = self.telegram_enabled.isChecked()
        if enabled and not token:
            raise TelegramError("Hãy nhập Telegram Bot Token.")
        if enabled and not chat_id:
            raise TelegramError("Hãy nhập Telegram Chat ID.")
        if token:
            save_bot_token(region.key, token)
        region_settings = self.settings.setdefault("regions", {}).setdefault(
            region.key, {}
        )
        region_settings["telegram"] = {
            "enabled": enabled,
            "chat_id": chat_id,
        }
        self._save_settings()
        if show_result:
            self.telegram_result.setStyleSheet("color: #16794b;")
            self.telegram_result.setText("Đã lưu cấu hình Telegram.")
        if enabled:
            self._ensure_remote_supervisor(region)

    def _save_telegram_settings(self) -> None:
        try:
            self._persist_telegram_settings(show_result=True)
        except TelegramError as error:
            self.telegram_result.setStyleSheet("color: #b42318;")
            self.telegram_result.setText(str(error))

    def _test_telegram(self) -> None:
        try:
            self._persist_telegram_settings(show_result=False)
        except TelegramError as error:
            self.telegram_result.setStyleSheet("color: #b42318;")
            self.telegram_result.setText(str(error))
            return
        region = self._selected_region()
        if not region:
            return
        token = self.telegram_token.text().strip()
        chat_id = self.telegram_chat_id.text().strip()
        self.test_telegram_button.setEnabled(False)
        self.telegram_result.setStyleSheet("color: #607080;")
        self.telegram_result.setText("Đang gửi tin thử...")

        def send_test() -> None:
            try:
                send_message(
                    token,
                    chat_id,
                    f"✅ ATS OneBSS — {region.name}\nTelegram đã được kết nối thành công.",
                )
            except Exception as error:
                self.telegram_signals.completed.emit(False, str(error))
            else:
                self.telegram_signals.completed.emit(True, "Đã gửi tin thử thành công.")

        threading.Thread(target=send_test, daemon=True).start()

    def _telegram_test_completed(self, success: bool, message: str) -> None:
        region = self._selected_region()
        self.test_telegram_button.setEnabled(
            bool(
                region
                and region.enabled
                and self.process.state() == QProcess.NotRunning
            )
        )
        self.telegram_result.setStyleSheet(
            "color: #16794b;" if success else "color: #b42318;"
        )
        self.telegram_result.setText(message)

    def _finish_login(self) -> None:
        if (
            self.process.state() == QProcess.NotRunning
            or self.process_mode != "login"
        ):
            return
        self.process.write(b"\n")
        self.finish_login_button.setEnabled(False)
        self._append_log("Đang lưu phiên đăng nhập và đóng Chromium...")

    def _stop(self) -> None:
        if self.process.state() == QProcess.NotRunning:
            return
        self.status_label.setText("Đang dừng an toàn...")
        self._append_log("Đang yêu cầu dừng tác vụ...")
        pid = int(self.process.processId())
        try:
            if os.name == "nt":
                self.process.terminate()
            else:
                os.kill(pid, signal.SIGINT)
        except (OSError, ProcessLookupError):
            self.process.terminate()
        QTimer.singleShot(5000, self._force_stop_if_needed)

    def _force_stop_if_needed(self) -> None:
        if self.process.state() != QProcess.NotRunning:
            self._append_log(
                "Tác vụ chưa dừng sau 5 giây; đang kết thúc tiến trình."
            )
            self.process.kill()

    def _process_finished(
        self, return_code: int, _exit_status: QProcess.ExitStatus
    ) -> None:
        mode = self.process_mode
        auto_start = bool(
            mode == "login"
            and return_code == 0
            and self._login_ready_to_auto_start
            and not self.closing_after_stop
        )
        self._read_process_output()
        self._consume_worker_output(
            self._output_decoder.decode(b"", final=True), final=True
        )
        self._stop_caffeinate()
        if return_code == 0 or (mode == "run" and return_code in {-2, 130}):
            self.status_label.setText("Đã dừng")
            self._append_log("Tác vụ đã kết thúc.")
        else:
            self.status_label.setText("Đã dừng do lỗi")
            self._append_log(f"Tác vụ kết thúc với mã lỗi {return_code}.")
        self.process_mode = ""
        self._login_ready_to_auto_start = False
        if self.worker_state_path:
            if auto_start:
                self.worker_state_path.write_text(
                    json.dumps({"starting": True}), encoding="utf-8"
                )
            else:
                self.worker_state_path.unlink(missing_ok=True)
                self.worker_state_path = None
        self._set_process_controls(False)
        if auto_start:
            self._append_log("Phiên đã lưu; tự động bắt đầu giao phiếu...")
            QTimer.singleShot(250, lambda: self._start("run"))
        if self.closing_after_stop:
            QApplication.instance().quit()

    def _process_error(self, _error: QProcess.ProcessError) -> None:
        if self.process.state() == QProcess.NotRunning and self.process_mode:
            self._append_log(f"Lỗi tiến trình: {self.process.errorString()}")

    def _stop_caffeinate(self) -> None:
        if self.caffeinate_process and self.caffeinate_process.poll() is None:
            self.caffeinate_process.terminate()
        self.caffeinate_process = None

    def _set_process_controls(self, running: bool) -> None:
        region = self._selected_region()
        enabled_region = bool(region and region.enabled)
        idle = not running and not self._update_busy
        self.login_button.setEnabled(enabled_region and idle)
        self.plan_button.setEnabled(enabled_region and idle)
        self.start_button.setEnabled(enabled_region and idle)
        self.stop_button.setEnabled(running)
        self.read_unassigned_button.setEnabled(
            running
            and self.process_mode == "run"
            and bool(self.database_path)
            and not self._update_busy
        )
        self.finish_login_button.setEnabled(
            running and self.process_mode == "login"
        )
        self.region_combo.setEnabled(idle)
        self.member_list.setEnabled(idle)
        self.allow_outside_working_hours.setEnabled(enabled_region and idle)
        self.attendance_calendar_button.setEnabled(
            enabled_region and idle and self.attendance_calendar_path is not None
        )
        self.member_target_ratios_button.setEnabled(enabled_region and idle)
        self.cycle_minutes.setEnabled(enabled_region and idle)
        self.update_rules_button.setEnabled(enabled_region and idle)
        self.sheets_settings_button.setEnabled(enabled_region and idle)
        self.update_version_button.setEnabled(
            enabled_region
            and bool(region.update_repository)
            and idle
        )
        for widget in (
            self.telegram_enabled,
            self.telegram_token,
            self.telegram_chat_id,
            self.save_telegram_button,
            self.test_telegram_button,
        ):
            widget.setEnabled(enabled_region and idle)
        for widget in (
            self.onebss_username,
            self.onebss_password,
            self.save_onebss_credentials_button,
        ):
            widget.setEnabled(enabled_region and idle)
        for widget in (self.ingest_enabled, self.ingest_token, self.save_ingest_button):
            widget.setEnabled(enabled_region and idle)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.process.state() != QProcess.NotRunning:
            answer = QMessageBox.question(
                self,
                "Dừng ATS OneBSS?",
                "Chương trình đang giao phiếu. Dừng an toàn và đóng ứng dụng?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                event.ignore()
                return
            self.closing_after_stop = True
            self._stop()
            event.ignore()
            return
        self._save_settings()
        self._stop_caffeinate()
        event.accept()


def run_gui(resume_region: str | None = None) -> None:
    application = QApplication(sys.argv)
    application.setApplicationName(APP_NAME)
    application.setOrganizationName("CNTTDVS")
    logo_path = resource_root() / "assets" / "vinaphone-logo.png"
    if logo_path.exists():
        application.setWindowIcon(QIcon(str(logo_path)))
    # Prevent two GUI instances from competing for the same Chromium profile.
    lock_path = user_data_root() / "ats-onebss-gui.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    gui_lock = QLockFile(str(lock_path))
    gui_lock.setStaleLockTime(0)
    if not gui_lock.tryLock(100):
        QMessageBox.warning(
            None,
            "ATS OneBSS đang chạy",
            "Ứng dụng ATS OneBSS đã mở. Hãy sử dụng cửa sổ hiện tại để đăng nhập.",
        )
        raise SystemExit(1)
    application._ats_onebss_gui_lock = gui_lock
    try:
        window = ATSOneBSSWindow(prepare_runtime_root())
    except RegionError as error:
        QMessageBox.critical(None, "Không đọc được cấu hình miền", str(error))
        raise SystemExit(2) from error
    window.show()
    if resume_region:
        index = next(
            (
                i for i, region in enumerate(window.region_by_index)
                if region.key == resume_region
            ),
            None,
        )
        if index is not None and window.region_by_index[index].enabled:
            window.region_combo.setCurrentIndex(index)
            window._append_log(
                f"Đang khởi động giao phiếu từ lệnh Telegram /resume cho {window.region_by_index[index].name}."
            )
            QTimer.singleShot(700, lambda: window._start("run"))
    raise SystemExit(application.exec())
