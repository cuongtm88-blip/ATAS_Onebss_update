from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import shutil
import sqlite3
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from .attendance import (
    is_working_day,
    is_working_session,
    load_calendar,
    members_on_leave,
    monthly_availability_ratios,
    working_dates,
)
from .calendar_sync import HEADER as CALENDAR_HEADER, sync_calendar
from .browser import (
    BrowserSession,
    GoogleSheetClient,
    OneBSSClient,
    TicketDetailNotLoadedError,
)
from .config import Config, load_config
from .credentials import load_credentials
from .dashboard import DashboardClient
from .ledger import Ledger
from .models import Assignment, SheetBalance, SheetBalanceError, Ticket
from .planner import plan_assignments
from .regions import RegionError, load_regions
from .rules import (
    RuleError,
    canonical_member_name,
    eligible_members,
    load_project_rules,
    load_rules,
    load_score_member_names,
    match_project_rule,
    match_rule,
    member_group,
    voice_brandname_mode,
)
from .text import normalize, ticket_identity, unaccent
from .telegram import TelegramNotifier, wait_for_otp
from .ingest import IngestApiClient


MONTHLY_TARGET_RATIOS_ENV = "ATS_ONEBSS_MONTHLY_MEMBER_TARGET_RATIOS"


async def notify_telegram_error(
    notifier: TelegramNotifier, context: str, error: BaseException | str
) -> None:
    """Send a best-effort alert without interrupting ticket recovery."""
    if not notifier.enabled:
        return
    try:
        sent = await asyncio.to_thread(notifier.notify_error, context, error)
        if sent:
            print("Đã gửi cảnh báo lỗi qua Telegram.")
    except Exception as telegram_error:
        print(f"Không gửi được cảnh báo Telegram: {telegram_error}")


async def monitor_onebss_session(
    client: OneBSSClient,
    notifier: TelegramNotifier,
    state: dict[str, object],
) -> None:
    """Publish token expiry for the UI and send one alert per expiry event."""
    try:
        expiry = await client.session_expiry_epoch()
    except Exception:
        expiry = None
    previous = state.get("expiry", object())
    if expiry != previous:
        print(
            "ATS_ONEBSS_SESSION_EXPIRY="
            + (str(expiry) if expiry is not None else "unknown"),
            flush=True,
        )
        state["expiry"] = expiry

    if expiry is not None:
        state["logged_out_checks"] = 0
        now = int(datetime.now().timestamp())
        if 0 < expiry - now <= 15 * 60 and state.get("warned_expiry") != expiry:
            state["warned_expiry"] = expiry
            if notifier.enabled:
                try:
                    await asyncio.to_thread(notifier.notify_session_expiring, expiry)
                    print("Đã gửi cảnh báo phiên OneBSS sắp hết hạn qua Telegram.")
                except Exception as error:
                    print(f"Không gửi được cảnh báo sắp hết phiên: {error}")
        if expiry <= now and state.get("expired_expiry") != expiry:
            state["expired_expiry"] = expiry
            print("ATS_ONEBSS_SESSION_STATE=expired", flush=True)
            if notifier.enabled:
                try:
                    await asyncio.to_thread(notifier.notify_session_expired, expiry)
                    print("Đã gửi cảnh báo phiên OneBSS hết hạn qua Telegram.")
                except Exception as error:
                    print(f"Không gửi được cảnh báo hết phiên: {error}")
        return

    logged_in = await client.session_is_logged_in()
    if logged_in:
        state["logged_out_checks"] = 0
        return
    state["logged_out_checks"] = int(state.get("logged_out_checks", 0)) + 1
    if state["logged_out_checks"] < 2 or state.get("expired_without_token"):
        return
    state["expired_without_token"] = True
    print("ATS_ONEBSS_SESSION_STATE=expired", flush=True)
    if notifier.enabled:
        try:
            await asyncio.to_thread(notifier.notify_session_expired, None)
            print("Đã gửi cảnh báo phiên OneBSS bị ngắt qua Telegram.")
        except Exception as error:
            print(f"Không gửi được cảnh báo hết phiên: {error}")


def _unique_tickets(tickets: list[Ticket]) -> list[Ticket]:
    """Keep one visible row per transaction/subscriber pair in each batch."""
    result: list[Ticket] = []
    seen: set[str] = set()
    for ticket in tickets:
        if ticket.key in seen:
            continue
        seen.add(ticket.key)
        result.append(ticket)
    return result


def _ticket_counts(tickets: list[Ticket]) -> dict[str, int]:
    """Count visible occurrences, including identical OneBSS rows."""
    return dict(Counter(ticket.key for ticket in tickets))


def _release_completed_occurrences(
    processed: set[str], before: dict[str, int], after: dict[str, int]
) -> None:
    """Allow the next duplicate only after OneBSS removed the saved row."""
    for key, previous_count in before.items():
        if after.get(key, 0) < previous_count:
            processed.discard(key)


