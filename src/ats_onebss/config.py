from __future__ import annotations

import tomllib
import os
import socket
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class Config:
    root: Path
    onebss_url: str
    browser_profile: Path
    headless: bool
    browser_channel: str
    task: str
    batch_size: int
    read_batch_size: int | None
    read_batch_threshold: int | None
    attendance_calendar_file: Path | None
    attendance_sheet_name: str
    timeout_ms: int
    rules_file: Path
    project_rules_file: Path | None
    use_backup_members: bool
    member_target_ratios: dict[str, Decimal]
    sheet_url: str
    sheet_name: str
    sheet_name_template: str
    sheet_data_start_row: int
    sheet_columns: tuple[str, ...]
    database: Path
    preview_csv: Path
    timezone: str
    poll_interval_minutes: int
    error_retry_seconds: int
    allow_outside_working_hours: bool
    dashboard_enabled: bool
    dashboard_url: str
    dashboard_service_key: str
    dashboard_worker_id: str
    dashboard_command_poll_seconds: int
    excluded_members: tuple[str, ...]
    sheet_write_method: str = "clipboard"
    sheet_credentials_file: Path | None = None


def load_config(path: str | Path) -> Config:
    config_path = Path(path).resolve()
    root = config_path.parent
    with config_path.open("rb") as handle:
        data = tomllib.load(handle)
    onebss = data["onebss"]
    rules = data["rules"]
    sheet = data["google_sheet"]
    sheet_write_method = sheet.get("write_method", "clipboard")
    if sheet_write_method not in ("clipboard", "api"):
        raise ValueError("google_sheet.write_method phải là clipboard hoặc api.")
    runtime = data["runtime"]
    dashboard = data.get("dashboard", {})
    balance = data.get("balance", {})
    configured_sheet_columns = list(sheet.get("columns", [
        "transaction_id", "subscriber_id", "service", "assignee",
        "subscriber_name", "contract_type", "labor_address",
        "labor_province", "project_name", "reassignment", "count_status",
    ]))
    # Older Application Support configs are user-owned and are not overwritten
    # by app updates. Add the K-column field at load time without resetting the
    # user's other settings.
    if "reassignment" not in configured_sheet_columns:
        insert_at = (
            configured_sheet_columns.index("project_name") + 1
            if "project_name" in configured_sheet_columns
            else len(configured_sheet_columns)
        )
        configured_sheet_columns.insert(insert_at, "reassignment")
    # Column L is user-owned status metadata. Older installed configs are
    # migrated in memory, preserving every other setting and column order.
    if "count_status" not in configured_sheet_columns:
        insert_at = configured_sheet_columns.index("reassignment") + 1
        configured_sheet_columns.insert(insert_at, "count_status")
    sheet_columns = tuple(configured_sheet_columns)
    required_sheet_columns = (
        "transaction_id", "subscriber_id", "service", "assignee",
    )
    if sheet_columns[:4] != required_sheet_columns:
        raise ValueError(
            "google_sheet.columns phải bắt đầu bằng transaction_id, "
            "subscriber_id, service, assignee"
        )
    member_target_ratios = {
        str(name).strip(): Decimal(str(value))
        for name, value in balance.get("member_target_ratios", {}).items()
    }
    if any(not name or ratio <= 0 for name, ratio in member_target_ratios.items()):
        raise ValueError("balance.member_target_ratios phải có tên và hệ số lớn hơn 0")
    def resolve(value: str) -> Path:
        candidate = root / value
        if candidate.exists():
            return candidate.resolve()
        # Windows filesystems may normalize decomposed Unicode filenames to
        # NFC when checking out the repository. Resolve configured resource
        # names by their canonical Unicode form as a portable fallback.
        wanted_name = unicodedata.normalize("NFC", candidate.name)
        try:
            match = next(
                item for item in candidate.parent.iterdir()
                if unicodedata.normalize("NFC", item.name) == wanted_name
            )
        except (FileNotFoundError, StopIteration):
            return candidate.resolve()
        return match.resolve()
    project_rules_value = rules.get("projects_file", "project_rules.toml")
    attendance = data.get("attendance", {})
    read_batch_size = onebss.get("read_batch_size")
    read_batch_threshold = onebss.get("read_batch_threshold")
    is_north_workbook = (
        "1giulYOsX2gjqmgrLqk9fyiOePNhMe-lJ6IIm8cBDBZI" in sheet["url"]
    )
    if is_north_workbook:
        # Existing Miền Bắc installs keep their Application Support config
        # between updates. Apply the new 10-ticket window and cap old larger
        # dispatch settings in memory, without replacing user config files.
        read_batch_size = 10
        if read_batch_threshold is None:
            read_batch_threshold = 19
    configured_batch_size = max(1, int(onebss.get("batch_size", 20)))
    if is_north_workbook:
        configured_batch_size = min(10, configured_batch_size)
    return Config(
        root=root,
        onebss_url=onebss["url"],
        browser_profile=resolve(onebss.get("browser_profile", ".browser-profile")),
        headless=bool(onebss.get("headless", False)),
        browser_channel=onebss.get("browser_channel", "chrome"),
        task=onebss.get("task", "Kiểm tra và xử lý"),
        batch_size=configured_batch_size,
        read_batch_size=(
            max(1, int(read_batch_size)) if read_batch_size is not None else None
        ),
        read_batch_threshold=(
            max(0, int(read_batch_threshold))
            if read_batch_threshold is not None else None
        ),
        attendance_calendar_file=resolve(
            str(attendance.get("file", "attendance_calendar.json"))
        ),
        attendance_sheet_name=str(attendance.get("sheet_name", "Lịch ATS")),
        timeout_ms=int(onebss.get("timeout_ms", 30_000)),
        rules_file=resolve(rules["file"]),
        project_rules_file=(
            resolve(project_rules_value) if project_rules_value else None
        ),
        use_backup_members=bool(rules.get("use_backup_members", False)),
        member_target_ratios=member_target_ratios,
        sheet_url=sheet["url"],
        sheet_name=sheet["sheet_name"],
        sheet_name_template=sheet.get("sheet_name_template", "Tháng {month}/{year}"),
        sheet_data_start_row=int(sheet.get("data_start_row", 9)),
        sheet_columns=sheet_columns,
        database=resolve(runtime.get("database", "ats_onebss.db")),
        preview_csv=resolve(runtime.get("preview_csv", "preview_assignments.csv")),
        timezone=runtime.get("timezone", "Asia/Ho_Chi_Minh"),
        poll_interval_minutes=int(runtime.get("poll_interval_minutes", 15)),
        error_retry_seconds=max(1, int(runtime.get("error_retry_seconds", 3))),
        allow_outside_working_hours=False,
        dashboard_enabled=bool(dashboard.get("enabled", False)),
        dashboard_url=str(dashboard.get("supabase_url", "")).rstrip("/"),
        dashboard_service_key=os.environ.get(
            str(dashboard.get("service_key_env", "ATS_ONEBSS_SUPABASE_SERVICE_KEY")),
            "",
        ).strip(),
        dashboard_worker_id=str(
            dashboard.get("worker_id", f"{socket.gethostname()}-ats-onebss")
        ),
        dashboard_command_poll_seconds=max(
            2, int(dashboard.get("command_poll_seconds", 5))
        ),
        excluded_members=(),
        sheet_write_method=sheet_write_method,
        sheet_credentials_file=resolve(sheet.get("credentials_file", "google-sheets-token.json")),
    )