def write_preview(path: Path, assignments: list[Assignment]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow([
            "Mã giao dịch", "Mã thuê bao", "Dịch vụ OneBSS", "Dịch vụ Google Sheet", "Người nhận",
            "Điểm phiếu", "Điểm/người", "Dòng quy tắc",
            "Trạng thái Google Sheet", "Dự án", "Tên thuê bao", "Tên KH",
            "Địa chỉ LĐ", "Địa chỉ KN", "Tỉnh LĐ",
        ])
        for item in assignments:
            writer.writerow([
                item.ticket.transaction_id,
                item.ticket.subscriber_id,
                item.ticket.service_type or item.ticket.service,
                item.sheet_service or item.ticket.service_type or item.ticket.service,
                ", ".join(item.assignees),
                item.points,
                item.points_per_person,
                item.rule_row,
                (
                    "Theo quy tắc - không ghi Google Sheet"
                    if not item.write_to_sheet
                    else "Đã có - ghi dòng mới, đánh dấu Giao lại"
                    if item.sheet_reassignment
                    else "Đã có - ghi dòng mới, không đánh dấu Giao lại"
                    if item.sheet_existing
                    else "Phiếu mới - sẽ ghi"
                ),
                item.project_name,
                item.ticket.subscriber_name,
                item.ticket.customer_name,
                item.ticket.labor_address,
                item.ticket.connection_address,
                item.ticket.labor_province,
            ])


def write_skipped(path: Path, skipped: list[tuple[object, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow([
            "Mã giao dịch", "Mã thuê bao", "Dịch vụ", "Loại HĐ",
            "Tên thuê bao", "Tên KH", "Địa chỉ LĐ", "Địa chỉ KN", "Tỉnh LĐ",
            "Lý do",
        ])
        for ticket, reason in skipped:
            writer.writerow([
                ticket.transaction_id,
                ticket.subscriber_id,
                ticket.service_type or ticket.service,
                ticket.contract_type,
                ticket.subscriber_name,
                ticket.customer_name,
                ticket.labor_address,
                ticket.connection_address,
                ticket.labor_province,
                reason,
            ])


async def collect_plan(
    config: Config, client: OneBSSClient, ledger: Ledger, refresh: bool = True,
    completed_keys: set[str] | None = None,
    sheet_assignees: dict[str, tuple[str, ...]] | None = None,
    balance_scores: dict | None = None,
    ticket_snapshot: list[Ticket] | None = None,
    visible_snapshot: list[Ticket] | None = None,
) -> tuple[list[Assignment], list[tuple[object, str]], dict[str, int]]:
    rules = load_rules(config.rules_file)
    project_rules = load_project_rules(config.project_rules_file)
    excluded_members = tuple(
        canonical_member_name(rules, name)
        for name in getattr(config, "excluded_members", ())
    )
    excluded = {normalize(name) for name in excluded_members}
    tickets = (
        ticket_snapshot
        if ticket_snapshot is not None
        else await client.visible_tickets(refresh=refresh)
    )
    visible_counts = _ticket_counts(
        visible_snapshot if visible_snapshot is not None else tickets
    )
    # OneBSS can show multiple identical rows. Selecting them by the same
    # transaction/subscriber locator makes Syncfusion select a different count
    # than the planned batch. Process one occurrence per refresh; if OneBSS
    # removes it successfully, the next identical occurrence is handled in
    # this same automatic cycle.
    tickets = _unique_tickets(tickets)
    pending_projects = ledger.pending_project_routes()
    tickets = [
        replace(
            ticket,
            customer_name=(
                ticket.customer_name
                or pending_projects.get(ticket.key, {}).get("customer_name", "")
            ),
            subscriber_name=(
                ticket.subscriber_name
                or pending_projects.get(ticket.key, {}).get("subscriber_name", "")
            ),
            labor_address=(
                ticket.labor_address
                or pending_projects.get(ticket.key, {}).get("labor_address", "")
            ),
            labor_province=(
                ticket.labor_province
                or pending_projects.get(ticket.key, {}).get("labor_province", "")
            ),
        )
        for ticket in tickets
    ]
    tickets = await client.enrich_ticket_details(tickets, project_rules, rules)
    valid = []
    skipped: list[tuple[object, str]] = []
    manual_assignees: dict[str, str] = {}
    sheet_assignees = sheet_assignees or {}
    configured_names = {
        normalize(member.name): member.name
        for rule in rules for member in rule.members
    }
    for project in project_rules:
        for name in (
            project.fixed_assignee, *project.fixed_assignees,
            *(name for route in project.routes for name in route.candidate_assignees),
        ):
            if name:
                configured_names.setdefault(normalize(name), name)
    configured_unaccented: dict[str, list[str]] = {}
    for name in configured_names.values():
        configured_unaccented.setdefault(unaccent(name), []).append(name)
    pending_overrides = ledger.manual_overrides()
    customer_rules = any(
        "customer_name" in project.match_fields for project in project_rules
    )
    for ticket in tickets:
        try:
            requested_assignee = pending_overrides.get(ticket.key)
            if requested_assignee:
                canonical_assignee = configured_names.get(normalize(requested_assignee))
                if canonical_assignee is None:
                    matches = configured_unaccented.get(unaccent(requested_assignee), [])
                    canonical_assignee = matches[0] if len(matches) == 1 else None
                if canonical_assignee is None:
                    raise RuleError(
                        f"Người được chỉ định ({requested_assignee}) không còn trong cấu hình nhân sự"
                    )
                manual_assignees[ticket.key] = canonical_assignee
                valid.append(ticket)
                continue
            # Validate the current VIP state before relying on a historical
            # Google Sheet assignee. When the VIP condition makes match_rule
            # return no match, history used to admit the ticket here; the
            # planner then raised on the empty VIP value and failed the cycle.
            if normalize(ticket.service_type or ticket.service) == normalize(
                "Voice Brandname"
            ):
                vip_status = unaccent(ticket.vip_status)
                if "giam sat" not in vip_status and "xu ly" not in vip_status:
                    raise RuleError(
                        "Voice Brandname không xác định được VIP xử lý "
                        f"(giá trị hiện tại: {ticket.vip_status!r})"
                    )
            if customer_rules and not ticket.customer_name:
                raise RuleError(
                    "Không đọc được Tên KH để kiểm tra phiếu dự án; "
                    "giữ phiếu chưa giao và sẽ thử đọc lại ở chu kỳ sau."
                )
            prior_assignees = sheet_assignees.get(
                ticket_identity(ticket.transaction_id, ticket.subscriber_id)
            )
            try:
                current_rule = match_rule(rules, ticket)
            except RuleError:
                current_rule = None
            if current_rule is not None and not current_rule.write_to_sheet:
                # Ignore historical rows written before this policy was
                # implemented; this service follows Excel, not Sheet history.
                prior_assignees = None
            if prior_assignees:
                try:
                    rule = match_rule(rules, ticket)
                except RuleError:
                    # Historical services may no longer exist in the current
                    # Excel file, but their Sheet assignee remains authoritative.
                    for assignee in prior_assignees:
                        canonical = canonical_member_name(rules, assignee)
                        if normalize(canonical) in excluded:
                            raise RuleError(
                                f"Người nhận theo Google Sheet ({canonical}) "
                                "đang nghỉ phép"
                            )
                        member_group(rules, canonical)
                else:
                    voice_mode = voice_brandname_mode(rule, ticket)
                    previous_assignee_is_supervision = any(
                        normalize(canonical_member_name(rules, assignee))
                        == normalize("Lê Đức Tuấn")
                        for assignee in prior_assignees
                    )
                    if voice_mode == "giam_sat" or (
                        voice_mode == "xu_ly"
                        and previous_assignee_is_supervision
                    ):
                        # Validate the current VIP route when it differs from
                        # the historical owner. A supervision owner cannot be
                        # used to validate the Xu ly team's eligibility.
                        eligible_members(
                            rule, ticket, config.use_backup_members,
                            excluded_members,
                        )
                    else:
                        for assignee in prior_assignees:
                            canonical = canonical_member_name(rules, assignee)
                            if normalize(canonical) in excluded:
                                raise RuleError(
                                    f"Người nhận theo Google Sheet ({canonical}) "
                                    "đang nghỉ phép"
                                )
                            member_group(rules, canonical, rule)
            else:
                rule = match_rule(rules, ticket)
                voice_mode = voice_brandname_mode(rule, ticket)
                if voice_mode or not rule.write_to_sheet:
                    eligible_members(
                        rule, ticket, config.use_backup_members,
                        excluded_members,
                    )
                else:
                    project = match_project_rule(
                        project_rules, ticket, rule.service_group
                    )
                    if project:
                        available = [
                            name for name in project.assignees
                            if normalize(name) not in excluded
                        ]
                        if not available:
                            unavailable = [
                                name for name in project.assignees
                                if normalize(name) in excluded
                            ]
                            if project.is_project:
                                ledger.remember_pending_project(
                                    ticket, project.project_name, project.assignee
                                )
                            route_label = (
                                f"Dự án {project.project_name}"
                                if project.is_project
                                else f"Quy tắc {project.rule_name}"
                            )
                            raise RuleError(
                                f"{route_label}: nhân sự phụ trách không khả dụng "
                                f"(đang nghỉ phép hoặc tạm nghỉ): "
                                f"{', '.join(unavailable) or 'chưa xác định'}"
                            )
                        if not project.allow_assignee_outside_group:
                            for assignee in available:
                                member_group(rules, assignee, rule)
                    else:
                        eligible_members(
                            rule, ticket, config.use_backup_members,
                            excluded_members,
                        )
            valid.append(ticket)
        except RuleError as error:
            skipped.append((ticket, str(error)))
    now = datetime.now(ZoneInfo(config.timezone))
    cohort_conflicts: dict[str, str] = {}
    monthly_service_assignments = {
        service: dict(owners)
        for service, owners in ledger.service_assignments(
            now.year,
            now.month,
        ).items()
    }
    for service, owners in getattr(sheet_assignees, "service_assignments", {}).items():
        monthly_service_assignments[service] = dict(owners)
    planner_skips: dict[str, str] = {}
    assignments = plan_assignments(
        valid,
        rules,
        balance_scores if balance_scores is not None else ledger.scores(now.year, now.month),
        completed_keys or set(),
        config.use_backup_members,
        project_rules,
        sheet_assignees,
        getattr(sheet_assignees, "current_keys", None),
        config.member_target_ratios,
        excluded_members,
        ledger.cohort_assignees(),
        cohort_conflicts,
        manual_assignees,
        monthly_service_assignments,
        planner_skips,
        config.batch_size if isinstance(balance_scores, SheetBalance) else 1,
        project_rotation_owners=getattr(ledger, "project_rotation_owners", dict)(),
    )
    skipped.extend(
        (ticket, reason)
        for ticket in valid
        if (reason := planner_skips.get(ticket.key))
    )
    for ticket in valid:
        pinned = cohort_conflicts.get(ticket.key)
        if pinned:
            skipped.append((
                ticket,
                f"Phiếu cùng Tên KH, Địa chỉ LĐ và dịch vụ đang được giao cho "
                f"{pinned}, nhưng nhân sự này không thuộc nhóm đủ điều kiện "
                "của quy tắc phiếu hiện tại.",
            ))
    return assignments, skipped, visible_counts


async def command_login(config: Config) -> None:
    async with BrowserSession(config) as session:
        onebss = OneBSSClient(session)
        sheet = GoogleSheetClient(session)
        await sheet.open()
        await onebss.open()
        if not await onebss.session_is_logged_in():
            region_key = os.environ.get("ATS_ONEBSS_REGION_KEY", "north")
            username, password = load_credentials(region_key)
            telegram = TelegramNotifier.from_environment()
            if username and password and telegram.enabled:
                await authenticate_with_retries(
                    onebss, username, password, telegram
                )
            else:
                await onebss.wait_until_logged_in()
        expiry = await onebss.session_expiry_epoch()
        print(
            "ATS_ONEBSS_SESSION_EXPIRY="
            + (str(expiry) if expiry is not None else "unknown"),
            flush=True,
        )
        print("ATS_ONEBSS_LOGIN_READY=1", flush=True)
        await asyncio.to_thread(
            input,
            "Đã nhận diện OneBSS và Google Sheets. Nhấn Enter để lưu phiên và đóng Chromium: ",
        )


def attendance_adjusted_config(config: Config) -> Config:
    """Apply monthly relative targets, leave availability, and exclusions."""
    now = datetime.now(ZoneInfo(config.timezone))
    targets = dict(config.member_target_ratios)
    raw_monthly = os.environ.get(MONTHLY_TARGET_RATIOS_ENV, "")
    if raw_monthly:
        try:
            monthly = json.loads(raw_monthly)
        except (TypeError, json.JSONDecodeError):
            monthly = None
            print("Không đọc được hệ số mục tiêu theo tháng; dùng hệ số trong config.toml.")
        month_key = now.strftime("%Y-%m")
        month_values = monthly.get(month_key, {}) if isinstance(monthly, dict) else {}
        if isinstance(month_values, dict):
            applied = []
            for name, value in month_values.items():
                try:
                    ratio = Decimal(str(value))
                    if not ratio.is_finite() or ratio <= 0:
                        raise ValueError
                except (ArithmeticError, TypeError, ValueError):
                    print(f"Bỏ qua hệ số mục tiêu không hợp lệ của {name}: {value!r}.")
                    continue
                targets[str(name)] = ratio
                if ratio != Decimal(1):
                    applied.append(f"{name} x{ratio:.2f}")
            if applied:
                print(
                    f"Hệ số tải mục tiêu tương đối tháng {now.month}/{now.year}: "
                    + ", ".join(applied) + "."
                )

    if config.attendance_calendar_file is None:
        return replace(config, member_target_ratios=targets)

    calendar = load_calendar(config.attendance_calendar_file)
    rules = load_rules(config.rules_file)
    members = tuple(dict.fromkeys(member.name for rule in rules for member in rule.members))
    availability = monthly_availability_ratios(
        calendar, members, now.year, now.month, now.date(),
    )
    for name, ratio in availability.items():
        targets[name] = targets.get(name, Decimal(1)) * ratio
    current_leave = members_on_leave(calendar, now)
    excluded = tuple(dict.fromkeys((*config.excluded_members, *current_leave)))
    month_workdays = len(working_dates(now.year, now.month, calendar))
    reduced = [
        f"{name} {availability[name] * 100:.1f}%"
        for name in members if availability[name] < 1
    ]
    print(
        f"Lịch công Miền Bắc tháng {now.month}/{now.year}: {month_workdays} "
        "ngày làm việc; ca sáng 08:00–12:00, ca chiều 13:00–17:00."
    )
    if reduced:
        print("Mục tiêu điểm theo ngày công: " + ", ".join(reduced) + ".")
    if current_leave:
        print("Đang nghỉ theo lịch: " + ", ".join(current_leave) + ".")
    return replace(config, member_target_ratios=targets, excluded_members=excluded)


async def sync_attendance_calendar(config: Config, sheet: GoogleSheetClient) -> None:
    if config.attendance_calendar_file is None:
        return
    sheet_name = config.attendance_sheet_name
    rows = await sheet.export_rows(sheet_name)
    legacy_header = CALENDAR_HEADER[:-1]
    if not rows or rows[0][:len(legacy_header)] != legacy_header or (
        len(rows[0]) >= len(CALENDAR_HEADER)
        and rows[0][len(CALENDAR_HEADER) - 1] not in {"", CALENDAR_HEADER[-1]}
    ):
        raise RuntimeError(
            f"Tab Google Sheet '{sheet_name}' chưa có cấu trúc lịch ATS hợp lệ."
        )
    baseline = config.attendance_calendar_file.with_name(
        config.attendance_calendar_file.stem + ".synced.json"
    )
    await sync_calendar(
        config.attendance_calendar_file,
        baseline,
        rows[1:],
        lambda events: sheet.append_calendar_events(events, sheet_name),
    )


def _is_browser_target_crash(error: Exception) -> bool:
    message = str(error).casefold()
    return (
        "target crashed" in message
        or "target page, context or browser has been closed" in message
    )


async def command_plan(config: Config) -> None:
    ledger = Ledger(config.database)
    async with BrowserSession(config) as session:
        onebss = OneBSSClient(session)
        sheet = GoogleSheetClient(session)
        await sheet.open()
        await sync_attendance_calendar(config, sheet)
        config = attendance_adjusted_config(config)
        await onebss.open()
        await onebss.wait_until_logged_in()
        sheet_assignees, balance_scores = await load_sheet_source(
            config, sheet, ledger
        )
        assignments, skipped, _visible_keys = await collect_plan(
            config, onebss, ledger,
            sheet_assignees=sheet_assignees,
            balance_scores=balance_scores,
        )
        write_preview(config.preview_csv, assignments)
        write_skipped(config.preview_csv.with_name("preview_skipped.csv"), skipped)
        print(f"Đã lập kế hoạch {len(assignments)} phiếu: {config.preview_csv}")
        if skipped:
            print(f"Bỏ qua {len(skipped)} phiếu thiếu quy tắc: {config.preview_csv.with_name('preview_skipped.csv')}")


def _api_enabled_services(config: Config) -> set[str]:
    api_flags_by_service: dict[str, list[bool]] = {}
    for rule in load_rules(config.rules_file):
        service_name = normalize(rule.sheet_service or rule.service)
        api_flags_by_service.setdefault(service_name, []).append(rule.send_to_api)
    return {
        service for service, flags in api_flags_by_service.items()
        if flags and all(flags)
    }


def _service_api_enabled(config: Config, service: str) -> bool:
    return normalize(service) in _api_enabled_services(config)


async def sync_ingest_pending(config: Config, ledger: Ledger) -> int:
    """Send confirmed assignment or reassignment updates through the API outbox."""
    ingest = IngestApiClient.from_environment()
    pending_api_rows = ledger.pending_ingest_rows()
    if not pending_api_rows:
        return 0
    # Rule row numbers are unstable in Group DV workbooks. Revalidate API
    # opt-in against the stable service name stored with the assignment.
    api_enabled_services = _api_enabled_services(config)
    ingest_pending = [
        row for row in pending_api_rows
        if normalize(row["service"]) in api_enabled_services
    ]
    disabled_api_count = len(pending_api_rows) - len(ingest_pending)
    if disabled_api_count:
        ledger.mark_ingest_keys({
            row["ticket_key"] for row in pending_api_rows
            if normalize(row["service"]) not in api_enabled_services
        })
        print(
            f"Bỏ qua {disabled_api_count} phiếu chờ API vì cột Gửi API trong Excel "
            "đang để trống/Không; đã đóng các dòng này trong hàng đợi API."
        )
    if ingest.enabled and ingest_pending:
        try:
            result = await ingest.push_pending(ingest_pending)
            invalid_indices = {
                item.get("index") for item in result.get("invalid", [])
                if isinstance(item, dict)
            }
            valid_keys = {
                row["ticket_key"] for index, row in enumerate(ingest_pending)
                if index not in invalid_indices
            }
            ledger.mark_ingest_keys(valid_keys)
            if valid_keys:
                print(f"Đã đồng bộ {len(valid_keys)} phiếu lên API nhận phiếu.")
            for item in result.get("invalid", []):
                if isinstance(item, dict):
                    print(
                        "API chưa nhận dòng "
                        f"{item.get('index', '?')}: {item.get('reason', 'không hợp lệ')}"
                    )
        except Exception as error:
            # API is an independent sink; keep its durable outbox for retry and
            # do not turn a successful OneBSS/Sheet assignment into a failure.
            print(f"Chưa đồng bộ được API nhận phiếu; sẽ thử lại: {error}")
    elif ingest_pending:
        print("API nhận phiếu chưa bật hoặc chưa có token; giữ cập nhật trong hàng đợi.")
    return len(ingest_pending)


async def sync_pending(
    config: Config, sheet: GoogleSheetClient, ledger: Ledger,
    dashboard: DashboardClient,
) -> None:
    await sync_ingest_pending(config, ledger)

    pending = ledger.pending_sheet_rows()
    if pending:
        await sheet.append_records(pending)
        ledger.mark_sheet_keys({row["ticket_key"] for row in pending})
        print(f"Đã đồng bộ {len(pending)} dòng còn thiếu lên Google Sheet.")
    dashboard_pending = ledger.pending_dashboard_rows()
    if dashboard.enabled and dashboard_pending:
        try:
            await dashboard.upsert_assignments(dashboard_pending)
            ledger.mark_dashboard_keys({row["ledger_key"] for row in dashboard_pending})
            print(f"Đã đồng bộ {len(dashboard_pending)} dòng lên Dashboard Giao phiếu.")
        except Exception as error:
            print(
                "Chưa đồng bộ được Dashboard; dữ liệu đã được giữ trong hàng "
                f"đợi cục bộ: {error}"
            )


async def load_sheet_source(
    config: Config, sheet: GoogleSheetClient, ledger: Ledger,
) -> tuple[dict[str, tuple[str, ...]], dict]:
    """Load authoritative routing and monthly scores from Google Sheet."""
    assignees, scores = await sheet.assignment_source(
        load_score_member_names(config.rules_file)
    )
    if scores:
        return assignees, scores
    now = datetime.now(ZoneInfo(config.timezone))
    print(
        "Không đọc được hàng Điểm quy đổi trên Google Sheet; "
        "tạm dùng điểm SQLite cho chu kỳ này."
    )
    return assignees, ledger.scores(now.year, now.month)


def _queue_read_window_size(config: Config, tickets: list[Ticket]) -> int | None:
    """Return a read-window size only when the queue passes its threshold."""
    size = getattr(config, "read_batch_size", None)
    threshold = getattr(config, "read_batch_threshold", None)
    if size is None:
        return None
    if threshold is not None and len(_unique_tickets(tickets)) <= threshold:
        return None
    return size


def _merge_ticket_snapshot(
    tickets: list[Ticket], cached: dict[str, Ticket],
) -> list[Ticket]:
    """Keep verified detail fields when OneBSS refreshes its grid snapshot."""
    fields = (
        "service_type", "contract_type", "installation_type", "channel_type",
        "vip_status", "subscriber_name", "customer_name", "notes",
        "labor_address", "connection_address", "connection_reference",
        "labor_province",
    )
    merged: list[Ticket] = []
    for ticket in tickets:
        previous = cached.get(ticket.key)
        if previous is None:
            merged.append(ticket)
            continue
        values = {
            field: getattr(ticket, field) or getattr(previous, field)
            for field in fields
        }
        values["raw"] = {
            **previous.raw,
            **{
                key: value for key, value in ticket.raw.items()
                if str(value).strip()
            },
        }
        merged.append(replace(ticket, **values))
    return merged


def _working_time_block_reason(
    config: Config, calendar: dict, now: datetime
) -> str | None:
    """Return why ticket assignment is blocked by the attendance schedule."""
    if getattr(config, "allow_outside_working_hours", False):
        return None
    if not is_working_day(now.date(), calendar):
        return (
            f"Hôm nay {now:%d/%m/%Y} là ngày nghỉ theo lịch Miền Bắc; "
            "không giao phiếu."
        )
    if not is_working_session(now):
        return (
            f"Ngoài giờ làm việc Miền Bắc ({now:%H:%M}); "
            "không giao phiếu trong thời gian này."
        )
    return None


async def process_available(
    config: Config,
    onebss: OneBSSClient,
    sheet: GoogleSheetClient,
    ledger: Ledger,
    dashboard: DashboardClient,
    processed: set[str],
    sheet_assignees: dict[str, tuple[str, ...]],
    balance_scores: dict,
) -> tuple[int, int]:
    """Process the current queue until no eligible, unprocessed ticket remains."""
    base_excluded = config.excluded_members
    config = attendance_adjusted_config(config)
    cycle_config = config
    if config.attendance_calendar_file is not None:
        calendar = load_calendar(config.attendance_calendar_file)
        now = datetime.now(ZoneInfo(config.timezone))
        block_reason = _working_time_block_reason(config, calendar, now)
        if block_reason:
            print(block_reason)
            return 0, 0
    completed = 0
    snapshot = await onebss.visible_tickets(refresh=False)
    # Reconcile rows held over from an earlier cycle. Do not release them on
    # the initial post-save refresh: OneBSS may still be updating its grid.
    # Only an explicitly rendered empty assignment grid permits another try.
    confirm_empty = getattr(onebss, "confirm_no_assignee", None)
    if confirm_empty and snapshot:
        for ticket in _unique_tickets(snapshot):
            if ticket.key not in processed:
                continue
            try:
                if await confirm_empty(ticket):
                    processed.discard(ticket.key)
                    print(f"OneBSS xác nhận {ticket.key} chưa có người nhận; tiếp tục xét giao lại.")
                else:
                    print(f"{ticket.key} vẫn có người nhận hoặc chưa xác nhận được; giữ để đối soát.")
            except Exception as error:
                print(f"Chưa đối soát được {ticket.key}; giữ phiếu: {error}")
                # The inspection temporarily selects Tất cả. Never continue
                # planning until the unassigned filter is restored, even if
                # cleanup in the inspection itself was interrupted.
                await onebss.ensure_unassigned_filters()
                await onebss.refresh_tickets()
        snapshot = await onebss.visible_tickets(refresh=False)
    remember_unassigned = getattr(ledger, "remember_unassigned", None)
    enriched_ticket_cache: dict[str, Ticket] = {}
    if remember_unassigned:
        remember_unassigned(
            snapshot,
            {
                ticket.key: "Đang chờ đọc chi tiết và đánh giá quy tắc."
                for ticket in snapshot
            },
            preserve_evaluated_reason=True,
        )
    read_size = _queue_read_window_size(config, snapshot or [])
    window_keys: set[str] = set()
    already_read: set[str] = set()
    skipped_all: list[tuple[object, str]] = []
    detail_failures: dict[str, tuple[Ticket, str]] = {}
    window_number = 0
    while True:
        if getattr(ledger, "dispatch_paused", lambda: False)():
            print("Đang tạm dừng giao tự động theo trạng thái đã lưu. Chọn Tiếp tục giao để giao phiếu.")
            return completed, len(skipped_all) + len(detail_failures)
        if config.attendance_calendar_file is not None:
            calendar = load_calendar(config.attendance_calendar_file)
            now = datetime.now(ZoneInfo(config.timezone))
            block_reason = _working_time_block_reason(config, calendar, now)
            if block_reason:
                print(block_reason)
                return completed, 0
            current_leave = members_on_leave(calendar, now)
            config = replace(
                cycle_config,
                excluded_members=tuple(dict.fromkeys((*base_excluded, *current_leave))),
            )
        window_tickets = None
        if read_size is not None:
            assert snapshot is not None
            present_keys = {ticket.key for ticket in snapshot}
            window_keys.intersection_update(present_keys)
            if not window_keys:
                candidates = [
                    ticket for ticket in _unique_tickets(snapshot)
                    if ticket.key not in already_read
                ][:read_size]
                if not candidates:
                    write_skipped(
                        config.preview_csv.with_name("preview_skipped.csv"),
                        [*skipped_all, *detail_failures.values()],
                    )
                    return completed, len(skipped_all) + len(detail_failures)
                window_keys = {ticket.key for ticket in candidates}
                already_read.update(window_keys)
                window_number += 1
                print(
                    f"Bắt đầu đọc lô {window_number}: "
                    f"{len(candidates)} phiếu (tối đa {read_size})."
                )
            window_tickets = [
                ticket for ticket in _unique_tickets(snapshot)
                if ticket.key in window_keys
                and ticket.key not in detail_failures
            ]
        elif snapshot is not None:
            # For queues at or below the threshold, keep the existing full
            # planning path while reusing the snapshot used to count the queue.
            window_tickets = [
                ticket for ticket in snapshot
                if ticket.key not in detail_failures
            ]
        assignments, skipped, visible_counts = await collect_plan(
            config, onebss, ledger, refresh=False, completed_keys=processed,
            sheet_assignees=sheet_assignees,
            balance_scores=balance_scores,
            ticket_snapshot=window_tickets,
            visible_snapshot=snapshot,
        )
        evaluated_tickets = {
            assignment.ticket.key: assignment.ticket for assignment in assignments
        }
        evaluated_tickets.update(
            {ticket.key: ticket for ticket, _reason in skipped}
        )
        enriched_ticket_cache.update(evaluated_tickets)
        if remember_unassigned:
            queue_snapshot = _merge_ticket_snapshot(
                snapshot or [], enriched_ticket_cache
            )
            reasons = {
                ticket.key: reason
                for ticket, reason in [
                    *skipped_all, *skipped, *detail_failures.values()
                ]
            }
            for ticket in queue_snapshot:
                if ticket.key not in reasons:
                    reasons[ticket.key] = (
                        "Đã đánh giá, đang chờ giao."
                        if ticket.key in evaluated_tickets
                        else "Đang chờ đọc chi tiết và đánh giá quy tắc."
                    )
            remember_unassigned(
                queue_snapshot,
                reasons,
            )
        # Permit a new occurrence only after the ticket disappeared from a
        # refreshed snapshot. A still-visible row is not assigned repeatedly.
        processed.intersection_update(visible_counts)
        if config.attendance_calendar_file is not None:
            calendar = load_calendar(config.attendance_calendar_file)
            now = datetime.now(ZoneInfo(config.timezone))
            block_reason = _working_time_block_reason(config, calendar, now)
            if block_reason:
                print(
                    f"Đã đến ngoài giờ làm việc ({now:%H:%M}); "
                    "dừng trước khi giao lô tiếp theo."
                )
                return completed, len(skipped) + len(detail_failures)
            current_leave = members_on_leave(calendar, now)
            live_excluded = tuple(dict.fromkeys((*base_excluded, *current_leave)))
            if set(live_excluded) != set(config.excluded_members):
                config = replace(cycle_config, excluded_members=live_excluded)
                continue
        write_preview(config.preview_csv, assignments)
        if read_size is None:
            write_skipped(
                config.preview_csv.with_name("preview_skipped.csv"),
                [*skipped, *detail_failures.values()],
            )
        elif skipped:
            skipped_all.extend(skipped)
            window_keys.difference_update(ticket.key for ticket, _reason in skipped)
            write_skipped(
                config.preview_csv.with_name("preview_skipped.csv"),
                [*skipped_all, *detail_failures.values()],
            )
        if not assignments:
            blocked = processed.intersection(visible_counts)
            if blocked:
                blocked_rows = sum(visible_counts[key] for key in blocked)
                print(
                    f"OneBSS vẫn hiển thị {blocked_rows} dòng vừa xử lý; "
                    "giữ lại để đối soát, không giao hoặc ghi lại tự động."
                )
                for ticket in snapshot or []:
                    if ticket.key in blocked:
                        detail_failures[ticket.key] = (
                            ticket, "Phiếu vừa xử lý vẫn hiển thị trên OneBSS; cần đối soát trước khi giao lại."
                        )
                if remember_unassigned:
                    remember_unassigned(snapshot or [], {
                        key: reason for key, (_ticket, reason) in detail_failures.items()
                    }, preserve_evaluated_reason=True)
                window_keys.difference_update(blocked)
                if read_size is None:
                    write_skipped(config.preview_csv.with_name("preview_skipped.csv"),
                                  [*skipped, *detail_failures.values()])
                    return completed, len(skipped) + len(detail_failures)
                continue
            if read_size is not None:
                # Ineligible tickets remain visible; move on to the next
                # unexamined window rather than restarting the same queue.
                window_keys.clear()
                write_skipped(
                    config.preview_csv.with_name("preview_skipped.csv"),
                    [*skipped_all, *detail_failures.values()],
                )
                continue
            return completed, len(skipped) + len(detail_failures)
        first_assignment = assignments[0]
        assignees = first_assignment.assignees
        batch = [first_assignment] if first_assignment.rotation_key else [
            item for item in assignments
            if item.assignees == assignees and not item.rotation_key
        ][:config.batch_size]
        current_overrides = ledger.manual_overrides()
        if getattr(ledger, "dispatch_paused", lambda: False)():
            print("Đang tạm dừng giao tự động; chưa thực hiện lô kế tiếp.")
            return completed, len(skipped_all) + len(detail_failures)
        if any(
            (item.manual_override and item.ticket.key not in current_overrides)
            or (
                item.ticket.key in current_overrides
                and (
                    not item.manual_override
                    or len(item.assignees) != 1
                    or normalize(item.assignees[0])
                    != normalize(current_overrides[item.ticket.key])
                )
            )
            for item in batch
        ):
            print("Danh sách chỉ định riêng vừa thay đổi; đang lập lại kế hoạch trước khi giao.")
            continue
        before_counts = {
            item.ticket.key: visible_counts.get(item.ticket.key, 0)
            for item in batch
        }
        batch = [ledger.stage(assignment) for assignment in batch]
        repeated = sum(item.sheet_existing for item in batch)
        marked_repeated = sum(
            item.sheet_reassignment for item in batch if item.sheet_existing
        )
        omitted = sum(not item.write_to_sheet for item in batch)
        notices = []
        if repeated:
            notices.append(
                f"{repeated} phiếu đã có trên Google Sheet, ghi dòng mới "
                f"({marked_repeated} dòng đánh dấu Giao lại ở cột K)"
            )
        if omitted:
            notices.append(f"{omitted} phiếu theo quy tắc không ghi Google Sheet")
        suffix = f" ({'; '.join(notices)})" if notices else ""
        print(f"Giao {len(batch)} phiếu cho {', '.join(assignees)}{suffix}...")
        if dashboard.enabled:
            await dashboard.heartbeat("busy")
        try:
            await onebss.assign(batch)
        except TicketDetailNotLoadedError as error:
            # This is a ticket-level preflight failure before the assignment
            # dialog opens. Keep the row visible for follow-up and continue
            # with the rest of the queue instead of restarting on this row.
            failed = batch[0]
            ledger.discard_uncommitted(
                [item.ledger_key or item.ticket.key for item in batch]
            )
            reason = f"Không thể giao phiếu: {error}"
            detail_failures[failed.ticket.key] = (failed.ticket, reason)
            window_keys.discard(failed.ticket.key)
            print(
                f"Đưa phiếu {failed.ticket.key} vào Phiếu chưa giao vì "
                "OneBSS chưa nạp chi tiết; tiếp tục các phiếu khác."
            )
            write_skipped(
                config.preview_csv.with_name("preview_skipped.csv"),
                [
                    *skipped_all,
                    *([] if read_size is not None else skipped),
                    *detail_failures.values(),
                ],
            )
            continue
        for assignment in batch:
            ledger.mark(assignment, "onebss_saved")
            ledger.mark(assignment, "sms_clicked")
        completed += len(batch)
        processed.update(item.ticket.key for item in batch)
        print("Cập nhật lại danh sách phiếu chưa giao...")
        await onebss.refresh_tickets()
        remaining = await onebss.visible_tickets(refresh=False)
        remaining = _merge_ticket_snapshot(remaining, enriched_ticket_cache)
        if remember_unassigned:
            remember_unassigned(
                remaining,
                {ticket.key: reason for ticket, reason in detail_failures.values()},
                preserve_evaluated_reason=True,
            )
        if snapshot is not None:
            snapshot = remaining
        _release_completed_occurrences(
            processed, before_counts, _ticket_counts(remaining)
        )
        await sync_pending(config, sheet, ledger, dashboard)
        for assignment in batch:
            if not assignment.write_to_sheet:
                continue
            identity = ticket_identity(
                assignment.ticket.transaction_id,
                assignment.ticket.subscriber_id,
            )
            sheet_assignees[identity] = assignment.assignees
            current_keys = getattr(sheet_assignees, "current_keys", None)
            if current_keys is not None:
                current_keys.add(identity)
            service_index = getattr(sheet_assignees, "service_assignments", None)
            if service_index is not None:
                for service_name, owners in service_index.items():
                    if normalize(service_name) == normalize(assignment.sheet_service):
                        owners[identity] = assignment.assignees[-1]
            if not assignment.sheet_existing and not isinstance(balance_scores, SheetBalance):
                share = assignment.points_per_person
                for assignee in assignment.assignees:
                    balance_scores[assignee] = balance_scores.get(assignee, 0) + share
        if isinstance(balance_scores, SheetBalance):
            # Sheet formulas are authoritative, including any manual changes.
            # Refresh after the successful write before planning the next ticket.
            refreshed = await sheet.read_month_balance()
            balance_scores.clear()
            balance_scores.update(refreshed)
            balance_scores.ratios = refreshed.ratios
        if dashboard.enabled:
            await dashboard.heartbeat()
            await process_reassignment_command(
                config, onebss, sheet, ledger, dashboard
            )


async def open_clients(
    config: Config, session: BrowserSession, ledger: Ledger,
    dashboard: DashboardClient,
    telegram: TelegramNotifier | None = None,
    region_key: str = "north",
) -> tuple[OneBSSClient, GoogleSheetClient]:
    onebss = OneBSSClient(session)
    sheet = GoogleSheetClient(session)
    await sheet.open()
    try:
        await sync_attendance_calendar(config, sheet)
    except Exception as error:
        if not _is_browser_target_crash(error):
            raise
        print(
            f"Tab Chromium bị crash khi đồng bộ lịch ({error}); "
            "đang khởi động lại trình duyệt để tiếp tục mở OneBSS."
        )
        await session.restart_context()
        onebss.page = None
        sheet.page = None
    await onebss.open()
    if not await onebss.session_is_logged_in():
        username, password = load_credentials(region_key)
        if username and password and telegram and telegram.enabled:
            await authenticate_with_retries(onebss, username, password, telegram)
        else:
            await onebss.wait_until_logged_in()
    await sync_pending(config, sheet, ledger, dashboard)
    await onebss.ensure_unassigned_filters()
    await onebss.refresh_tickets()
    return onebss, sheet


async def authenticate_with_retries(
    onebss: OneBSSClient,
    username: str,
    password: str,
    telegram: TelegramNotifier,
) -> None:
    """Run one bounded login recovery sequence; never retry indefinitely."""
    delays = (3, 10)
    region_key = os.environ.get("ATS_ONEBSS_REGION_KEY", "north")
    for attempt in range(1, 4):
        try:
            print(f"Đang đăng nhập lại OneBSS (lần {attempt}/3)...")

            async def obtain_otp() -> str:
                return await asyncio.to_thread(
                    wait_for_otp,
                    telegram.token,
                    telegram.chat_id,
                    telegram.region_name,
                    180,
                )

            await onebss.login_with_otp(username, password, obtain_otp)
            print("Đăng nhập lại OneBSS thành công.")
            return
        except Exception as error:
            print(f"Đăng nhập OneBSS lần {attempt}/3 chưa thành công: {error}")
            if attempt == 3:
                await notify_telegram_error(
                    telegram,
                    f"Tự đăng nhập OneBSS thất bại sau 3 lần — {region_key}",
                    error,
                )
                raise RuntimeError(
                    "Tự đăng nhập OneBSS thất bại sau 3 lần; đã dừng để tránh khóa tài khoản."
                ) from None
            await asyncio.sleep(delays[attempt - 1])
            try:
                if _is_browser_target_crash(error):
                    print("Phiên Chromium đã đóng trong lúc đăng nhập; đang tạo lại phiên...")
                    await onebss.session.restart_context()
                    onebss.page = None
                    await onebss.open()
                    continue
                page = onebss.page
                if page and not page.is_closed():
                    await page.goto(
                        onebss.session.config.onebss_url,
                        wait_until="domcontentloaded",
                    )
                else:
                    onebss.page = None
                    await onebss.open()
            except Exception as recovery_error:
                print(f"Không dựng lại được phiên OneBSS; sẽ thử lại đăng nhập: {recovery_error}")
                onebss.page = None
                try:
                    await onebss.open()
                except Exception as reopen_error:
                    print(f"Chưa mở lại được trang OneBSS: {reopen_error}")


async def recover_browser(
    config: Config,
    session: BrowserSession,
    onebss: OneBSSClient,
    sheet: GoogleSheetClient,
    ledger: Ledger,
    dashboard: DashboardClient,
) -> None:
    """Reload OneBSS first, restarting the shared browser context if needed."""
    try:
        await onebss.reload_for_recovery()
        print("OneBSS đã tải lại; tiếp tục quy trình tự động.")
        return
    except Exception as reload_error:
        print(
            f"Tải lại tab OneBSS không phục hồi được ({reload_error}); "
            "đang khởi động lại Chromium..."
        )

    await session.restart_context()
    onebss.page = None
    sheet.page = None
    timeout_ms = max(15_000, config.timeout_ms)
    try:
        await sheet.open()
        await onebss.open()
        await onebss.page.wait_for_selector("#frmGiaoViecVIP", timeout=timeout_ms)
        await sync_pending(config, sheet, ledger, dashboard)
        await onebss.ensure_unassigned_filters()
        await onebss.refresh_tickets()
    except Exception as restart_error:
        raise RuntimeError(
            f"Không phục hồi được sau khi khởi động lại Chromium: {restart_error}"
        ) from restart_error
    print("Đã khởi động lại Chromium, khôi phục các tab và tải lại hàng đợi.")


async def command_run(config: Config) -> None:
    ledger = Ledger(config.database)
    dashboard = DashboardClient(config)
    async with BrowserSession(config) as session:
        onebss, sheet = await open_clients(config, session, ledger, dashboard)
        sheet_assignees, balance_scores = await load_sheet_source(
            config, sheet, ledger
        )
        completed, skipped = await process_available(
            config, onebss, sheet, ledger, dashboard, processed=set(),
            sheet_assignees=sheet_assignees,
            balance_scores=balance_scores,
        )
        print(f"Đã giao {completed} phiếu.")
        if skipped:
            print(
                f"Còn {skipped} phiếu chưa giao do thiếu hoặc không khớp quy tắc. "
                f"Xem {config.preview_csv.with_name('preview_skipped.csv')}."
            )


async def command_sync(config: Config) -> None:
    """Flush completed OneBSS work without opening or changing OneBSS."""
    ledger = Ledger(config.database)
    dashboard = DashboardClient(config)
    browser = BrowserSession(config)
    async with (nullcontext(browser) if config.sheet_write_method == "api" else browser) as session:
        sheet = GoogleSheetClient(session)
        await sheet.open()
        await sync_pending(config, sheet, ledger, dashboard)
        if dashboard.enabled:
            await dashboard.heartbeat()
        print("Đã hoàn tất đồng bộ dữ liệu tồn đọng.")


async def command_calendar_sync(config: Config) -> None:
    browser = BrowserSession(config)
    async with (nullcontext(browser) if config.sheet_write_method == "api" else browser) as session:
        sheet = GoogleSheetClient(session)
        await sheet.open()
        await sync_attendance_calendar(config, sheet)
        print("Đã đồng bộ lịch làm việc lên Google Sheet.")


async def process_reassignment_command(
    config: Config, onebss: OneBSSClient, sheet: GoogleSheetClient,
    ledger: Ledger, dashboard: DashboardClient,
) -> bool:
    command = await dashboard.claim_command()
    if not command:
        return False
    command_id = command["id"]
    requested_assignee = command["requested_assignee"]
    try:
        await dashboard.heartbeat("busy", command_id)
        rules = load_rules(config.rules_file)
        project_rules = load_project_rules(config.project_rules_file)
        allowed_names = {
            normalize(member.name)
            for rule in rules
            for member in rule.members
        }
        allowed_names.update(
            normalize(name)
            for project in project_rules
            for route in project.routes
            for name in route.candidate_assignees
        )
        allowed_names.update(
            normalize(project.fixed_assignee)
            for project in project_rules if project.fixed_assignee
        )
        allowed_names.update(
            normalize(name)
            for project in project_rules
            for name in project.fixed_assignees
        )
        if normalize(requested_assignee) not in allowed_names:
            raise RuntimeError(
                f"{requested_assignee} không có trong danh sách nhân viên cấu hình"
            )
        assignment = await dashboard.assignment(command["assignment_id"])
        if assignment["current_assignee"] == requested_assignee:
            await dashboard.finish_command(
                command_id, "completed", result={"already_completed": True}
            )
            await dashboard.heartbeat()
            return True
        if assignment["current_assignee"] != command["previous_assignee"]:
            raise RuntimeError(
                "Người nhận hiện tại đã thay đổi sau khi lệnh được tạo"
            )
        record = ledger.assignment_record(
            assignment["ledger_key"], assignment["original_assignee"]
        )
        if record is None:
            raise RuntimeError(
                "Máy agent không có bản ghi gốc của phiếu; không thể cập nhật Sheet an toàn"
            )
        ticket = Ticket(
            transaction_id=assignment["transaction_id"],
            subscriber_id=assignment.get("subscriber_id", ""),
            service=assignment.get("service", ""),
        )
        print(
            f"Giao lại {ticket.transaction_id} từ {command['previous_assignee']} "
            f"cho {requested_assignee}..."
        )
        await onebss.reassign(
            ticket, command["previous_assignee"], requested_assignee
        )
        await sheet.replace_assignee(record, requested_assignee)
        ledger.reassign(
            assignment["ledger_key"], assignment["original_assignee"],
            requested_assignee,
            send_to_api=_service_api_enabled(config, record["service"]),
        )
        await sync_ingest_pending(config, ledger)
        await dashboard.complete_reassignment(
            assignment["id"], requested_assignee
        )
        await dashboard.finish_command(
            command_id, "completed",
            result={
                "previous_assignee": command["previous_assignee"],
                "current_assignee": requested_assignee,
                "google_sheet_updated": True,
            },
        )
        await dashboard.heartbeat()
        await onebss.ensure_unassigned_filters()
        await onebss.refresh_tickets()
        print("Đã hoàn tất lệnh giao lại và cập nhật Google Sheet/Dashboard.")
    except Exception as error:
        retry = int(command.get("attempt_count") or 1) < 3
        await dashboard.finish_command(
            command_id, "queued" if retry else "failed", error=str(error)
        )
        await dashboard.heartbeat("error", error=str(error))
        print(
            f"Lệnh giao lại gặp lỗi: {error}. "
            + ("Sẽ thử lại ngay." if retry else "Đã dừng sau 3 lần thử.")
        )
        try:
            await onebss.ensure_unassigned_filters()
            await onebss.refresh_tickets()
        except Exception:
            await onebss.open()
    return True


async def process_local_reassignment(
    onebss: OneBSSClient, sheet: GoogleSheetClient, ledger: Ledger,
    config: Config | None = None,
) -> bool:
    command = ledger.next_reassignment()
    if not command:
        return False
    try:
        record = ledger.current_assignment_record(
            command["ledger_key"], command["previous_assignee"]
        )
        if record is None:
            raise RuntimeError("Phiếu không còn ở người nhận đã chọn; làm mới danh sách rồi thử lại.")
        requested = command["requested_assignee"]
        if record["current_assignee"] == requested:
            ledger.finish_local_reassignment(int(command["command_id"]))
            return True
        ticket = Ticket(
            transaction_id=record["transaction_id"],
            subscriber_id=record["subscriber_id"],
            service=record["service"],
        )
        print(f"Giao lại {ticket.transaction_id} từ {record['current_assignee']} cho {requested}...")
        await onebss.reassign(ticket, record["current_assignee"], requested)
        await sheet.replace_assignee(record, requested)
        ledger.reassign(
            record["ledger_key"], record["original_assignee"], requested,
            send_to_api=bool(
                config and _service_api_enabled(config, record["service"])
            ),
        )
        if config is not None:
            await sync_ingest_pending(config, ledger)
        ledger.finish_local_reassignment(int(command["command_id"]))
        await onebss.ensure_unassigned_filters()
        await onebss.refresh_tickets()
        print("Đã giao lại phiếu và cập nhật dòng Google Sheet hiện có.")
    except Exception as error:
        ledger.finish_local_reassignment(int(command["command_id"]), str(error))
        print(f"Giao lại phiếu thất bại: {error}")
        # Reassignment searches with Giao việc=Tất cả. Never let the normal
        # dispatch cycle consume that list after a failed reassignment.
        await onebss.ensure_unassigned_filters()
        await onebss.refresh_tickets()
    return True


async def process_manual_unassigned_read(
    config: Config, onebss: OneBSSClient, sheet: GoogleSheetClient, ledger: Ledger,
) -> bool:
    """Re-read and evaluate the queue on demand without assigning tickets."""
    try:
        if not ledger.claim_unassigned_read():
            return False
    except sqlite3.OperationalError as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xff
        if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        print("SQLite đang bận khi nhận yêu cầu Đọc phiếu. Sẽ thử lại ở lượt kiểm tra tiếp theo.")
        return False
    try:
        print("Đang đọc lại danh sách phiếu chưa giao theo yêu cầu...")
        tickets = await onebss.visible_tickets(refresh=True)
        sheet_assignees, balance_scores = await load_sheet_source(
            config, sheet, ledger
        )
        evaluation_config = attendance_adjusted_config(config)
        assignments, skipped, _visible_counts = await collect_plan(
            evaluation_config,
            onebss,
            ledger,
            refresh=False,
            sheet_assignees=sheet_assignees,
            balance_scores=balance_scores,
            ticket_snapshot=tickets,
            visible_snapshot=tickets,
        )
        evaluated: dict[str, Ticket] = {
            item.ticket.key: item.ticket for item in assignments
        }
        evaluated.update({ticket.key: ticket for ticket, _reason in skipped})
        reasons = {ticket.key: reason for ticket, reason in skipped}
        for assignment in assignments:
            reasons[assignment.ticket.key] = (
                "Đã khớp quy tắc; dự kiến giao cho "
                f"{', '.join(assignment.assignees)} ở chu kỳ tự động."
            )
        for ticket in tickets:
            evaluated.setdefault(ticket.key, ticket)
            reasons.setdefault(ticket.key, "Đang chờ đánh giá quy tắc.")
        ledger.remember_unassigned(
            list(evaluated.values()), reasons
        )
        ledger.finish_unassigned_read(count=len(tickets))
        print(
            f"Đã đọc lại và đánh giá {len(tickets)} phiếu chưa giao "
            f"({len(skipped)} phiếu có lý do không giao, "
            f"{len(assignments)} phiếu khớp quy tắc); không tự giao phiếu."
        )
    except Exception as error:
        ledger.finish_unassigned_read(error=str(error))
        print(f"Đọc phiếu chưa giao theo yêu cầu thất bại: {error}")
    return True


async def command_watch(config: Config) -> None:
    ledger = Ledger(config.database)
    ledger.recover_local_reassignments()
    ledger.recover_unassigned_read()
    dashboard = DashboardClient(config)
    telegram = TelegramNotifier.from_environment()
    interval_seconds = config.poll_interval_minutes * 60
    command_poll_seconds = getattr(config, "dashboard_command_poll_seconds", 5)
    processed: set[str] = set()
    session_state: dict[str, object] = {}
    region_key = os.environ.get("ATS_ONEBSS_REGION_KEY", "north")
    async with BrowserSession(config) as session:
        onebss, sheet = await open_clients(
            config, session, ledger, dashboard, telegram, region_key
        )
        await monitor_onebss_session(onebss, telegram, session_state)
        if dashboard.enabled:
            await dashboard.heartbeat()
            print(
                "Đã kết nối Dashboard Giao phiếu; đang nhận lệnh giao lại "
                f"mỗi {command_poll_seconds} giây."
            )
        else:
            print(
                "Dashboard Giao phiếu chưa kết nối: "
                + (
                    dashboard.disabled_reason
                    or "hãy đặt biến môi trường ATS_ONEBSS_SUPABASE_SERVICE_KEY"
                )
                + "."
            )
        print(
            f"Đang chạy liên tục mỗi {config.poll_interval_minutes} phút. "
            "Nhấn Ctrl+C để dừng."
        )
        if getattr(config, "allow_outside_working_hours", False):
            print("Đã bật giao phiếu ngoài giờ và ngày nghỉ theo lịch.")
        next_automatic_cycle = 0.0
        while True:
            await monitor_onebss_session(onebss, telegram, session_state)
            if not await onebss.session_is_logged_in():
                # Avoid reacting to a transient navigation before starting an
                # authentication attempt or consuming any Telegram OTP.
                if onebss.page and not onebss.page.is_closed():
                    await onebss.page.wait_for_timeout(1500)
                if not await onebss.session_is_logged_in():
                    username, password = load_credentials(region_key)
                    if not username or not password:
                        raise RuntimeError(
                            "Phiên OneBSS đã hết nhưng chưa lưu tài khoản/mật khẩu. "
                            "Hãy đăng nhập thủ công và lưu thông tin trong ứng dụng."
                        )
                    if not telegram.enabled:
                        raise RuntimeError(
                            "Cần bật Telegram và cấu hình Chat ID để nhận OTP đăng nhập."
                        )
                    await authenticate_with_retries(
                        onebss, username, password, telegram
                    )
                    await sheet.open()
                    await sync_pending(config, sheet, ledger, dashboard)
                    await onebss.ensure_unassigned_filters()
                    await onebss.refresh_tickets()
                    processed.clear()
            if await process_local_reassignment(onebss, sheet, ledger, config):
                continue
            if await process_manual_unassigned_read(config, onebss, sheet, ledger):
                continue
            now = asyncio.get_running_loop().time()
            if now >= next_automatic_cycle:
              try:
                try:
                    await sync_attendance_calendar(config, sheet)
                except Exception as calendar_error:
                    if not _is_browser_target_crash(calendar_error):
                        raise
                    print(
                        "Tab Chromium bị crash khi đồng bộ lịch; đang phục hồi "
                        "trình duyệt rồi tiếp tục chu kỳ bằng lịch đã lưu cục bộ."
                    )
                    await recover_browser(
                        config, session, onebss, sheet, ledger, dashboard
                    )
                sheet_assignees, balance_scores = await load_sheet_source(
                    config, sheet, ledger
                )
                completed, skipped = await process_available(
                    config, onebss, sheet, ledger, dashboard, processed,
                    sheet_assignees, balance_scores,
                )
                # Keep still-visible processed identities until a refreshed
                # unassigned snapshot confirms that they disappeared.
                print(f"Chu kỳ đã giao {completed} phiếu.")
                if skipped:
                    print(
                        f"Còn {skipped} phiếu chưa giao do thiếu hoặc không khớp "
                        f"quy tắc. Xem "
                        f"{config.preview_csv.with_name('preview_skipped.csv')}."
                    )
                next_automatic_cycle = (
                    asyncio.get_running_loop().time() + interval_seconds
                )
              except SheetBalanceError as error:
                print(f"Dừng giao phiếu: {error}. Hãy kiểm tra Google Sheet rồi chạy lại.")
                await notify_telegram_error(telegram, "Dừng giao phiếu vì dữ liệu cân bằng tải không hợp lệ", error)
                raise
              except Exception as error:
                print(
                    f"Chu kỳ gặp lỗi: {error}. "
                    f"Sẽ phục hồi và thử lại sau {config.error_retry_seconds} giây."
                )
                await notify_telegram_error(
                    telegram, "Chu kỳ tự động gặp lỗi và đang phục hồi", error
                )
                # Do not apply the normal 15-minute interval to a failed
                # cycle. First finish any Sheet write left pending by a batch
                # that OneBSS already saved, then rebuild the unassigned list.
                await asyncio.sleep(config.error_retry_seconds)
                try:
                    await sync_pending(config, sheet, ledger, dashboard)
                except Exception as sheet_error:
                    print(f"Chưa phục hồi được Google Sheet, sẽ tiếp tục thử: {sheet_error}")
                try:
                    await recover_browser(
                        config, session, onebss, sheet, ledger, dashboard
                    )
                except Exception as recovery_error:
                    print(f"Không phục hồi được OneBSS: {recovery_error}")
                    await notify_telegram_error(
                        telegram, "Không phục hồi được phiên OneBSS", recovery_error
                    )
                next_automatic_cycle = asyncio.get_running_loop().time()
                continue
              next_run = datetime.now(ZoneInfo(config.timezone)).timestamp() + interval_seconds
              print(
                    "Lần kiểm tra tiếp theo: "
                    + datetime.fromtimestamp(next_run, ZoneInfo(config.timezone)).strftime(
                        "%d/%m/%Y %H:%M:%S"
                    )
                )
            if dashboard.enabled:
                try:
                    handled = await process_reassignment_command(
                        config, onebss, sheet, ledger, dashboard
                    )
                    if handled:
                        continue
                    await dashboard.heartbeat()
                except Exception as error:
                    print(
                        f"Chưa đọc được hàng đợi Dashboard: {error}. "
                        f"Sẽ thử lại sau {config.error_retry_seconds} giây."
                    )
                    await notify_telegram_error(
                        telegram, "Không đọc được hàng đợi Dashboard", error
                    )
                    await asyncio.sleep(config.error_retry_seconds)
                    continue
            remaining = max(
                0.1, next_automatic_cycle - asyncio.get_running_loop().time()
            )
            await asyncio.sleep(min(command_poll_seconds, remaining))
            if asyncio.get_running_loop().time() >= next_automatic_cycle:
                try:
                    await onebss.refresh_tickets()
                except Exception as error:
                    print(f"Không tải lại được OneBSS, sẽ phục hồi ngay: {error}")
                    await notify_telegram_error(
                        telegram, "Không tải lại được phiên OneBSS", error
                    )
                    try:
                        await recover_browser(
                            config, session, onebss, sheet, ledger, dashboard
                        )
                    except Exception as recovery_error:
                        print(f"Không phục hồi được OneBSS: {recovery_error}")
                        await notify_telegram_error(
                            telegram,
                            "Không phục hồi được phiên OneBSS",
                            recovery_error,
                        )


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Tự động giao phiếu OneBSS")
    result.add_argument("--config", default="config.toml")
    result.add_argument(
        "--regions", default="regions.toml",
        help="Danh mục cấu hình theo miền (mặc định: regions.toml)",
    )
    result.add_argument(
        "--region", metavar="MÃ_MIỀN",
        help="Chọn cấu hình Miền Bắc (north)",
    )
    result.add_argument(
        "--poll-interval-minutes", type=int, metavar="PHÚT",
        help="Ghi đè chu kỳ tự động của config.toml cho lần chạy này",
    )
    result.add_argument(
        "--allow-outside-working-hours", action="store_true",
        help="Cho phép giao phiếu ngoài khung giờ và ngày làm việc",
    )
    sub = result.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Tạo config.toml từ file mẫu")
    sub.add_parser("login", help="Mở trình duyệt để đăng nhập lần đầu")
    google_login = sub.add_parser("sheets-authorize", help="Cấp quyền OAuth Google Sheets trên máy này")
    google_login.add_argument("client_file", type=Path, help="Tệp OAuth client loại Desktop app")
    google_login.add_argument("--token-file", type=Path, help=argparse.SUPPRESS)
    google_check = sub.add_parser("sheets-check", help="Đọc metadata để kiểm tra kết nối Google Sheets")
    google_check.add_argument("--url", help="Đường dẫn workbook cần kiểm tra")
    def add_exclude_option(command_parser: argparse.ArgumentParser) -> None:
        command_parser.add_argument(
            "--exclude", action="append", default=[], metavar="TÊN_NHÂN_SỰ",
            help="Tạm không giao phiếu cho nhân sự này; có thể dùng nhiều lần",
        )

    plan = sub.add_parser("plan", help="Tạo CSV xem trước, không thay đổi dữ liệu")
    add_exclude_option(plan)
    run = sub.add_parser("run", help="Chạy liên tục, tự kiểm tra theo chu kỳ")
    run.add_argument("--yes", action="store_true", help="Xác nhận chạy thật")
    add_exclude_option(run)
    watch = sub.add_parser("watch", help="Chạy liên tục và kiểm tra lại theo chu kỳ")
    watch.add_argument("--yes", action="store_true", help="Xác nhận chạy thật")
    add_exclude_option(watch)
    once = sub.add_parser("once", help="Chỉ xử lý hàng đợi hiện tại rồi thoát")
    once.add_argument("--yes", action="store_true", help="Xác nhận chạy thật")
    add_exclude_option(once)
    sync = sub.add_parser(
        "sync", help="Chỉ đồng bộ dữ liệu đã giao sang Google Sheet/Dashboard"
    )
    sync.add_argument("--yes", action="store_true", help="Xác nhận ghi dữ liệu")
    calendar_sync = sub.add_parser(
        "calendar-sync", help="Đồng bộ lịch nghỉ và ngày làm việc"
    )
    calendar_sync.add_argument("--yes", action="store_true")
    return result


def main() -> None:
    args = parser().parse_args()
    config_path = Path(args.config)
    if args.command == "init":
        if config_path.exists():
            raise SystemExit(f"Đã tồn tại {config_path}")
        shutil.copyfile(Path(__file__).parents[2] / "config.example.toml", config_path)
        print(f"Đã tạo {config_path}")
        return
    if args.region:
        try:
            region = load_regions(args.regions).get(args.region)
        except RegionError as error:
            raise SystemExit(str(error)) from error
        if not region.enabled:
            raise SystemExit(
                f"{region.name} chưa có nhân sự và quy tắc nên chưa thể chạy."
            )
        config_path = region.config_path
        print(f"Đang sử dụng cấu hình {region.name}: {config_path}")
    config = load_config(config_path)
    if args.command == "sheets-authorize":
        from .sheets_api import authorize_desktop

        if config.sheet_credentials_file is None:
            raise SystemExit("Thiếu đường dẫn google_sheet.credentials_file.")
        try:
            authorize_desktop(args.client_file, args.token_file or config.sheet_credentials_file)
        except Exception:
            raise SystemExit("Không cấp được quyền Google Sheets. Kiểm tra tệp OAuth Desktop và hoàn tất đăng nhập.") from None
        print("Đã lưu quyền OAuth Google Sheets trên máy này.")
        return
    if args.command == "sheets-check":
        from .sheets_api import SheetsApi, SheetsApiError, spreadsheet_id

        url = args.url or config.sheet_url
        try:
            spreadsheet_id(url)
            client = SheetsApi(url, config.sheet_credentials_file, config.timeout_ms)
            title = asyncio.run(client.workbook_title())
        except (ValueError, SheetsApiError) as error:
            print(json.dumps({"error": str(error)}))
            raise SystemExit(1) from None
        print(json.dumps({"title": title}))
        return
    if args.allow_outside_working_hours:
        config = replace(config, allow_outside_working_hours=True)
        print("Đã bật giao phiếu ngoài giờ làm việc và ngày nghỉ theo lịch.")
    if args.poll_interval_minutes is not None:
        if args.poll_interval_minutes < 1:
            parser().error("--poll-interval-minutes phải lớn hơn hoặc bằng 1")
        config = replace(config, poll_interval_minutes=args.poll_interval_minutes)
        print(f"Chu kỳ tự động: {config.poll_interval_minutes} phút.")
    excluded = tuple(getattr(args, "exclude", ()) or ())
    if excluded:
        try:
            rules = load_rules(config.rules_file)
            excluded = tuple(
                dict.fromkeys(canonical_member_name(rules, name) for name in excluded)
            )
        except RuleError as error:
            raise SystemExit(str(error)) from error
        config = replace(config, excluded_members=excluded)
        print("Tạm không giao phiếu cho: " + ", ".join(excluded))
    if args.command == "login":
        asyncio.run(command_login(config))
    elif args.command == "plan":
        asyncio.run(command_plan(config))
    elif args.command == "run":
        if not args.yes:
            raise SystemExit("Chạy thật yêu cầu thêm --yes. Hãy chạy lệnh plan trước.")
        try:
            asyncio.run(command_watch(config))
        except KeyboardInterrupt:
            print("Đã dừng chế độ chạy liên tục theo yêu cầu.")
    elif args.command == "watch":
        if not args.yes:
            raise SystemExit("Chạy thật yêu cầu thêm --yes. Hãy chạy lệnh plan trước.")
        try:
            asyncio.run(command_watch(config))
        except KeyboardInterrupt:
            print("Đã dừng chế độ chạy liên tục theo yêu cầu.")
    elif args.command == "once":
        if not args.yes:
            raise SystemExit("Chạy thật yêu cầu thêm --yes. Hãy chạy lệnh plan trước.")
        asyncio.run(command_run(config))
    elif args.command == "sync":
        if not args.yes:
            raise SystemExit("Đồng bộ dữ liệu yêu cầu thêm --yes.")
        asyncio.run(command_sync(config))
    elif args.command == "calendar-sync":
        if not args.yes:
            raise SystemExit("Đồng bộ lịch yêu cầu thêm --yes.")
        asyncio.run(command_calendar_sync(config))


if __name__ == "__main__":
    main()
