from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import os
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from playwright.async_api import BrowserContext, Locator, Page, async_playwright
from openpyxl import load_workbook

from .sheets_api import SheetsApi, ticket_timestamp
from .calendar_sync import HEADER
from .config import Config
from .models import Assignment, ProjectRule, ServiceRule, SheetBalance, SheetBalanceError, Ticket
from .rules import RuleError, match_rule, member_score_key
from .text import normalize, ticket_identity, unaccent


class BrowserProfileInUseError(RuntimeError):
    """The configured Chromium profile is already owned by another session."""


class OneBSSLoginError(RuntimeError):
    """OneBSS rejected or did not complete an automated login attempt."""


class BrowserSession:
    def __init__(self, config: Config):
        self.config = config
        self.playwright = None
        self.context: BrowserContext | None = None
        self._profile_lock = None

    def _acquire_profile_lock(self) -> None:
        """Hold an OS-level lock so one profile cannot be opened twice."""
        lock_path = self.config.browser_profile.parent / ".ats-onebss-profile.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                handle.write("0")
                handle.flush()
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as error:
            handle.close()
            raise BrowserProfileInUseError(
                "Phiên tự động đang sử dụng cửa sổ Chromium cho hồ sơ này. "
                "Hãy thao tác trên phiên hiện tại hoặc dừng phiên trước khi đăng nhập lại."
            ) from error
        self._profile_lock = handle

    def _release_profile_lock(self) -> None:
        handle = self._profile_lock
        self._profile_lock = None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()

    async def __aenter__(self) -> "BrowserSession":
        self.config.browser_profile.mkdir(parents=True, exist_ok=True)
        self._acquire_profile_lock()
        try:
            self.playwright = await async_playwright().start()
            self.context = await self.playwright.chromium.launch_persistent_context(
                user_data_dir=self.config.browser_profile,
                channel=self.config.browser_channel,
                headless=self.config.headless,
                viewport={"width": 1920, "height": 1000},
                ignore_default_args=["--enable-automation"],
                args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
            )
        except Exception as error:
            message = str(error)
            self._release_profile_lock()
            if self.playwright:
                try:
                    await self.playwright.stop()
                except Exception:
                    pass
                self.playwright = None
            if any(marker in message for marker in (
                "Target page, context or browser has been closed",
                "Mở trong phiên trình duyệt hiện tại",
                "ProcessSingleton",
                "profile",
            )):
                raise BrowserProfileInUseError(
                    "Không thể mở Chromium vì hồ sơ đang được một phiên khác sử dụng. "
                    "Hãy đóng phiên Chromium ATS OneBSS đang mở rồi thử lại."
                ) from error
            raise
        self.context.set_default_timeout(self.config.timeout_ms)
        if getattr(self.config, "sheet_write_method", "clipboard") == "clipboard":
            await self.context.grant_permissions(
                ["clipboard-read", "clipboard-write"], origin="https://docs.google.com"
            )
        return self

    async def __aexit__(self, *_args) -> None:
        try:
            if self.context:
                await self.context.close()
        except Exception:
            pass
        finally:
            self.context = None
            if self.playwright:
                try:
                    await self.playwright.stop()
                except Exception:
                    pass
                self.playwright = None
            self._release_profile_lock()

    async def restart_context(self) -> None:
        """Restart Chromium while retaining this session's profile lock."""
        if not self.playwright:
            raise RuntimeError("Không thể khởi động lại Chromium khi Playwright chưa chạy")
        context = self.context
        self.context = None
        if context:
            try:
                await context.close()
            except Exception:
                pass
        try:
            self.context = await self.playwright.chromium.launch_persistent_context(
                user_data_dir=self.config.browser_profile,
                channel=self.config.browser_channel,
                headless=self.config.headless,
                viewport={"width": 1920, "height": 1000},
                ignore_default_args=["--enable-automation"],
                args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
            )
            self.context.set_default_timeout(self.config.timeout_ms)
            if getattr(self.config, "sheet_write_method", "clipboard") == "clipboard":
                await self.context.grant_permissions(
                    ["clipboard-read", "clipboard-write"],
                    origin="https://docs.google.com",
                )
        except Exception:
            self.context = None
            raise

    async def page_for(self, url_fragment: str) -> Page:
        assert self.context
        for page in self.context.pages:
            if url_fragment in page.url:
                return page
        return await self.context.new_page()


def _jwt_expiries(value: str) -> list[int]:
    parts = str(value or "").split(".")
    if len(parts) < 2:
        return []
    try:
        payload = parts[1].replace("-", "+").replace("_", "/")
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        expiry = json.loads(decoded.decode("utf-8")).get("exp")
        if isinstance(expiry, (int, float)) and expiry > 0:
            return [int(expiry)]
    except (ValueError, TypeError, UnicodeDecodeError):
        pass
    return []


class AssignmentPopupError(RuntimeError):
    """A pre-save assignment-dialog failure that is safe to retry once."""


class TicketDetailNotLoadedError(RuntimeError):
    """OneBSS did not load the selected ticket's detail before assignment."""


class ReassignmentVerificationError(RuntimeError):
    """A committed reassignment did not survive a fresh OneBSS read."""


def _sheet_subscriber_key(value: str) -> str:
    """Normalize Sheet text markers, including a lone apostrophe for blank ids."""
    cleaned = value.strip()
    return cleaned[1:] if cleaned.startswith("'") else cleaned


def _sheet_text_input(value: str) -> str:
    """Force non-empty identifiers to text so Sheets preserves leading zeroes."""
    return f"'{value}" if value else ""


def _sheet_assignment_key(
    timestamp: str, row: list[str], columns: tuple[str, ...],
) -> tuple[str, str, str, str, str]:
    """Identify one assignment independently of mutable or Sheets-formatted fields."""
    values = dict(zip(columns, row, strict=True))
    return (
        timestamp.strip(),
        values["transaction_id"].strip(),
        _sheet_subscriber_key(values["subscriber_id"]),
        normalize(values["service"]),
        normalize(values["assignee"]),
    )


def _sheet_name_for_timestamp(timestamp: str, template: str, timezone: str) -> str:
    """Resolve the monthly tab from an assignment's local timestamp."""
    if timestamp:
        assigned = datetime.strptime(timestamp, "%d/%m/%Y %H:%M")
    else:
        assigned = datetime.now(ZoneInfo(timezone))
    return template.format(month=assigned.month, year=assigned.year)


def _is_sheet_data_row(row: list[str]) -> bool:
    """Identify an assignment row independently of compacted CSV row numbers."""
    if len(row) < 5 or not row[1].strip() or not row[4].strip():
        return False
    try:
        datetime.strptime(row[0].strip(), "%d/%m/%Y %H:%M")
    except ValueError:
        return False
    return True


def _sheet_assignment_index(
    sheets: Iterable[tuple[str, list[list[str]]]],
) -> dict[str, tuple[str, ...]]:
    """Return the latest Sheet assignee(s) for each transaction/subscriber."""
    latest: dict[str, tuple[datetime, list[str]]] = {}
    for _sheet_name, rows in sheets:
        for row in rows:
            if not _is_sheet_data_row(row):
                continue
            assigned_at = datetime.strptime(row[0].strip(), "%d/%m/%Y %H:%M")
            identity = ticket_identity(row[1], _sheet_subscriber_key(row[2]))
            assignee = row[4].strip()
            current = latest.get(identity)
            if current is None or assigned_at > current[0]:
                latest[identity] = (assigned_at, [assignee])
            elif assigned_at == current[0] and normalize(assignee) not in {
                normalize(name) for name in current[1]
            }:
                current[1].append(assignee)
    return {identity: tuple(item[1]) for identity, item in latest.items()}


def _sheet_service_assignment_index(
    rows: list[list[str]], service: str,
) -> dict[str, str]:
    """Return each month's latest owner for a service, deduplicated by ticket."""
    wanted_service = normalize(service)
    latest: dict[str, tuple[datetime, str]] = {}
    for row in rows:
        if not _is_sheet_data_row(row) or len(row) < 5:
            continue
        if normalize(row[3]) != wanted_service:
            continue
        try:
            assigned_at = datetime.strptime(row[0].strip(), "%d/%m/%Y %H:%M")
        except ValueError:
            continue
        identity = ticket_identity(row[1], _sheet_subscriber_key(row[2]))
        current = latest.get(identity)
        if current is None or assigned_at >= current[0]:
            latest[identity] = (assigned_at, row[4].strip())
    return {identity: item[1] for identity, item in latest.items()}


class SheetAssignmentSource(dict[str, tuple[str, ...]]):
    """Historical Sheet routing plus the identities present in this month."""

    def __init__(
        self,
        assignments: dict[str, tuple[str, ...]],
        current_keys: Iterable[str],
        service_assignments: dict[str, dict[str, str]] | None = None,
    ) -> None:
        super().__init__(assignments)
        self.current_keys = set(current_keys)
        self.service_assignments = service_assignments or {}


def _sheet_month_scores(
    rows: list[list[str]], fallback_names: tuple[str, ...] = (),
) -> dict[str, Decimal]:
    """Read the authoritative employee point totals from the monthly tab."""
    names: list[str] | None = None
    points: list[str] | None = None
    for row in rows:
        if not row:
            continue
        label = unaccent(row[0])
        if label == "nhan su thuc hien":
            names = row
        elif label == "diem quy doi":
            points = row
    # Merged/formula title cells are visible in Google Sheets but may be blank
    # in GViz CSV. In this workbook the score row is immediately followed by
    # the percentage row; align it with the Excel personnel column order.
    if (names is None or points is None) and fallback_names:
        for index in range(len(rows) - 1):
            if sum("%" in value for value in rows[index + 1]) < 2:
                continue
            names = [""] + list(fallback_names)
            points = rows[index]
            break
    if names is None or points is None:
        return {}
    entries: list[tuple[int, str, Decimal]] = []
    for index in range(1, min(len(names), len(points))):
        name = names[index].strip()
        raw = points[index].strip().replace(" ", "")
        if not name or not raw:
            continue
        try:
            entries.append((index, name, Decimal(raw.replace(",", "."))))
        except InvalidOperation:
            continue
    occurrences: dict[str, list[tuple[int, str, Decimal]]] = {}
    for entry in entries:
        occurrences.setdefault(normalize(entry[1]), []).append(entry)
    result: dict[str, Decimal] = {}
    for index, name, score in entries:
        matches = occurrences[normalize(name)]
        if len(matches) > 1:
            # Monthly sheets reserve B:O for Group 1 and P:S for Group 2.
            # Keep dual-group employees' score totals separate even though
            # the assignment column correctly stores one canonical name.
            group = "Nhóm 1" if 1 <= index <= 14 else "Nhóm 2" if 15 <= index <= 18 else ""
            if group and any(
                (1 <= other_index <= 14) != (15 <= other_index <= 18)
                for other_index, _, _ in matches
            ):
                result[member_score_key(group, name)] = score
                continue
        result[name] = result.get(name, Decimal(0)) + score
    return result


def _walk_mappings(value: object) -> Iterable[Mapping[object, object]]:
    if isinstance(value, Mapping):
        yield value
        for child in value.values():
            yield from _walk_mappings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_mappings(child)


def _api_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", unaccent(value))


def _contract_type_from_api(payload: object, ticket: Ticket) -> str:
    """Read Loại HĐ from the raw Lấy thông tin response, never Kiểu lắp đặt."""
    preferred_keys = {
        "tenloaihd": 5,
        "tenloaihopdong": 5,
        "loaihd": 4,
        "loaihopdong": 4,
        "loaihinhhd": 3,
    }
    best: tuple[int, str] | None = None
    for record in _walk_mappings(payload):
        text_values = [str(value).strip() for value in record.values() if value is not None]
        if ticket.transaction_id not in text_values:
            continue
        if ticket.subscriber_id and ticket.subscriber_id not in text_values:
            continue
        for key, value in record.items():
            key_name = _api_key(key)
            score = preferred_keys.get(key_name)
            shown = str(value or "").strip()
            if score is None or not shown:
                continue
            if key_name.startswith("ma"):
                continue
            candidate = (score, shown)
            if best is None or candidate[0] > best[0]:
                best = candidate
    return best[1] if best else ""


def _installation_type_from_api(payload: object, ticket: Ticket) -> str:
    """Read Kiểu lắp đặt without ever treating it as Loại HĐ."""
    preferred_keys = {
        "kieulapdat": 5,
        "tenkieulapdat": 5,
        "kieuld": 4,
        "tenkieuld": 4,
    }
    best: tuple[int, str] | None = None
    for record in _walk_mappings(payload):
        text_values = [str(value).strip() for value in record.values() if value is not None]
        if ticket.transaction_id not in text_values:
            continue
        if ticket.subscriber_id and ticket.subscriber_id not in text_values:
            continue
        for key, value in record.items():
            key_name = _api_key(key)
            score = preferred_keys.get(key_name)
            shown = str(value or "").strip()
            if score is None or not shown or key_name.startswith("ma"):
                continue
            candidate = (score, shown)
            if best is None or candidate[0] > best[0]:
                best = candidate
    return best[1] if best else ""


def _ticket_metadata_from_api(payload: object, ticket: Ticket) -> dict[str, str]:
    """Read Sheet/detail fields from the raw ``Lấy thông tin`` response."""
    field_keys = {
        "subscriber_name": {"tentb", "tenthuebao", "tentbban", "tenthuebaoban"},
        "customer_name": {"tenkh", "tenkhachhang", "khachhang"},
        "notes": {"ghichu", "note"},
        "labor_address": {"diachild", "diachilaodong"},
        "connection_address": {"diachikn", "diachiketnoi"},
        "labor_province": {"tinhld", "tinhlaodong", "tentinhld", "tentinhlaodong"},
        "channel_type": {
            "loaikenh", "tenloaikenh", "loaikenhban", "tenloaikenhban",
            "loaikenhthuebao", "tenloaikenhthuebao", "loaikenhtt", "tenloaikenhtt",
        },
    }
    # The response can contain a short grid record as well as a fuller nested
    # record for the same sale transaction.  Do not stop at the first match:
    # that record can omit (or carry stale values for) Tên KH and Ghi chú,
    # which would make a project rule appear not to match.
    best_values: dict[str, str] | None = None
    best_score: tuple[int, int] | None = None
    for record in _walk_mappings(payload):
        text_values = [str(value).strip() for value in record.values() if value is not None]
        if ticket.transaction_id not in text_values:
            continue
        if ticket.subscriber_id and ticket.subscriber_id not in text_values:
            continue
        normalized = {_api_key(key): str(value or "").strip() for key, value in record.items()}
        values = {
            field: next(
                (normalized[key] for key in keys if normalized.get(key)), ""
            )
            for field, keys in field_keys.items()
        }
        if any(values.values()):
            # Prefer the record carrying the most requested fields, then the
            # one with more non-empty content.  This retains the usual fast
            # grid path while ensuring project predicates use the fullest
            # response available for the same ticket.
            score = (
                sum(bool(value) for value in values.values()),
                sum(len(value) for value in values.values()),
            )
            if best_score is None or score > best_score:
                best_values = values
                best_score = score
    return best_values or {field: "" for field in field_keys}


def _project_details_from_api(
    payload: object, ticket: Ticket
) -> tuple[str, str, str]:
    """Read project customer and routing addresses from a raw response."""
    values = _ticket_metadata_from_api(payload, ticket)
    return (
        values["customer_name"],
        values["labor_address"],
        values["connection_address"],
    )


def _province_from_address(address: str) -> str:
    """Use an explicit province/city phrase only when OneBSS leaves Tỉnh LĐ blank."""
    shown = str(address or "").strip()
    if not shown:
        return ""
    explicit = re.search(
        r"\b((?:tỉnh|thành phố|tp\.?)[ ]+[^,;()]+)",
        shown,
        flags=re.IGNORECASE,
    )
    if explicit:
        return explicit.group(1).strip()
    # Centrally governed cities are often written at the end without a prefix.
    normalized = unaccent(shown)
    for city in ("Hồ Chí Minh", "Hải Phòng", "Đà Nẵng", "Cần Thơ", "Hà Nội", "Huế"):
        if unaccent(city) in normalized:
            return city
    return ""


def _normalize_detail_subscriber_name(value: str) -> str:
    # The grid inserts a space before the address label when the form joins
    # the subscriber name and address. Compare both presentations alike.
    return re.sub(r"(?<=\S) ?đ/c:", " đ/c:", normalize(value))


async def _row_matches_ticket(row: Locator, ticket: Ticket) -> bool:
    """Validate the selected row using the complete sale-ticket identity."""
    transaction_id = normalize(ticket.transaction_id)
    subscriber_id = normalize(ticket.subscriber_id)
    if not transaction_id:
        return False
    cells = await row.locator("td").evaluate_all(
        """cells => cells.map(cell => ({
            text: cell.innerText,
            label: cell.getAttribute('aria-label') || ''
        }))"""
    )
    transaction_cells = [
        cell for cell in cells
        if "mã giao dịch bán" in normalize(cell.get("label", ""))
    ]
    subscriber_cells = [
        cell for cell in cells
        if "mã thuê bao bán" in normalize(cell.get("label", ""))
    ]
    # Syncfusion exposes the actual column name in aria-label. Do not fall
    # back to searching arbitrary cells: a matching value in another column
    # is not proof that this is the requested sale row.
    if not transaction_cells or (subscriber_id and not subscriber_cells):
        return False
    transaction_matches = any(
        normalize(cell.get("text", "")) == transaction_id
        for cell in transaction_cells
    )
    subscriber_matches = not subscriber_id or any(
        normalize(cell.get("text", "")) == subscriber_id
        for cell in subscriber_cells
    )
    return transaction_matches and subscriber_matches


async def _visible(locator: Locator, timeout_ms: int = 30_000) -> Locator:
    """Wait for any matching element to become visible.

    OneBSS often displays a dialog shell before Vue/Syncfusion mounts its
    contents, so a one-shot count incorrectly reports that the element is
    missing.
    """
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    while asyncio.get_running_loop().time() < deadline:
        count = await locator.count()
        for index in range(count):
            candidate = locator.nth(index)
            if await candidate.is_visible():
                return candidate
        await asyncio.sleep(0.25)
    raise RuntimeError("Không tìm thấy phần tử đang hiển thị")


async def _click_dialog_action(dialog: Locator, label: str) -> None:
    """Activate a verified dialog link without relying on viewport coordinates.

    OneBSS can render the assignment dialog taller than Chromium's viewport.
    In that case Playwright resolves the visible link but cannot scroll it into
    the viewport, and a normal click waits until timeout. DOM ``click()`` still
    dispatches the link's application handler after we have verified that the
    unique target is rendered and enabled.
    """
    action = await _visible(dialog.locator("a", has_text=label))
    await action.evaluate(
        """element => {
            if (!element.isConnected || element.getClientRects().length === 0) {
                throw new Error('Dialog action is no longer rendered');
            }
            if (element.hasAttribute('disabled') ||
                element.getAttribute('aria-disabled') === 'true') {
                throw new Error('Dialog action is disabled');
            }
            element.click();
        }"""
    )


async def _set_grid_row_selection(grid: Locator, row_indexes: list[int]) -> None:
    """Use the rendered OneBSS checkboxes, including the page's click handlers."""
    expected = set(row_indexes)
    checkbox_rows_js = """element => Array.from(
        element.querySelectorAll('.e-gridcontent tr.e-row')
    ).flatMap(row => {
        const body = row.closest('tbody');
        if (!body) return [];
        const index = Array.from(body.querySelectorAll(':scope > tr.e-row')).indexOf(row);
        // OneBSS renders this frozen column with an open shadow root on a span.
        // A query scoped to the row cannot see the native checkbox inside it.
        const host = row.querySelector('td.column-check-selected > span');
        const shadowInput = host?.shadowRoot?.querySelector('input[type=checkbox]');
        if (shadowInput) {
            const aria = shadowInput.getAttribute('aria-checked');
            return [{index, checked: aria === null ? shadowInput.checked : aria === 'true',
                target: shadowInput}];
        }
        const input = row.querySelector('input[type=checkbox]');
        const control = row.querySelector('[role=checkbox]');
        if (!input && !control) return [];
        const visual = row.querySelector('.e-checkbox-wrapper .e-frame');
        const target = visual || input?.labels?.[0] || input?.closest('label') || control || input;
        const aria = control?.getAttribute('aria-checked');
        const checked = aria === 'true' || aria === 'false' ? aria === 'true' : !!input?.checked;
        return [{index, checked, target}];
    })"""
    overlay = grid.page.locator(".overlay-common.show:visible").first
    clicked: set[tuple[int, bool]] = set()
    while True:
        await overlay.wait_for(state="hidden", timeout=8_000)
        state = await grid.evaluate(
            """element => ({
                hasRows: !!element.querySelector('.e-gridcontent tr.e-row'),
                boxes: (CHECKBOX_ROWS)(element).map(({index, checked}) => ({index, checked}))
            })""".replace("CHECKBOX_ROWS", checkbox_rows_js)
        )
        available = {box["index"] for box in state["boxes"]}
        if (
            len(available) != len(state["boxes"])
            or (state["hasRows"] and not available)
            or not expected.issubset(available)
        ):
            raise AssignmentPopupError("Không xác định được checkbox tương ứng của các phiếu OneBSS")
        checked = {box["index"] for box in state["boxes"] if box["checked"]}
        if checked == expected:
            return

        # Clear extra selections first, then tick the requested rows one at a
        # time. Each native click can reload the detail panel and replace rows.
        unwanted = checked - expected
        index = min(unwanted or (expected - checked))
        desired = index in expected
        if (index, desired) in clicked:
            raise AssignmentPopupError(
                f"Checkbox OneBSS chưa khớp lô: cần {sorted(expected)}, đang chọn {sorted(checked)}"
            )
        handle = await grid.evaluate_handle(
            """(element, {index, desired}) =>
                (CHECKBOX_ROWS)(element).find(row =>
                    row.index === index && row.checked !== desired
                )?.target || null""".replace("CHECKBOX_ROWS", checkbox_rows_js),
            {"index": index, "desired": desired},
        )
        try:
            target = handle.as_element()
            if target is None:
                raise AssignmentPopupError(f"Checkbox dòng {index + 1} đã đổi trước khi bấm")
            await target.click(timeout=5_000)
            clicked.add((index, desired))
        finally:
            await handle.dispose()
        # Give OneBSS a chance to mount its loading overlay before the next click.
        await grid.page.wait_for_timeout(250)


async def _visible_grid_row_index(row: Locator) -> int:
    """Return a row's zero-based index in the current EJ2 Grid page."""
    index = await row.evaluate(
        """row => {
            const body = row.closest('.e-gridcontent tbody');
            return body ? Array.from(body.querySelectorAll(':scope > tr.e-row')).indexOf(row) : -1;
        }"""
    )
    if index < 0:
        raise RuntimeError("Không xác định được vị trí dòng phiếu trên lưới OneBSS")
    return index


async def _row_with_normalized_text(rows: Locator, wanted: str, timeout_ms: int) -> Locator:
    """Find a visible row without depending on the page's Unicode form."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    normalized_wanted = normalize(wanted)
    while asyncio.get_running_loop().time() < deadline:
        # Read one atomic snapshot. Calling inner_text() row by row can wait a
        # full Playwright timeout when Syncfusion replaces a row mid-loop.
        snapshot = await rows.evaluate_all(
            """elements => elements.map((element, index) => ({
                index,
                text: element.innerText,
                visible: !!(element.offsetWidth || element.offsetHeight ||
                            element.getClientRects().length)
            }))"""
        )
        for item in snapshot:
            if item["visible"] and normalized_wanted in normalize(item["text"]):
                return rows.nth(item["index"])
        await asyncio.sleep(0.25)
    raise RuntimeError(f"Không tìm thấy nhân viên {wanted} trong bảng OneBSS")


async def _click_row_with_normalized_text(rows: Locator, wanted: str, timeout_ms: int) -> None:
    """Find and click a virtualized row atomically in the current DOM snapshot."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    wanted_nfc = unicodedata.normalize("NFC", wanted).casefold()
    while asyncio.get_running_loop().time() < deadline:
        clicked = await rows.evaluate_all(
            """(elements, wanted) => {
                const clean = value => value.normalize('NFC')
                    .toLocaleLowerCase('vi-VN').replace(/\\s+/g, ' ').trim();
                const row = elements.find(element => clean(element.innerText).includes(wanted));
                if (!row) return false;
                for (const type of ['mousedown', 'mouseup', 'click']) {
                    row.dispatchEvent(new MouseEvent(type, {
                        bubbles: true, cancelable: true, button: 0
                    }));
                }
                return true;
            }""",
            wanted_nfc,
        )
        if clicked:
            return
        await asyncio.sleep(0.25)
    raise RuntimeError(f"Không thể chọn nhân viên {wanted} trong bảng OneBSS")


async def _click_in_normalized_row(
    rows: Locator, wanted: str, selector: str, timeout_ms: int
) -> None:
    """Atomically find a virtual row and click one of its descendants."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    wanted_nfc = unicodedata.normalize("NFC", wanted).casefold()
    while asyncio.get_running_loop().time() < deadline:
        clicked = await rows.evaluate_all(
            """(elements, args) => {
                const clean = value => value.normalize('NFC')
                    .toLocaleLowerCase('vi-VN').replace(/\\s+/g, ' ').trim();
                const row = elements.find(element => clean(element.innerText).includes(args.wanted));
                const target = row?.querySelector(args.selector);
                if (!target) return false;
                target.dispatchEvent(new MouseEvent('mousedown', {
                    bubbles: true, cancelable: true, button: 0
                }));
                target.dispatchEvent(new MouseEvent('mouseup', {
                    bubbles: true, cancelable: true, button: 0
                }));
                target.dispatchEvent(new MouseEvent('click', {
                    bubbles: true, cancelable: true, button: 0
                }));
                return true;
            }""",
            {"wanted": wanted_nfc, "selector": selector},
        )
        if clicked:
            return
        await asyncio.sleep(0.25)
    raise RuntimeError(f"Không thể mở nhiệm vụ của nhân viên {wanted}")


async def _point_in_normalized_row(
    rows: Locator, wanted: str, selector: str, timeout_ms: int
) -> dict[str, float]:
    """Return a current viewport point for a control in a virtualized row."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    wanted_nfc = unicodedata.normalize("NFC", wanted).casefold()
    while asyncio.get_running_loop().time() < deadline:
        point = await rows.evaluate_all(
            """(elements, args) => {
                const clean = value => value.normalize('NFC')
                    .toLocaleLowerCase('vi-VN').replace(/\\s+/g, ' ').trim();
                const row = elements.find(element => clean(element.innerText).includes(args.wanted));
                const target = row?.querySelector(args.selector);
                if (!target) return null;
                const rect = target.getBoundingClientRect();
                return {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2};
            }""",
            {"wanted": wanted_nfc, "selector": selector},
        )
        if point:
            return point
        await asyncio.sleep(0.25)
    raise RuntimeError(f"Không xác định được ô nhiệm vụ của nhân viên {wanted}")


async def _row_control_has_text(
    rows: Locator, wanted_row: str, selector: str, wanted_text: str
) -> bool:
    return await rows.evaluate_all(
        """(elements, args) => {
            const clean = value => value.normalize('NFC')
                .toLocaleLowerCase('vi-VN').replace(/\\s+/g, ' ').trim();
            const row = elements.find(element => clean(element.innerText).includes(args.row));
            const control = row?.querySelector(args.selector);
            return !!control && clean(control.innerText).includes(args.text);
        }""",
        {
            "row": unicodedata.normalize("NFC", wanted_row).casefold(),
            "selector": selector,
            "text": unicodedata.normalize("NFC", wanted_text).casefold(),
        },
    )


async def _row_has_selected_task(rows: Locator, wanted_row: str, wanted_text: str) -> bool:
    """Verify a committed treeselect value, excluding text merely typed in its input."""
    return await _row_control_has_text(
        rows,
        wanted_row,
        ".vue-treeselect__single-value, .vue-treeselect__multi-value-item",
        wanted_text,
    )


async def _close_assignment_dialogs(page: Page, timeout_ms: int = 8_000) -> None:
    """Close dialog remnants that otherwise cover the next batch action."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    dialogs = page.locator('[role="dialog"]', has_text="Giao phiếu nhân viên")
    while asyncio.get_running_loop().time() < deadline:
        visible_dialogs = []
        for index in range(await dialogs.count()):
            candidate = dialogs.nth(index)
            if await candidate.is_visible():
                visible_dialogs.append(candidate)
        if not visible_dialogs:
            return

        # Close the topmost dialog first. Syncfusion sometimes leaves an old
        # hidden shell in the DOM, so operate only on currently visible ones.
        dialog = visible_dialogs[-1]
        close = dialog.locator("button.e-dlg-closeicon-btn")
        if await close.count():
            await close.evaluate("element => element.click()")
        else:
            await page.keyboard.press("Escape")
        try:
            await dialog.wait_for(state="hidden", timeout=2_000)
        except Exception:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
    raise RuntimeError("Không đóng được cửa sổ Giao phiếu nhân viên của lô trước")


def _is_employee_assignment_grid(header_text: str) -> bool:
    """Identify the employee/task grid by its stable column labels.

    The Vue task selector is mounted asynchronously and may be absent while
    OneBSS has already rendered the employee grid. It is therefore not a safe
    marker for the grid itself.
    """
    header = unaccent(header_text)
    return "ten nhan vien" in header and "nhiem vu" in header and "so tt" not in header


async def _dismiss_task_dropdown_if_open(page: Page) -> None:
    """Press Escape only while the task selector portal is actually open."""
    portals = page.locator(".vue-treeselect__portal-target.vue-treeselect--open")
    for index in range(await portals.count()):
        portal = portals.nth(index)
        if await portal.is_visible():
            await page.keyboard.press("Escape")
            try:
                await portal.wait_for(state="hidden", timeout=1_000)
            except Exception:
                pass
            return


async def _visible_employee_grid(page: Page, timeout_ms: int) -> tuple[Locator, Locator]:
    """Reacquire the live assignment dialog and its employee grid.

    OneBSS replaces the dialog subtree after filtering an employee. Holding a
    locator scoped to the previous subtree can therefore miss a grid that is
    plainly visible on screen.
    """
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    while asyncio.get_running_loop().time() < deadline:
        dialogs = page.locator('[role="dialog"]', has_text="Giao phiếu nhân viên")
        for dialog_index in range(await dialogs.count() - 1, -1, -1):
            dialog = dialogs.nth(dialog_index)
            if not await dialog.is_visible():
                continue
            grids = dialog.locator(".e-grid")
            for grid_index in range(await grids.count()):
                grid = grids.nth(grid_index)
                if not await grid.is_visible():
                    continue
                header = unaccent(" ".join(
                    await grid.locator(".e-gridheader .e-headertext").all_inner_texts()
                ))
                if _is_employee_assignment_grid(header):
                    return dialog, grid
        await asyncio.sleep(0.25)
    raise RuntimeError("Không tìm thấy bảng nhân viên đang hiển thị")


async def _visible_assigned_grid(dialog: Locator, timeout_ms: int) -> Locator:
    """Find the lower grid: Danh sách nhân viên đã giao nhiệm vụ."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    while asyncio.get_running_loop().time() < deadline:
        grids = dialog.locator(".e-grid")
        for index in range(await grids.count()):
            grid = grids.nth(index)
            if not await grid.is_visible():
                continue
            header = unaccent(" ".join(
                await grid.locator(".e-gridheader .e-headertext").all_inner_texts()
            ))
            if "so tt" in header and "ngay giao" in header and "nhiem vu" in header:
                return grid
        await asyncio.sleep(0.25)
    raise RuntimeError("Không tìm thấy bảng nhân viên đã giao nhiệm vụ")


async def _assigned_row_snapshot(rows: Locator) -> list[dict[str, object]]:
    """Read assigned rows, including the hidden employee-name column.

    OneBSS renders ``Tên nhân viên`` in an ``e-hide`` cell. ``innerText`` omits
    that cell, which previously made reassignment believe the old employee was
    absent and add the new employee without deleting the old one.
    """
    return await rows.evaluate_all(
        """elements => elements.map((element, index) => {
            // Syncfusion can put the employee name in a group caption instead
            // of the data row. Find only the nearest preceding caption in the
            // same tbody; do not borrow another employee's caption.
            let sibling = element.previousElementSibling;
            let caption = '';
            while (sibling) {
                if (sibling.matches('tr.e-groupcaptionrow, tr.e-captionrow')) {
                    caption = sibling.textContent || '';
                    break;
                }
                sibling = sibling.previousElementSibling;
            }
            return {
                index,
                text: (element.textContent || '') + ' ' + caption,
                visible: !!(element.offsetWidth || element.offsetHeight ||
                            element.getClientRects().length)
            };
        })"""
    )


async def _wait_assigned_grid_ready(grid: Locator, timeout_ms: int) -> None:
    """Require a rendered empty marker or data rows, stable after loading."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    stable_since = None
    previous = None
    while asyncio.get_running_loop().time() < deadline:
        state = await grid.evaluate("""grid => {
            const content = grid.querySelector('.e-gridcontent');
            const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
            const busy = [...grid.querySelectorAll('.e-spinner-pane, .e-loading, .e-maskrow')]
                .some(el => visible(el) && getComputedStyle(el).visibility !== 'hidden'
                    && getComputedStyle(el).display !== 'none');
            const overlay = [...document.querySelectorAll('.overlay-common.show')]
                .some(el => visible(el) && getComputedStyle(el).visibility !== 'hidden'
                    && getComputedStyle(el).display !== 'none');
            const instance = (grid.ej2_instances || [])[0];
            const paging = instance && instance.pageSettings;
            // Do not infer absence from the first page of a multi-page grid.
            const incomplete = !!(instance && instance.allowPaging && paging &&
                Number(paging.totalRecordsCount) > Number(paging.pageSize));
            const rows = content ? [...content.querySelectorAll('tr.e-row')] : [];
            const empty = content && content.querySelector('tr.e-emptyrow, .e-emptyrow');
            const captions = content ? [...content.querySelectorAll('tr.e-groupcaptionrow, tr.e-captionrow')] : [];
            // A collapsed group can hide an assigned employee. Never treat it
            // as absent, even if another group or an empty marker is visible.
            if (captions.some(caption => {
                if (caption.querySelector('.e-recordplusexpand')) return true;
                let next = caption.nextElementSibling;
                while (next && !next.matches('tr.e-groupcaptionrow, tr.e-captionrow')) {
                    if (next.matches('tr.e-row')) return false;
                    next = next.nextElementSibling;
                }
                return true;
            })) return null;
            if (busy || overlay || incomplete || (!rows.length && !empty)) return null;
            return JSON.stringify({rows: rows.map(row => row.textContent),
                captions: captions.map(row => row.textContent), empty: !!empty});
        }""")
        now = asyncio.get_running_loop().time()
        if state is not None and state == previous:
            if stable_since is not None and now - stable_since >= 1:
                return
        else:
            previous, stable_since = state, now if state is not None else None
        await asyncio.sleep(0.25)
    raise RuntimeError("OneBSS chưa xác nhận tải xong danh sách nhân viên đã giao")


async def _assigned_row_with_name(
    rows: Locator, wanted: str, timeout_ms: int
) -> Locator:
    """Find an assigned row by employee name, including hidden table cells."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    normalized_wanted = normalize(wanted)
    while asyncio.get_running_loop().time() < deadline:
        for item in await _assigned_row_snapshot(rows):
            if item["visible"] and normalized_wanted in normalize(item["text"]):
                return rows.nth(int(item["index"]))
        await asyncio.sleep(0.25)
    raise RuntimeError(
        f"Không tìm thấy {wanted} trong danh sách nhân viên đã giao nhiệm vụ"
    )


async def _assigned_name_count(rows: Locator, wanted: str) -> int:
    normalized_wanted = normalize(wanted)
    return sum(
        bool(item["visible"] and normalized_wanted in normalize(item["text"]))
        for item in await _assigned_row_snapshot(rows)
    )


class OneBSSClient:
    def __init__(self, session: BrowserSession):
        self.session = session
        self.page: Page | None = None
        self._ticket_details: dict[str, tuple[str, str, str, str, str, str, str, str]] = {}
        self._ticket_occurrence_hints: dict[str, int] = {}
        self._ticket_response_payload: object = None
        self._page_size = 500
        self._page_size_announced = False

    async def _remember_ticket_response(self, response) -> None:
        try:
            self._ticket_response_payload = await response.json()
        except Exception:
            self._ticket_response_payload = None

    async def open(self) -> Page:
        page = await self.session.page_for("onebss.vnpt.vn")
        if "onebss.vnpt.vn" not in page.url:
            await page.goto(self.session.config.onebss_url, wait_until="domcontentloaded")
        self.page = page
        return page

    async def wait_until_logged_in(self) -> None:
        page = self.page or await self.open()
        print("Đăng nhập OneBSS trong cửa sổ Chromium nếu được yêu cầu...")
        await page.wait_for_selector("#frmGiaoViecVIP", timeout=0)

    async def login_with_otp(
        self, username: str, password: str, otp_provider,
    ) -> None:
        """Submit saved credentials, request OTP, and verify the work screen."""
        page = await self.open()
        if await self.session_is_logged_in():
            return

        await self._wait_for_login_form(30)
        if await self.session_is_logged_in():
            return

        password_field = page.locator('input[type="password"]:visible').first
        if await password_field.count() == 0:
            raise OneBSSLoginError("Không nhận diện được ô mật khẩu trên trang OneBSS.")
        user_candidates = (
            'input[autocomplete="username"]:visible',
            'input[type="email"]:visible',
            'input[name*="user" i]:visible',
            'input[id*="user" i]:visible',
            'input[type="text"]:visible',
        )
        username_field = None
        for selector in user_candidates:
            candidate = page.locator(selector).first
            if await candidate.count():
                username_field = candidate
                break
        if username_field is None:
            raise OneBSSLoginError("Không nhận diện được ô tài khoản trên trang OneBSS.")

        try:
            await username_field.fill(username)
            await password_field.fill(password)
            form = password_field.locator("xpath=ancestor::form[1]")
            submit = form.locator('button[type="submit"], input[type="submit"]').first
            if not await submit.count():
                submit = page.get_by_role(
                    "button", name=re.compile(r"đăng nhập|log\s*in|sign\s*in|tiếp tục", re.I)
                ).first
            if await submit.count() and await submit.is_visible():
                await submit.click()
            else:
                await password_field.press("Enter")
            await self._wait_for_auth_transition(60)
            if await self.session_is_logged_in():
                return

            otp_fields = await self._visible_otp_fields()
            if not otp_fields:
                raise OneBSSLoginError(
                    "OneBSS chưa hiện ô OTP sau khi gửi tài khoản và mật khẩu."
                )
            print("OneBSS yêu cầu OTP; đang chờ mã từ Telegram (không ghi mã vào log).")
            code = await otp_provider()
            if not re.fullmatch(r"\d{4,8}", str(code)):
                raise OneBSSLoginError("Mã OTP Telegram không đúng định dạng.")
            if len(otp_fields) > 1:
                for field, digit in zip(otp_fields, code):
                    await field.fill(digit)
            else:
                await otp_fields[0].fill(code)
            form = otp_fields[0].locator("xpath=ancestor::form[1]")
            submit = form.locator('button[type="submit"], input[type="submit"]').first
            if not await submit.count():
                submit = page.get_by_role(
                    "button", name=re.compile(r"xác nhận|verify|submit|tiếp tục|continue", re.I)
                ).first
            if await submit.count() and await submit.is_visible():
                await submit.click()
            else:
                await otp_fields[-1].press("Enter")
            # The redesigned OTP page can remain visible while OneBSS processes
            # the submitted code. Do not treat the still-visible OTP inputs as
            # a completed transition; wait for the authenticated work screen.
            await self._wait_for_auth_transition(90, allow_otp=False)
            if not await self.session_is_logged_in():
                raise OneBSSLoginError("OneBSS không xác nhận đăng nhập thành công.")
        except OneBSSLoginError:
            raise
        except Exception as error:
            # Do not expose locator values, which can include user input.
            raise OneBSSLoginError(
                f"Không hoàn tất được đăng nhập OneBSS ({type(error).__name__})."
            ) from None

    async def _visible_otp_fields(self) -> list[Locator]:
        assert self.page
        selectors = (
            'input[autocomplete="one-time-code"]:visible',
            'input[name*="otp" i]:visible',
            'input[id*="otp" i]:visible',
            'input[placeholder*="otp" i]:visible',
            'input[placeholder*="mã xác" i]:visible',
            'input[name*="code" i]:visible',
            'input[id*="code" i]:visible',
            'input[maxlength="4"]:visible, input[maxlength="5"]:visible, '
            'input[maxlength="6"]:visible, input[maxlength="7"]:visible, '
            'input[maxlength="8"]:visible',
            'input[inputmode="numeric"][maxlength="1"]:visible',
        )
        for selector in selectors:
            locator = self.page.locator(selector)
            count = await locator.count()
            if count:
                return [locator.nth(index) for index in range(min(count, 8))]
        # Many VNPT sign-in pages use an unlabelled numeric code field.
        candidates = self.page.locator(
            'input[type="text"][inputmode="numeric"]:visible, '
            'input[type="tel"]:visible'
        )
        return [candidates.nth(index) for index in range(await candidates.count())]

    async def _wait_for_auth_transition(
        self, timeout_seconds: int, *, allow_otp: bool = True,
    ) -> None:
        assert self.page
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if await self.session_is_logged_in():
                return
            if allow_otp and await self._visible_otp_fields():
                return
            if await self.page.locator('input[type="password"]:visible').count():
                # Give the page a moment to render its inline credential error.
                alerts = self.page.locator('[role="alert"], .alert-danger, .validation-summary-errors')
                if await alerts.count() and (await alerts.first.inner_text()).strip():
                    raise OneBSSLoginError("OneBSS không chấp nhận thông tin đăng nhập.")
            await self.page.wait_for_timeout(500)
        if await self.page.locator('input[type="password"]:visible').count():
            raise OneBSSLoginError("OneBSS không chấp nhận thông tin đăng nhập.")

    async def _wait_for_login_form(self, timeout_seconds: int) -> None:
        assert self.page
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if await self.session_is_logged_in():
                return
            if await self.page.locator('input[type="password"]:visible').count():
                return
            if await self._visible_otp_fields():
                return
            await self.page.wait_for_timeout(500)

    async def reload_for_recovery(self) -> None:
        """Reload OneBSS and rebuild its unassigned-ticket snapshot."""
        if not self.page or self.page.is_closed():
            raise RuntimeError("Tab OneBSS đã đóng")
        timeout_ms = max(15_000, self.session.config.timeout_ms)
        print("OneBSS có dấu hiệu bị treo; đang tải lại tab trình duyệt...")
        await self.page.reload(
            wait_until="domcontentloaded", timeout=timeout_ms
        )
        await self.page.wait_for_selector("#frmGiaoViecVIP", timeout=timeout_ms)
        await self.page.wait_for_timeout(1_000)
        await self.ensure_unassigned_filters()
        await self.refresh_tickets()

    async def session_expiry_epoch(self) -> int | None:
        """Read only expiration metadata for OneBSS auth tokens/cookies."""
        context = self.session.context
        page = self.page
        if context is None or page is None:
            return None
        now = time.time()
        candidates: list[int] = []
        auth_cookie_name = re.compile(
            r"auth|access|jwt|token|session|sid", re.IGNORECASE
        )
        try:
            for cookie in await context.cookies(self.session.config.onebss_url):
                if not auth_cookie_name.search(cookie.get("name", "")):
                    continue
                expires = cookie.get("expires", -1)
                if isinstance(expires, (int, float)) and expires > 0:
                    candidates.append(int(expires))
                candidates.extend(_jwt_expiries(cookie.get("value", "")))
            storage_expiries = await page.evaluate(
                """() => {
                    const result = [];
                    const keyPattern = /auth|access|jwt|token|session|sid/i;
                    const walk = value => {
                        if (!value || typeof value !== 'object') return;
                        for (const [key, child] of Object.entries(value)) {
                            if (/^(exp|expires|expiresat|expiration|expirationtime)$/i.test(key)) {
                                const n = Number(child);
                                if (Number.isFinite(n) && n > 0) result.push(n);
                            } else if (child && typeof child === 'object') {
                                walk(child);
                            }
                        }
                    };
                    const inspect = storage => {
                        for (let i = 0; i < storage.length; i++) {
                            const key = storage.key(i) || '';
                            if (!keyPattern.test(key)) continue;
                            const value = storage.getItem(key) || '';
                            const parts = value.split('.');
                            if (parts.length >= 2) {
                                try {
                                    const normalized = parts[1].replace(/-/g, '+').replace(/_/g, '/');
                                    const payload = JSON.parse(atob(normalized.padEnd(Math.ceil(normalized.length / 4) * 4, '=')));
                                    walk(payload);
                                } catch (_) {}
                            }
                            try { walk(JSON.parse(value)); } catch (_) {}
                        }
                    };
                    try { inspect(localStorage); } catch (_) {}
                    try { inspect(sessionStorage); } catch (_) {}
                    return result;
                }"""
            )
            for value in storage_expiries:
                timestamp = int(value / 1000) if value > 10_000_000_000 else int(value)
                if timestamp > 0:
                    candidates.append(timestamp)
        except Exception:
            future = [timestamp for timestamp in candidates if timestamp > now]
            return min(future) if future else max(candidates, default=None)
        if not candidates:
            return None
        future = [timestamp for timestamp in candidates if timestamp > now]
        return min(future) if future else max(candidates)

    async def session_is_logged_in(self) -> bool:
        """Check the OneBSS work screen without exposing its session token."""
        page = self.page
        if page is None:
            return False
        try:
            # OneBSS is a SPA. Its previous work-screen DOM may remain mounted
            # while the router has already returned to the redesigned login
            # view; the DOM selector alone is therefore not proof of login.
            route = page.url.partition("#")[2].split("?", 1)[0].rstrip("/").lower()
            if route == "/auth/login" or route.startswith("/auth/"):
                return False
            return (
                "onebss.vnpt.vn" in page.url
                and await page.locator("#frmGiaoViecVIP").count() > 0
                and await page.locator("#frmGiaoViecVIP").is_visible()
            )
        except Exception:
            return False

    async def _main_grid(self) -> Locator:
        assert self.page
        grids = self.page.locator("#frmGiaoViecVIP .e-grid")
        for index in range(await grids.count()):
            grid = grids.nth(index)
            text = await grid.inner_text()
            if "Mã giao dịch bán" in text and "Mã thuê bao bán" in text and "Loại hình" in text:
                return grid
        raise RuntimeError("Không tìm thấy bảng danh sách phiếu OneBSS")

    async def ensure_assignment_filters(self, assignment_status: str) -> None:
        """Disable employee filtering and select the requested assignment status."""
        assert self.page
        summary = self.page.locator("#frmGiaoViecVIP .form-control.bold").filter(
            has_text="Lọc theo nhân viên"
        ).first
        # OneBSS deployments render this popup in different wrapper levels;
        # the first page-level popup is the employee/status filter panel.
        panel = self.page.locator("#frmGiaoViecVIP .popupContainerControl1").first
        # Earlier runs may have hidden this legacy popup with an inline style.
        # Remove that style before asking Vue to display it again.
        await panel.evaluate("element => element.style.removeProperty('display')")
        backdrop = self.page.locator("#frmGiaoViecVIP .popupContainerControl1Drop")
        if await backdrop.count():
            await backdrop.evaluate_all(
                "elements => elements.forEach(element => element.style.removeProperty('display'))"
            )
        if not await panel.is_visible():
            await summary.click()
        checkbox = panel.locator("#chkLoc")
        if await checkbox.is_checked():
            await checkbox.evaluate(
                """element => {
                    element.checked = false;
                    element.dispatchEvent(new Event('input', {bubbles: true}));
                    element.dispatchEvent(new Event('change', {bubbles: true}));
                }"""
            )
            await self.page.wait_for_timeout(500)
        # Use the visible Select2 widget so Vue receives the same event sequence
        # as a human selection. The hidden native select alone does not update
        # this page's model reliably.
        assignment_select = panel.locator("select").nth(1)
        selected_text = ""
        checked_option = assignment_select.locator("option:checked")
        if await checked_option.count():
            selected_text = (await checked_option.inner_text()).strip()
        if normalize(selected_text) == normalize(assignment_status):
            if await panel.is_visible():
                await panel.evaluate("element => element.style.display = 'none'")
            if await backdrop.count():
                await backdrop.evaluate_all(
                    "elements => elements.forEach(element => element.style.display = 'none')"
                )
            return
        assignment_widget = assignment_select.locator(
            "xpath=following-sibling::span[contains(@class, 'select2-container')]"
        )
        await (await _visible(assignment_widget)).click()
        option = self.page.locator(
            ".select2-container--open .select2-results__option",
            has_text=assignment_status,
        )
        await (await _visible(option)).click()
        # This legacy component has no working close action: neither its
        # summary nor backdrop closes it once open. The selected value has
        # already updated Vue, so hide only the popup UI and its backdrop.
        if await panel.is_visible() or await backdrop.is_visible():
            await panel.evaluate("element => element.style.display = 'none'")
            await backdrop.evaluate_all(
                "elements => elements.forEach(element => element.style.display = 'none')"
            )

    async def ensure_unassigned_filters(self) -> None:
        await self.ensure_assignment_filters("Chưa giao")
        await self.clear_main_grid_filters()

    async def clear_main_grid_filters(self) -> None:
        """Clear every Syncfusion filter so a prior reassign cannot hide tickets."""
        assert self.page
        grid = await self._main_grid()
        count = await grid.locator(".e-filterbar input.e-input").count()
        for index in range(count):
            grid = await self._main_grid()
            inputs = grid.locator(".e-filterbar input.e-input")
            if index >= await inputs.count():
                break
            field = inputs.nth(index)
            if await field.input_value():
                await field.fill("")
                await field.press("Enter")
                await self.page.wait_for_timeout(250)

    async def ensure_main_grid_page_size(self, size: int = 500) -> bool:
        """Set the ticket grid to its largest page size.

        OneBSS uses different Syncfusion pager renderings between sessions.
        Prefer the underlying select (the most stable interface), then fall
        back to the visible dropdown used by the browser UI.
        """
        assert self.page
        grid = await self._main_grid()
        wanted = str(size)

        selects = grid.locator(".e-pager select, .e-gridpager select")
        for index in range(await selects.count()):
            select = selects.nth(index)
            options = [text.strip() for text in await select.locator("option").all_inner_texts()]
            if wanted not in options:
                continue
            selected = select.locator("option:checked")
            current = (await selected.first.inner_text()).strip() if await selected.count() else ""
            if current != wanted:
                try:
                    await select.select_option(label=wanted)
                except Exception:
                    await select.evaluate(
                        """(element, value) => {
                            const option = Array.from(element.options)
                              .find(item => item.textContent.trim() === value);
                            if (!option) throw new Error(`Page size ${value} is unavailable`);
                            element.value = option.value;
                            element.dispatchEvent(new Event('input', { bubbles: true }));
                            element.dispatchEvent(new Event('change', { bubbles: true }));
                        }""",
                        wanted,
                    )
                await self.page.wait_for_timeout(750)
            self._page_size = size
            if not self._page_size_announced:
                print(f"Đã chọn Items per page = {size} trên OneBSS.")
                self._page_size_announced = True
            return True

        pager = grid.locator(".e-pager, .e-gridpager")
        controls = pager.locator(
            ".e-pagerdropdown, .e-dropdownlist, [role='combobox'], .e-input-group"
        )
        for index in range(await controls.count()):
            control = controls.nth(index)
            if not await control.is_visible():
                continue
            shown = normalize(await control.inner_text())
            if shown == normalize(wanted):
                self._page_size = size
                if not self._page_size_announced:
                    print(f"Đã chọn Items per page = {size} trên OneBSS.")
                    self._page_size_announced = True
                return True
            await control.click(force=True)
            choices = self.page.locator(
                ".e-popup-open .e-list-item, .e-ddl.e-popup .e-list-item, "
                "[role='listbox']:visible [role='option']"
            )
            for choice_index in range(await choices.count()):
                choice = choices.nth(choice_index)
                if (
                    await choice.is_visible()
                    and (await choice.inner_text()).strip() == wanted
                ):
                    await choice.click(force=True)
                    await self.page.wait_for_timeout(750)
                    self._page_size = size
                    if not self._page_size_announced:
                        print(f"Đã chọn Items per page = {size} trên OneBSS.")
                        self._page_size_announced = True
                    return True
            await self.page.keyboard.press("Escape")
        return False

    async def visible_tickets(self, refresh: bool = True) -> list[Ticket]:
        grid = await self._main_grid()
        if refresh:
            assert self.page
            await self.ensure_unassigned_filters()
            action = await _visible(
                self.page.locator("#frmGiaoViecVIP .list-actions-top a", has_text="Lấy thông tin")
            )
            async with self.page.expect_response(
                lambda response: "giaoviec-vip/sp_khdn_lay_phieu_vip_v2" in response.url
                and response.status == 200,
                timeout=self.session.config.timeout_ms,
            ) as response_info:
                await action.click(force=True)
            await self._remember_ticket_response(await response_info.value)
            # Vue/Syncfusion renders after the API promise resolves. Waiting for
            # the next render prevents parsing rows left from the previous filter.
            await self.page.wait_for_timeout(1_500)
            try:
                await self.page.wait_for_function(
                    """
                    () => Array.from(document.querySelectorAll('#frmGiaoViecVIP .e-grid'))
                      .filter(grid => grid.innerText.includes('Mã giao dịch bán') &&
                                      grid.innerText.includes('Mã thuê bao bán'))
                      .some(grid => Array.from(grid.querySelectorAll('.e-gridcontent tr.e-row td'))
                        .some(cell => cell.getAttribute('aria-label')?.includes('column header Mã giao dịch bán') &&
                                      cell.textContent.trim().length > 0))
                    """,
                    timeout=self.session.config.timeout_ms,
                )
            except Exception:
                # A genuinely empty result is valid; parsing below will return [].
                pass
            await self.ensure_main_grid_page_size(self._page_size)
            grid = await self._main_grid()
        headers = [normalize(text) for text in await grid.locator(".e-gridheader .e-headertext").all_inner_texts()]
        rows = grid.locator(".e-gridcontent tr.e-row")
        result: list[Ticket] = []
        aliases = {
            "transaction_id": {"mã giao dịch bán"},
            "subscriber_id": {"mã thuê bao bán"},
            "service": {"dịch vụ"},
            "service_type": {"loại hình"},
            "contract_type": {"loại hđ", "loại hợp đồng"},
            "installation_type": {"kiểu lắp đặt", "kiểu lđ"},
            "channel_type": {"loại kênh"},
            "vip_status": {"vip xử lý"},
            "subscriber_name": {"tên thuê bao"},
            "customer_name": {"tên kh", "tên khách hàng"},
            "labor_address": {"địa chỉ lđ", "địa chỉ lao động"},
            "labor_province": {"tỉnh lđ", "tỉnh lao động"},
        }
        for row_index in range(await rows.count()):
            cell_data = await rows.nth(row_index).locator("td").evaluate_all(
                """cells => cells.map(cell => ({
                    text: cell.innerText,
                    label: cell.getAttribute('aria-label') || ''
                }))"""
            )
            cells = [cell["text"] for cell in cell_data]
            aria_headers = [
                normalize(cell["label"]).partition("column header ")[2]
                for cell in cell_data
            ]
            # Frozen columns split the row across tables. In that layout DOM
            # positions cannot be used to fill gaps in the column labels.
            positional = not any(aria_headers) and len(cells) - len(headers) in (0, 1)
            offset = len(cells) - len(headers) if positional else 0
            record: dict[str, str] = {}
            raw: dict[str, str] = {}
            for index, value in enumerate(cells):
                header_index = index - offset
                header = aria_headers[index]
                if positional and 0 <= header_index < len(headers):
                    header = headers[header_index]
                if not header:
                    continue
                raw[header] = value.strip()
                for key, names in aliases.items():
                    if header in names:
                        record[key] = value.strip()
            # Survey/work-order tickets may legitimately have no subscriber
            # code. The transaction id is sufficient to identify them.
            if record.get("transaction_id"):
                record.setdefault("subscriber_id", "")
                record.setdefault("service", "")
                ticket = Ticket(raw=raw, **record)
                contract_type = _contract_type_from_api(
                    self._ticket_response_payload, ticket
                )
                if contract_type:
                    ticket = replace(ticket, contract_type=contract_type)
                installation_type = _installation_type_from_api(
                    self._ticket_response_payload, ticket
                )
                if installation_type:
                    ticket = replace(ticket, installation_type=installation_type)
                metadata = _ticket_metadata_from_api(
                    self._ticket_response_payload, ticket
                )
                ticket = replace(
                    ticket,
                    subscriber_name=(
                        ticket.subscriber_name or metadata["subscriber_name"]
                    ),
                    customer_name=ticket.customer_name or metadata["customer_name"],
                    notes=ticket.notes or metadata["notes"],
                    labor_address=ticket.labor_address or metadata["labor_address"],
                    connection_address=(
                        ticket.connection_address or metadata["connection_address"]
                    ),
                    labor_province=(
                        ticket.labor_province or metadata["labor_province"]
                    ),
                    channel_type=ticket.channel_type or metadata["channel_type"],
                )
                result.append(ticket)
        return result

    async def _ticket_row(self, ticket: Ticket) -> Locator:
        grid = await self._main_grid()
        rows = grid.locator(".e-gridcontent tr.e-row")
        matching_rows: list[Locator] = []
        for index in range(await rows.count()):
            row = rows.nth(index)
            if await _row_matches_ticket(row, ticket):
                matching_rows.append(row)
        if matching_rows:
            occurrence = self._ticket_occurrence_hints.get(ticket.key, 0)
            if occurrence < len(matching_rows):
                return matching_rows[occurrence]
            return matching_rows[0]
        raise RuntimeError(f"Không còn thấy phiếu {ticket.key} trên trang")

    async def _detail_value(self, label: str) -> str:
        """Read an exact field from OneBSS's selected-ticket detail form.

        OneBSS has changed the markup of the detail form independently from
        its visible field captions. Keep the old fast path, then locate the
        caption and its associated control structurally instead of assuming
        every field is an ``.info-row .key input``.
        """
        assert self.page
        aliases = {
            "tên kh": {"tên kh", "tên khách hàng"},
            "tên tb": {"tên tb", "tên thuê bao"},
        }
        accepted_labels = aliases.get(normalize(label), {normalize(label)})
        rows = self.page.locator("#frmGiaoViecVIP .info-row")
        for index in range(await rows.count()):
            row = rows.nth(index)
            keys = row.locator(".key")
            if not await keys.count() or not await row.is_visible():
                continue
            if normalize(await keys.first.inner_text()) not in accepted_labels:
                continue
            field = row.locator("input")
            if await field.count():
                return (await field.first.input_value()).strip()

        # Current OneBSS markup may use labels/form groups without the legacy
        # .info-row/.key classes. Match the full caption (not a substring) and
        # read only a control associated with that caption. This also supports
        # textarea/select and non-input read-only fields.
        try:
            value = await self.page.locator("#frmGiaoViecVIP").evaluate(
                """(root, expectedLabels) => {
                    const clean = value => (value || '').normalize('NFC')
                        .replace(/\\s+/g, ' ').trim().toLocaleLowerCase('vi-VN')
                        .replace(/[：:]$/, '').replace(/\\s*\\(\\*\\)$/, '')
                        .replace(/\\s*\\*$/, '').trim();
                    const expected = new Set(expectedLabels.map(clean));
                    const controls = 'input, textarea, select, [contenteditable="true"]';
                    const visible = element => {
                        const style = getComputedStyle(element);
                        return style.display !== 'none' && style.visibility !== 'hidden'
                            && element.getClientRects().length > 0;
                    };
                    const read = element => {
                        if (element.matches('select'))
                            return element.selectedOptions[0]?.textContent?.trim() || element.value || '';
                        if (element.matches('[contenteditable="true"]'))
                            return element.innerText?.trim() || '';
                        return (element.value ?? element.innerText ?? element.textContent ?? '').trim();
                    };
                    const allControls = Array.from(root.querySelectorAll(controls)).filter(visible);
                    const controlScore = (caption, control) => {
                        const a = caption.getBoundingClientRect();
                        const b = control.getBoundingClientRect();
                        const horizontalGap = Math.max(0, a.left - b.right, b.left - a.right);
                        const verticalGap = Math.max(0, a.top - b.bottom, b.top - a.bottom);
                        const centerY = Math.abs((a.top + a.bottom) / 2 - (b.top + b.bottom) / 2);
                        return verticalGap * 4 + horizontalGap + centerY * 2;
                    };
                    const candidates = Array.from(root.querySelectorAll('*')).filter(
                        element => visible(element) && !element.querySelector(controls) && expected.has(clean(
                        element.getAttribute('aria-label') || element.innerText || element.textContent
                    ))).sort((left, right) => {
                        const depth = element => {
                            let count = 0;
                            for (let node = element; node; node = node.parentElement) count++;
                            return count;
                        };
                        return depth(right) - depth(left);
                    });
                    for (const caption of candidates) {
                        if (caption.htmlFor) {
                            const linked = root.ownerDocument.getElementById(caption.htmlFor);
                            if (linked && root.contains(linked) && visible(linked)) return read(linked);
                        }
                        let branch = caption;
                        for (let depth = 0; branch && depth < 4; depth++, branch = branch.parentElement) {
                            // Prefer a control in the next sibling or in the
                            // same small field wrapper. Avoid selecting from a
                            // wide row that contains several labeled fields.
                            const siblings = [];
                            for (let node = caption.nextElementSibling; node; node = node.nextElementSibling)
                                siblings.push(node);
                            if (branch !== caption && branch.children.length <= 4)
                                siblings.push(...Array.from(branch.children).filter(node => node !== caption && !caption.contains(node)));
                            const adjacent = siblings.flatMap(node => [
                                ...(node.matches?.(controls) ? [node] : []),
                                ...Array.from(node.querySelectorAll?.(controls) || [])
                            ]).filter(visible);
                            if (adjacent.length === 1) return read(adjacent[0]);
                            const local = Array.from(branch.querySelectorAll(controls)).filter(visible);
                            if (local.length === 1) return read(local[0]);
                        }
                        // Some OneBSS layouts put all captions and controls in
                        // separate sibling columns of one wide row. In that
                        // case the nearest row contains several controls, so
                        // counting controls in the row cannot associate them.
                        // Pick the visually nearest control to the exact
                        // caption (same line/column wins); refuse an ambiguous
                        // tie instead of silently reading another customer's
                        // field.
                        const ranked = allControls
                            .map(control => ({ control, score: controlScore(caption, control) }))
                            .sort((left, right) => left.score - right.score);
                        if (ranked.length) {
                            const [best, next] = ranked;
                            if (best.score <= 160 && (!next || next.score - best.score > 24))
                                return read(best.control);
                        }
                        const next = caption.nextElementSibling;
                        if (next && !next.matches(controls)) {
                            const text = next.innerText?.trim() || next.textContent?.trim() || '';
                            if (text) return text;
                        }
                    }
                    return '';
                }""",
                sorted(accepted_labels),
            )
            if value:
                return str(value).strip()
        except Exception:
            # A missing/temporarily rebuilding detail form is handled by the
            # caller's verification and retry path.
            pass
        return ""

    async def _wait_for_ticket_detail(
        self, ticket: Ticket, *, diagnose: bool = False
    ) -> bool:
        """Wait until the detail form has caught up with the selected grid row."""
        assert self.page
        # Selecting a row starts an asynchronous OneBSS request. The form can
        # still contain the previous ticket while its loading overlay appears.
        await self.page.wait_for_timeout(750)
        try:
            await self.page.wait_for_function(
                """() => !Array.from(document.querySelectorAll('.overlay-common.show'))
                    .some(element => {
                        const style = getComputedStyle(element);
                        return style.display !== 'none' && style.visibility !== 'hidden';
                    })""",
                timeout=8_000,
            )
        except Exception as exc:
            if diagnose:
                print(
                    f"Chẩn đoán chi tiết OneBSS [v5] {ticket.key!r}: "
                    f"không xác nhận được lớp Đang nạp đã đóng ({type(exc).__name__})."
                )
            return False

        expected_transaction = normalize(ticket.transaction_id)
        expected_subscriber_name = _normalize_detail_subscriber_name(ticket.subscriber_name)
        deadline = asyncio.get_running_loop().time() + 8
        shown_transaction = shown_subscriber_name = ""
        while asyncio.get_running_loop().time() < deadline:
            shown_transaction = await self._detail_value("Mã GD bán")
            shown_subscriber_name = await self._detail_value("Tên TB")
            if (
                normalize(shown_transaction) == expected_transaction
                and (
                    not expected_subscriber_name
                    or _normalize_detail_subscriber_name(shown_subscriber_name)
                    == expected_subscriber_name
                )
            ):
                return True
            await self.page.wait_for_timeout(250)
        if diagnose:
            print(
                f"Chẩn đoán chi tiết OneBSS [v5] {ticket.key!r}: "
                f"hết thời gian xác minh form. Mã GD bán mong đợi "
                f"{ticket.transaction_id!r}, đọc được {shown_transaction[:100]!r}. "
                f"Tên thuê bao mong đợi {ticket.subscriber_name[:200]!r}, "
                f"đọc được {shown_subscriber_name[:200]!r}."
            )
        return False

    async def _activate_ticket_detail(self, ticket: Ticket) -> str | None:
        """Activate one exact grid row and retry once if the detail form lags."""
        assert self.page
        last_detail = ("", "")
        for attempt in range(2):
            await self.page.wait_for_function(
                """() => !Array.from(document.querySelectorAll('.overlay-common.show'))
                    .some(element => {
                        const style = getComputedStyle(element);
                        return style.display !== 'none' && style.visibility !== 'hidden';
                    })""",
                timeout=8_000,
            )
            row = await self._ticket_row(ticket)
            cell = row.locator("td.e-rowcell:not(.e-gridchkbox)").first
            if await cell.count():
                await cell.click()
            else:
                await row.click()
            if await self._wait_for_ticket_detail(ticket):
                return None
            last_detail = (
                await self._detail_value("Mã GD bán"),
                await self._detail_value("Tên TB"),
            )
            if attempt == 0:
                await self.page.wait_for_timeout(500)

        shown_transaction, shown_subscriber = last_detail
        return (
            f"OneBSS chưa nạp chi tiết phiếu {ticket.key} sau 2 lần kích hoạt; "
            f"mong đợi Mã GD bán={ticket.transaction_id!r}, "
            f"Tên TB={ticket.subscriber_name!r}; hiện trên form "
            f"Mã GD bán={shown_transaction!r}, Tên TB={shown_subscriber!r}."
        )

    async def _technical_value(self, label: str) -> str:
        """Read one value from the HTML technical-information panel."""
        assert self.page
        labels = self.page.locator(
            "#frmGiaoViecVIP b, #frmGiaoViecVIP strong"
        ).filter(has_text=label)
        for index in range(await labels.count()):
            item = labels.nth(index)
            if not await item.is_visible():
                continue
            shown_label = re.sub(r"[:：\s]+$", "", await item.inner_text())
            if normalize(shown_label) != normalize(label):
                continue
            return await item.evaluate(
                """element => {
                    let value = '';
                    for (let node = element.nextSibling;
                         node && node.nodeName !== 'BR';
                         node = node.nextSibling) {
                        value += node.textContent || '';
                    }
                    if (!value.trim() && element.parentElement) {
                        const parent = element.parentElement;
                        const text = parent.innerText || '';
                        const label = element.innerText || '';
                        if (text.startsWith(label)) value = text.slice(label.length);
                    }
                    return value.replace(/^\\s*[:：]\\s*/, '').trim();
                }"""
            )
        return ""

    async def enrich_ticket_details(
        self,
        tickets: list[Ticket],
        project_rules: list[ProjectRule],
        service_rules: list[ServiceRule] | None = None,
    ) -> list[Ticket]:
        """Attach missing Sheet metadata and project-routing details.

        For project predicates, verify the selected form against the exact
        sale-ticket identity and use its values only; grid/API metadata may be
        stale or belong to another row. Other enrichment can use grid/API
        fallbacks when project identity is not involved.
        If Tỉnh LĐ is blank, derive it only from an explicit province/city in
        Địa chỉ LĐ. Cache detail values by ticket occurrence so repeated
        planning after each batch does not click through the whole grid again.
        """
        assert self.page
        enriched: list[Ticket] = []
        customer_rules = any(
            "customer_name" in rule.match_fields for rule in project_rules
        )
        requires_detail_project_verification = any(
            {"customer_name", "subscriber_name"}.intersection(rule.match_fields)
            for rule in project_rules
        )
        channel_services = {
            normalize(rule.service)
            for rule in (service_rules or [])
            if "loai kenh" in unaccent(rule.condition)
        }
        linked_service_tickets: set[str] = set()
        for ticket in tickets:
            try:
                rule = match_rule(service_rules or [], ticket)
            except RuleError:
                continue
            if normalize(rule.service_group) in {normalize("Mega LT"), normalize("Mega NT")}:
                linked_service_tickets.add(ticket.key)
        for ticket in tickets:
            if not ticket.labor_province:
                ticket = replace(
                    ticket,
                    labor_province=_province_from_address(ticket.labor_address),
                )
            visible_names = " ".join(
                value for value in (ticket.customer_name, ticket.subscriber_name) if value
            )
            matching_routed_rules = [
                rule for rule in project_rules
                if rule.route_field
                and unaccent(rule.contains) in unaccent(visible_names)
            ]
            matching_note_rules = [
                rule for rule in project_rules
                if any(field == "notes" for field, _ in rule.required_contains)
                and unaccent(rule.contains) in unaccent(visible_names)
            ]
            needs_customer = customer_rules and not ticket.customer_name
            needs_subscriber = not ticket.subscriber_name
            route_resolves = any(
                unaccent(location) in unaccent(getattr(ticket, route_field, ""))
                for rule in matching_routed_rules
                for route_field in (
                    (rule.route_field, "labor_province")
                    if rule.route_field == "labor_address"
                    else (rule.route_field,)
                )
                for route in rule.routes
                for location in route.locations
            )
            needs_address = (
                any(
                    rule.route_field == "labor_address"
                    for rule in matching_routed_rules
                )
                and not route_resolves
            )
            needs_notes = bool(matching_note_rules) and not ticket.notes
            needs_channel = (
                normalize(ticket.service) in channel_services
                and not ticket.channel_type
            )
            needs_connection_reference = (
                ticket.key in linked_service_tickets
                and not ticket.connection_reference
            )
            if (
                not requires_detail_project_verification
                and not needs_customer
                and not needs_subscriber
                and not needs_address
                and not needs_notes
                and not needs_channel
                and not needs_connection_reference
            ):
                enriched.append(ticket)
                continue
            cached = self._ticket_details.get(ticket.key)
            if cached is None:
                row = await self._ticket_row(ticket)
                await row.click()
                # The row identity is exact, but its detail panel updates
                # asynchronously. Confirm the form itself before trusting any
                # project fields; a non-empty Tên KH alone may be stale.
                row_matches = await _row_matches_ticket(row, ticket)
                if requires_detail_project_verification and not row_matches:
                    print(
                        f"Chẩn đoán chi tiết OneBSS [v5] {ticket.key!r}: "
                        "dòng danh sách không còn khớp Mã GD bán và Mã thuê bao bán sau khi bấm."
                    )
                details_match = (
                    row_matches and await self._wait_for_ticket_detail(
                        ticket, diagnose=requires_detail_project_verification
                    )
                )
                customer_name = ""
                subscriber_name = ""
                notes = ""
                labor_address = ""
                connection_address = ""
                connection_reference = ""
                channel_type = ticket.channel_type
                if details_match:
                    if needs_channel:
                        channel_type = await self._technical_value("Loại kênh")
                    if needs_connection_reference:
                        connection_reference = await self._technical_value("Hướng kết nối")
                    # OneBSS populates the detail form asynchronously after
                    # selection. Poll the actual Tên KH field instead of
                    # assuming one fixed delay is sufficient.
                    customer_deadline = asyncio.get_running_loop().time() + 6
                    while asyncio.get_running_loop().time() < customer_deadline:
                        customer_name = await self._detail_value("Tên KH")
                        if customer_name:
                            break
                        await self.page.wait_for_timeout(300)
                    if requires_detail_project_verification and not customer_name:
                        print(
                            f"Chẩn đoán chi tiết OneBSS [v5] {ticket.key!r}: "
                            "đã xác minh đúng form, nhưng ô Tên khách hàng vẫn trống "
                            "sau 6 giây đọc lại."
                        )
                # A customer name from the grid/API/pending-project cache is
                # not authoritative when the selected row could not be
                # validated. In particular, never let it trigger a project
                # override for a different ticket.
                if requires_detail_project_verification and not details_match:
                    customer_name = ""
                    subscriber_name = ""
                    notes = ""
                    labor_address = ""
                    connection_address = ""
                elif requires_detail_project_verification:
                    # Project predicates must use values read from the verified
                    # selected form, never fall back to API/grid/pending data.
                    subscriber_name = await self._detail_value("Tên TB")
                    notes = await self._detail_value("Ghi chú")
                    labor_address = await self._detail_value("Địa chỉ LĐ")
                    connection_address = ticket.connection_address
                    connection_reference = (
                        connection_reference or ticket.connection_reference
                    )
                else:
                    customer_name = customer_name or ticket.customer_name
                    subscriber_name = (
                        subscriber_name
                        or (await self._detail_value("Tên TB") if details_match else "")
                        or ticket.subscriber_name
                    )
                    notes = notes or (
                        await self._detail_value("Ghi chú") if details_match else ""
                    ) or ticket.notes
                    labor_address = labor_address or (
                        await self._detail_value("Địa chỉ LĐ") if details_match else ""
                    ) or ticket.labor_address
                    connection_address = ticket.connection_address
                    if details_match:
                        connection_reference = (
                            connection_reference or await self._technical_value("Hướng kết nối")
                            if ticket.key in linked_service_tickets else ""
                        )
                    else:
                        connection_reference = ticket.connection_reference
                labor_province = ticket.labor_province or _province_from_address(
                    labor_address
                )
                channel_type = channel_type or ticket.channel_type
                cached = (
                    customer_name,
                    subscriber_name,
                    notes,
                    labor_address,
                    connection_address,
                    connection_reference,
                    labor_province,
                    channel_type,
                )
                if not requires_detail_project_verification or (details_match and customer_name):
                    self._ticket_details[ticket.key] = cached
            (
                customer_name,
                subscriber_name,
                notes,
                labor_address,
                connection_address,
                connection_reference,
                labor_province,
                channel_type,
            ) = cached
            enriched.append(
                replace(
                    ticket,
                    customer_name=customer_name,
                    subscriber_name=subscriber_name,
                    notes=notes,
                    labor_address=labor_address,
                    connection_address=connection_address,
                    connection_reference=connection_reference,
                    labor_province=labor_province,
                    channel_type=channel_type,
                )
            )
        return enriched

    async def refresh_tickets(self) -> None:
        """Reload the server-side list of tickets that are still unassigned."""
        assert self.page
        await _close_assignment_dialogs(self.page)
        action = await _visible(
            self.page.locator("#frmGiaoViecVIP .list-actions-top a", has_text="Lấy thông tin")
        )
        async with self.page.expect_response(
            lambda response: "giaoviec-vip/sp_khdn_lay_phieu_vip_v2" in response.url
            and response.status == 200,
            timeout=self.session.config.timeout_ms,
        ) as response_info:
            await action.click()
        await self._remember_ticket_response(await response_info.value)
        await self.page.wait_for_timeout(750)
        await self.page.wait_for_function(
            """() => !Array.from(document.querySelectorAll('.overlay-common.show'))
                .some(element => {
                    const style = getComputedStyle(element);
                    return style.display !== 'none' && style.visibility !== 'hidden';
                })"""
        )
        await self._main_grid()
        await self.ensure_main_grid_page_size(self._page_size)

    async def assign(self, assignments: list[Assignment]) -> None:
        """Assign a batch, reopening the popup once if its Vue state is broken."""
        try:
            for popup_attempt in range(2):
                try:
                    await self._assign_once(assignments)
                    return
                except AssignmentPopupError:
                    await _close_assignment_dialogs(self.page)
                    if popup_attempt:
                        raise
                    await self.page.wait_for_timeout(500)
        finally:
            for assignment in assignments:
                self._ticket_occurrence_hints.pop(assignment.ticket.key, None)

    async def _select_single_assignee(self, assignee: str) -> Locator:
        """Select one employee and commit the configured task in the open popup."""
        assert self.page
        last_error: Exception | None = None
        for _attempt in range(1, 4):
            try:
                dialog, employee_grid = await _visible_employee_grid(
                    self.page, self.session.config.timeout_ms
                )
                name_filter = employee_grid.locator(
                    ".e-filterbar input.e-input"
                ).nth(1)
                await name_filter.fill(unicodedata.normalize("NFC", assignee))
                await name_filter.press("Enter")
                dialog, employee_grid = await _visible_employee_grid(
                    self.page, self.session.config.timeout_ms
                )
                employee_rows = employee_grid.locator(".e-gridcontent tr.e-row")
                await _row_with_normalized_text(
                    employee_rows, assignee, self.session.config.timeout_ms
                )
                if not await _row_has_selected_task(
                    employee_rows, assignee, self.session.config.task
                ):
                    row = await _row_with_normalized_text(
                        employee_rows, assignee, self.session.config.timeout_ms
                    )
                    task_control = row.locator(".vue-treeselect__control").first
                    await task_control.wait_for(state="visible", timeout=5_000)
                    await task_control.click()
                    row = await _row_with_normalized_text(
                        employee_rows, assignee, self.session.config.timeout_ms
                    )
                    tree_input = row.locator(".vue-treeselect__input").first
                    await tree_input.wait_for(state="visible", timeout=5_000)
                    portal = self.page.locator(
                        ".vue-treeselect__portal-target.vue-treeselect--open"
                    )
                    await portal.first.wait_for(state="attached", timeout=5_000)
                    await tree_input.fill(self.session.config.task)
                    task_label = await _visible(
                        portal.get_by_text(self.session.config.task, exact=True),
                        timeout_ms=8_000,
                    )
                    await task_label.click()
                deadline = asyncio.get_running_loop().time() + 8
                while asyncio.get_running_loop().time() < deadline:
                    dialog, employee_grid = await _visible_employee_grid(
                        self.page, self.session.config.timeout_ms
                    )
                    employee_rows = employee_grid.locator(".e-gridcontent tr.e-row")
                    if await _row_has_selected_task(
                        employee_rows, assignee, self.session.config.task
                    ):
                        return dialog
                    await asyncio.sleep(0.25)
                raise RuntimeError("Nhiệm vụ chưa xuất hiện trên dòng nhân viên")
            except Exception as error:
                last_error = error
                await _dismiss_task_dropdown_if_open(self.page)
                await self.page.wait_for_timeout(500)
        raise AssignmentPopupError(
            f"Không chọn được nhiệm vụ cho {assignee} sau 3 lần thử: {last_error}"
        ) from last_error

    async def _save_and_send_sms(self, dialog: Locator) -> None:
        assert self.page
        await _click_dialog_action(dialog, "Ghi lại")
        await self.page.wait_for_timeout(750)
        await self.page.wait_for_function(
            "() => !document.querySelector('.overlay-common.show')"
        )
        await _click_dialog_action(dialog, "Gửi SMS")
        confirmation = await _visible(
            self.page.locator(".el-message-box__wrapper").filter(
                has_text="Bạn có chắc chắn gửi SMS"
            )
        )
        confirm_button = await _visible(
            confirmation.locator("button").filter(has_text="OK")
        )
        await confirm_button.click()
        await confirmation.wait_for(state="hidden")

    async def _filter_main_grid_ticket(self, ticket: Ticket) -> Locator:
        """Filter the Tất cả grid to one exact transaction/subscriber pair."""
        assert self.page
        await self.clear_main_grid_filters()
        grid = await self._main_grid()
        inputs = grid.locator(".e-filterbar input.e-input")
        if await inputs.count() < 2:
            raise RuntimeError("Không tìm thấy ô lọc Mã giao dịch/Mã thuê bao")
        await inputs.nth(0).fill(ticket.transaction_id)
        await inputs.nth(0).press("Enter")
        await self.page.wait_for_timeout(700)
        if ticket.subscriber_id:
            grid = await self._main_grid()
            inputs = grid.locator(".e-filterbar input.e-input")
            await inputs.nth(1).fill(ticket.subscriber_id)
            await inputs.nth(1).press("Enter")
            await self.page.wait_for_timeout(700)
        return await self._ticket_row(ticket)

    async def confirm_no_assignee(self, ticket: Ticket) -> bool:
        """Find an unassigned occurrence among OneBSS rows sharing one ticket key."""
        assert self.page
        try:
            await _close_assignment_dialogs(self.page)
            await self.ensure_assignment_filters("Tất cả")
            await self.clear_main_grid_filters()
            await self.refresh_tickets()
            await self._filter_main_grid_ticket(ticket)
            grid = await self._main_grid()
            action = await _visible(self.page.locator(
                "#frmGiaoViecVIP .list-actions-top a", has_text="Giao việc"
            ))
            grid = await self._main_grid()
            rows = grid.locator(".e-gridcontent tr.e-row")
            matching_indexes = []
            for index in range(await rows.count()):
                if await _row_matches_ticket(rows.nth(index), ticket):
                    matching_indexes.append(index)
            if not matching_indexes:
                raise RuntimeError(f"Không còn thấy phiếu {ticket.key} trên OneBSS")

            uncertain = False
            for occurrence, row_index in enumerate(matching_indexes):
                grid = await self._main_grid()
                await _set_grid_row_selection(grid, [])
                rows = grid.locator(".e-gridcontent tr.e-row")
                row = rows.nth(row_index)
                cell = row.locator("td.e-rowcell:not(.e-gridchkbox)").first
                await (cell if await cell.count() else row).click()
                if not await self._wait_for_ticket_detail(ticket):
                    uncertain = True
                    continue
                grid = await self._main_grid()
                rows = grid.locator(".e-gridcontent tr.e-row")
                row = rows.nth(row_index)
                await _set_grid_row_selection(
                    grid, [await _visible_grid_row_index(row)]
                )
                await self.page.wait_for_timeout(750)
                await self.page.wait_for_function("""() => !Array.from(
                    document.querySelectorAll('.overlay-common.show')
                ).some(el => getComputedStyle(el).display !== 'none' &&
                             getComputedStyle(el).visibility !== 'hidden')""")
                action = await _visible(self.page.locator(
                    "#frmGiaoViecVIP .list-actions-top a", has_text="Giao việc"
                ))
                await action.click()
                dialog, _ = await _visible_employee_grid(
                    self.page, self.session.config.timeout_ms
                )
                selected = " ".join(await dialog.locator(".e-grid").first.locator(
                    ".e-gridcontent tr.e-row").all_inner_texts())
                if ticket.transaction_id not in selected or (
                    ticket.subscriber_id and ticket.subscriber_id not in selected
                ):
                    uncertain = True
                    await _close_assignment_dialogs(self.page)
                    continue
                assigned = await _visible_assigned_grid(
                    dialog, self.session.config.timeout_ms
                )
                await _wait_assigned_grid_ready(
                    assigned, self.session.config.timeout_ms
                )
                is_empty = bool(await assigned.evaluate("""grid => {
                    const content = grid.querySelector('.e-gridcontent');
                    return !!content && !!content.querySelector('.e-emptyrow') &&
                        !content.querySelector('tr.e-row, tr.e-groupcaptionrow, tr.e-captionrow');
                }"""))
                await _close_assignment_dialogs(self.page)
                if is_empty:
                    self._ticket_occurrence_hints[ticket.key] = occurrence
                    return True
            if uncertain:
                raise RuntimeError("OneBSS chưa xác nhận được người nhận của mọi dòng trùng mã")
            self._ticket_occurrence_hints.pop(ticket.key, None)
            return False
        finally:
            await _close_assignment_dialogs(self.page)
            await self.clear_main_grid_filters()
            await self.ensure_unassigned_filters()
            await self.refresh_tickets()

    async def reassign(
        self, ticket: Ticket, previous_assignee: str, new_assignee: str
    ) -> None:
        """Replace one existing employee while preserving all other assignees."""
        assert self.page
        mutation_started = False
        old_removal_verified = False
        for popup_attempt in range(2):
            try:
                await _close_assignment_dialogs(self.page)
                await self.ensure_assignment_filters("Tất cả")
                await self.clear_main_grid_filters()
                await self.refresh_tickets()
                grid = await self._main_grid()
                await _set_grid_row_selection(grid, [])
                row = await self._filter_main_grid_ticket(ticket)
                # As in normal batch assignment, clicking the row is required
                # for OneBSS to load the detail panel and initialize the
                # assignment form. Checkbox-only selection can open a popup
                # with stale/missing ticket details.
                data_cell = row.locator("td.e-rowcell:not(.e-gridchkbox)").first
                if await data_cell.count():
                    await data_cell.click()
                else:
                    await row.click()
                if not await self._wait_for_ticket_detail(ticket):
                    raise AssignmentPopupError(
                        f"OneBSS chưa nạp chi tiết đúng phiếu {ticket.key}; "
                        "đã dừng trước khi mở popup giao lại"
                    )
                grid = await self._main_grid()
                row = await self._ticket_row(ticket)
                await _set_grid_row_selection(
                    grid, [await _visible_grid_row_index(row)]
                )
                await self.page.wait_for_timeout(750)
                await self.page.wait_for_function(
                    """() => !Array.from(document.querySelectorAll(
                        '.overlay-common.show'
                      )).some(element => {
                        const style = getComputedStyle(element);
                        return style.display !== 'none' && style.visibility !== 'hidden';
                      })"""
                )
                action = await _visible(
                    self.page.locator(
                        "#frmGiaoViecVIP .list-actions-top a", has_text="Giao việc"
                    )
                )
                await action.click()
                dialog, _employee_grid = await _visible_employee_grid(
                    self.page, self.session.config.timeout_ms
                )
                selected_rows = dialog.locator(".e-grid").first.locator(
                    ".e-gridcontent tr.e-row"
                )
                selected_text = " ".join(await selected_rows.all_inner_texts())
                if ticket.transaction_id not in selected_text or (
                    ticket.subscriber_id and ticket.subscriber_id not in selected_text
                ):
                    raise AssignmentPopupError(
                        "Phiếu trong popup không khớp lệnh giao lại"
                    )

                assigned_grid = await _visible_assigned_grid(
                    dialog, self.session.config.timeout_ms
                )
                await _wait_assigned_grid_ready(assigned_grid, self.session.config.timeout_ms)
                assigned_rows = assigned_grid.locator(".e-gridcontent tr.e-row")
                snapshot = await _assigned_row_snapshot(assigned_rows)
                normalized_new = normalize(new_assignee)
                normalized_previous = normalize(previous_assignee)
                has_new = any(
                    item["visible"] and normalized_new in normalize(item["text"])
                    for item in snapshot
                )
                has_previous = any(
                    item["visible"]
                    and normalized_previous in normalize(item["text"])
                    for item in snapshot
                )

                if has_previous:
                    old_row = await _assigned_row_with_name(
                        assigned_rows, previous_assignee, self.session.config.timeout_ms
                    )
                    # The red X is a div.btn-danger on the current OneBSS UI,
                    # not a native button. Keep fallbacks for older versions.
                    remove = old_row.locator(
                        ".btn-danger, button, a, input[type='button']"
                    ).last
                    if not await remove.count():
                        raise RuntimeError(
                            f"Không tìm thấy nút Xóa của {previous_assignee}"
                        )
                    mutation_started = True
                    await remove.click()
                    # Some OneBSS versions ask for confirmation, others delete
                    # immediately. Accept only a currently visible confirmation.
                    await self.page.wait_for_timeout(300)
                    confirms = self.page.locator(".el-message-box__wrapper")
                    for index in range(await confirms.count()):
                        confirm = confirms.nth(index)
                        if not await confirm.is_visible():
                            continue
                        ok = confirm.locator("button", has_text="OK")
                        if await ok.count():
                            await ok.last.click()
                            await confirm.wait_for(state="hidden")
                            break
                    # Deletion is a separate OneBSS operation. Never add the
                    # replacement until the old row has actually disappeared.
                    deadline = asyncio.get_running_loop().time() + 10
                    while asyncio.get_running_loop().time() < deadline:
                        dialog, _employee_grid = await _visible_employee_grid(
                            self.page, self.session.config.timeout_ms
                        )
                        assigned_grid = await _visible_assigned_grid(
                            dialog, self.session.config.timeout_ms
                        )
                        assigned_rows = assigned_grid.locator(
                            ".e-gridcontent tr.e-row"
                        )
                        if not await _assigned_name_count(
                            assigned_rows, previous_assignee
                        ):
                            break
                        await self.page.wait_for_timeout(250)
                    else:
                        raise RuntimeError(
                            f"OneBSS chưa xóa {previous_assignee}; không thêm người mới"
                        )

                    # A row disappearing in the popup can be an optimistic UI
                    # update. Reopen the ticket and verify the persisted state
                    # before making any change to the replacement employee.
                    await _close_assignment_dialogs(self.page)
                    await self._verify_reassignment_after_reload(
                        ticket, previous_assignee, new_assignee,
                        require_new=False,
                    )
                    old_removal_verified = True
                    if popup_attempt:
                        raise ReassignmentVerificationError(
                            "Không thể mở lại phiếu an toàn sau khi xóa người cũ."
                        )
                    continue

                if not has_new and not old_removal_verified:
                    raise RuntimeError(
                        f"Không xác định được người nhận cũ {previous_assignee} "
                        "trên OneBSS; dừng để đối soát trước khi giao người mới"
                    )
                if not has_new:
                    dialog = await self._select_single_assignee(new_assignee)
                    mutation_started = True
                    await self._save_and_send_sms(dialog)

                # Treat reassignment as successful only when the live lower
                # grid contains the replacement exactly once and no old row.
                deadline = asyncio.get_running_loop().time() + 10
                while asyncio.get_running_loop().time() < deadline:
                    dialog, _employee_grid = await _visible_employee_grid(
                        self.page, self.session.config.timeout_ms
                    )
                    assigned_grid = await _visible_assigned_grid(
                        dialog, self.session.config.timeout_ms
                    )
                    assigned_rows = assigned_grid.locator(
                        ".e-gridcontent tr.e-row"
                    )
                    old_count = await _assigned_name_count(
                        assigned_rows, previous_assignee
                    )
                    new_count = await _assigned_name_count(
                        assigned_rows, new_assignee
                    )
                    if old_count == 0 and new_count == 1:
                        break
                    await self.page.wait_for_timeout(250)
                else:
                    raise RuntimeError(
                        "OneBSS chưa xác nhận giao lại: "
                        f"{previous_assignee}={old_count}, {new_assignee}={new_count}"
                    )
                await _close_assignment_dialogs(self.page)
                await self._verify_reassignment_after_reload(
                    ticket, previous_assignee, new_assignee
                )
                return
            except ReassignmentVerificationError:
                # The save/SMS step already ran. Never retry it automatically:
                # that could send duplicate SMS or add a second assignee.
                raise
            except Exception as error:
                await _close_assignment_dialogs(self.page)
                if mutation_started:
                    raise ReassignmentVerificationError(
                        f"Chưa xác minh được giao lại {ticket.key}; "
                        f"cần đối soát OneBSS trước khi thử lại: {error}"
                    ) from error
                if popup_attempt:
                    raise RuntimeError(
                        f"Không giao lại được phiếu {ticket.key}: {error}"
                    ) from error
                await self.page.wait_for_timeout(600)

    async def _verify_reassignment_after_reload(
        self, ticket: Ticket, previous_assignee: str, new_assignee: str,
        *, require_new: bool = True,
    ) -> None:
        """Confirm the new assignee from a newly opened OneBSS assignment dialog.

        The first dialog can retain optimistic client-side rows after saving.
        Closing it, refreshing the ticket grid, and opening a fresh dialog forces
        OneBSS to provide the persisted assignment state before we update Sheet
        or the local ledger.
        """
        assert self.page
        try:
            await _close_assignment_dialogs(self.page)
            await self.ensure_assignment_filters("Tất cả")
            await self.refresh_tickets()
            grid = await self._main_grid()
            await _set_grid_row_selection(grid, [])
            row = await self._filter_main_grid_ticket(ticket)
            data_cell = row.locator("td.e-rowcell:not(.e-gridchkbox)").first
            if await data_cell.count():
                await data_cell.click()
            else:
                await row.click()
            if not await self._wait_for_ticket_detail(ticket):
                raise RuntimeError("OneBSS chưa nạp chi tiết đúng phiếu cần xác minh")
            grid = await self._main_grid()
            row = await self._ticket_row(ticket)
            await _set_grid_row_selection(grid, [await _visible_grid_row_index(row)])
            await self.page.wait_for_timeout(750)
            await self.page.wait_for_function(
                """() => !Array.from(document.querySelectorAll(
                    '.overlay-common.show'
                  )).some(element => {
                    const style = getComputedStyle(element);
                    return style.display !== 'none' && style.visibility !== 'hidden';
                  })"""
            )
            action = await _visible(
                self.page.locator(
                    "#frmGiaoViecVIP .list-actions-top a", has_text="Giao việc"
                )
            )
            await action.click()
            dialog, _employee_grid = await _visible_employee_grid(
                self.page, self.session.config.timeout_ms
            )
            selected_rows = dialog.locator(".e-grid").first.locator(
                ".e-gridcontent tr.e-row"
            )
            selected_text = " ".join(await selected_rows.all_inner_texts())
            if ticket.transaction_id not in selected_text or (
                ticket.subscriber_id and ticket.subscriber_id not in selected_text
            ):
                raise RuntimeError("Phiếu trong hộp xác minh không khớp mã cần giao lại")

            assigned_grid = await _visible_assigned_grid(
                dialog, self.session.config.timeout_ms
            )
            await _wait_assigned_grid_ready(assigned_grid, self.session.config.timeout_ms)
            assigned_rows = assigned_grid.locator(".e-gridcontent tr.e-row")
            deadline = asyncio.get_running_loop().time() + 8
            old_count = new_count = -1
            while asyncio.get_running_loop().time() < deadline:
                old_count = await _assigned_name_count(
                    assigned_rows, previous_assignee
                )
                new_count = await _assigned_name_count(assigned_rows, new_assignee)
                if old_count == 0 and (not require_new or new_count == 1):
                    await _close_assignment_dialogs(self.page)
                    return
                await self.page.wait_for_timeout(250)
            raise RuntimeError(
                f"đọc lại OneBSS vẫn thấy {previous_assignee}={old_count}, "
                f"{new_assignee}={new_count}"
            )
        except Exception as error:
            try:
                await _close_assignment_dialogs(self.page)
            except Exception:
                pass
            raise ReassignmentVerificationError(
                f"Giao lại {ticket.transaction_id} chưa được xác minh sau khi tải lại: {error}. "
                "Google Sheet và sổ giao chưa được cập nhật; cần kiểm tra OneBSS trước khi thử lại."
            ) from error

    async def _assign_once(self, assignments: list[Assignment]) -> None:
        if not assignments:
            return
        assert self.page
        assignees = assignments[0].assignees
        if any(item.assignees != assignees for item in assignments):
            raise ValueError("Một lô chỉ được chứa cùng danh sách người nhận")

        # A successful save/SMS can still leave the Syncfusion dialog mounted
        # for a moment. Never let that stale dialog cover the next batch.
        await _close_assignment_dialogs(self.page)

        # Clear selections left by detail reads, then activate the first
        # intended ticket to initialize OneBSS's assignment date and form.
        grid = await self._main_grid()
        await _set_grid_row_selection(grid, [])

        first_ticket = assignments[0].ticket
        detail_error = await self._activate_ticket_detail(first_ticket)
        if detail_error:
            raise TicketDetailNotLoadedError(
                f"{detail_error} Đã dừng trước khi mở popup giao việc."
            )

        # Reacquire the grid after OneBSS updates the detail panel, then set
        # the exact batch selection. Clicking the first row may itself toggle
        # row selection, so never rely on that incidental state.
        grid = await self._main_grid()

        row_indexes = []
        for assignment in assignments:
            row = await self._ticket_row(assignment.ticket)
            row_indexes.append(await _visible_grid_row_index(row))
        await _set_grid_row_selection(grid, row_indexes)

        # Refuse to click through an open filter/loading overlay. Clicking the
        # action with force here could assign a stale or unintended selection.
        # Row-selection updates create the loading overlay asynchronously, so
        # give it time to appear before waiting for its removal.
        await self.page.wait_for_timeout(750)
        await self.page.wait_for_function(
            """() => !Array.from(document.querySelectorAll(
                '.overlay-common.show'
              )).some(element => {
                const style = getComputedStyle(element);
                return style.display !== 'none' && style.visibility !== 'hidden';
              })"""
        )

        action = await _visible(
            self.page.locator("#frmGiaoViecVIP .list-actions-top a", has_text="Giao việc")
        )
        await action.click()
        try:
            dialog, employee_grid = await _visible_employee_grid(
                self.page, self.session.config.timeout_ms
            )
        except Exception as error:
            raise AssignmentPopupError(
                f"Popup Giao việc không tải được bảng nhân viên: {error}"
            ) from error
        selected_rows = dialog.locator(".e-grid").first.locator(".e-gridcontent tr.e-row")
        selected_texts = await selected_rows.all_inner_texts()
        expected = {
            (item.ticket.transaction_id, item.ticket.subscriber_id) for item in assignments
        }
        matched = {
            pair for pair in expected
            if any(pair[0] in text and pair[1] in text for text in selected_texts)
        }
        if len(selected_texts) != len(assignments) or matched != expected:
            raise AssignmentPopupError(
                "Danh sách phiếu trong popup không khớp lô dự kiến; đã hủy để tránh giao trùng"
            )
        employee_rows = employee_grid.locator(".e-gridcontent tr.e-row")
        # The dialog shell is displayed before its employee API/render is
        # complete. Do not treat that temporary empty grid as "not found".
        await employee_rows.first.wait_for(state="visible")

        for assignee_index, assignee in enumerate(assignees):
            last_error: Exception | None = None
            for _attempt in range(1, 4):
                checkbox_dispatched = False
                try:
                    # Every failed tree interaction can re-render the whole
                    # employee grid. Reacquire the grid, filter and rows on
                    # every attempt instead of reusing stale Vue state.
                    dialog, employee_grid = await _visible_employee_grid(
                        self.page, self.session.config.timeout_ms
                    )
                    employee_rows = employee_grid.locator(".e-gridcontent tr.e-row")
                    name_filter = employee_grid.locator(
                        ".e-filterbar input.e-input"
                    ).nth(1)
                    await name_filter.fill(unicodedata.normalize("NFC", assignee))
                    await name_filter.press("Enter")
                    # Filtering replaces the dialog/grid subtree. Reacquire
                    # both before locating and typing into the task control.
                    dialog, employee_grid = await _visible_employee_grid(
                        self.page, self.session.config.timeout_ms
                    )
                    employee_rows = employee_grid.locator(".e-gridcontent tr.e-row")
                    await _row_with_normalized_text(
                        employee_rows, assignee, self.session.config.timeout_ms
                    )
                    # The previous attempt may actually have selected the task
                    # before Vue detached its DOM. Treat verified state as
                    # success instead of clicking again.
                    if await _row_has_selected_task(
                        employee_rows, assignee, self.session.config.task
                    ):
                        last_error = None
                        break
                    row = await _row_with_normalized_text(
                        employee_rows, assignee, self.session.config.timeout_ms
                    )
                    task_control = row.locator(".vue-treeselect__control").first
                    await task_control.wait_for(state="visible", timeout=5_000)
                    await task_control.click()
                    row = await _row_with_normalized_text(
                        employee_rows, assignee, self.session.config.timeout_ms
                    )
                    tree_input = row.locator(".vue-treeselect__input").first
                    await tree_input.wait_for(state="visible", timeout=5_000)
                    portal = self.page.locator(
                        ".vue-treeselect__portal-target.vue-treeselect--open"
                    )
                    await portal.first.wait_for(state="attached", timeout=5_000)
                    await tree_input.fill(self.session.config.task)
                    # Typing filters the tree to the exact task.
                    task_label = await _visible(
                        portal.get_by_text(self.session.config.task, exact=True),
                        timeout_ms=8_000,
                    )
                    # Click the visible result. Enter on the transient tree
                    # input was unreliable in the 0.9.109 video: the menu
                    # stayed open and the selected-task value never committed.
                    await task_label.click()
                    deadline = asyncio.get_running_loop().time() + 8
                    while asyncio.get_running_loop().time() < deadline:
                        dialog, employee_grid = await _visible_employee_grid(
                            self.page, self.session.config.timeout_ms
                        )
                        employee_rows = employee_grid.locator(
                            ".e-gridcontent tr.e-row"
                        )
                        if await _row_has_selected_task(
                            employee_rows, assignee, self.session.config.task
                        ):
                            checkbox_dispatched = True
                            break
                        await asyncio.sleep(0.25)
                    else:
                        raise RuntimeError("Nhiệm vụ chưa xuất hiện trên dòng nhân viên")
                    last_error = None
                    break
                except Exception as error:
                    last_error = error
                    if checkbox_dispatched:
                        # Do not re-filter after mutating the task selection;
                        # OneBSS discards unsaved task state when the row is
                        # rebuilt. Stop rather than silently saving no task.
                        break
                    await _dismiss_task_dropdown_if_open(self.page)
                    await self.page.wait_for_timeout(500)
            if last_error is not None:
                raise AssignmentPopupError(
                    f"Không chọn được nhiệm vụ cho {assignee} sau 3 lần thử: {last_error}"
                ) from last_error
            # Keep the final selected row intact until "Ghi lại". Clearing the
            # filter re-fetches the grid and loses its unsaved task value.
            if assignee_index < len(assignees) - 1:
                name_filter = employee_grid.locator(".e-filterbar input.e-input").nth(1)
                await name_filter.fill("")
                await name_filter.press("Enter")

        await _click_dialog_action(dialog, "Ghi lại")
        # Saving re-renders names using OneBSS's own Unicode representation.
        # Waiting for the Excel spelling can time out even after a successful
        # save. Wait for the save/loading cycle instead.
        await self.page.wait_for_timeout(750)
        await self.page.wait_for_function(
            "() => !document.querySelector('.overlay-common.show')"
        )

        # Requirement: click Send SMS and accept the website's confirmation,
        # but do not wait for or infer delivery success.
        await _click_dialog_action(dialog, "Gửi SMS")
        confirmation = await _visible(
            self.page.locator(".el-message-box__wrapper").filter(
                has_text="Bạn có chắc chắn gửi SMS"
            )
        )
        confirm_button = await _visible(
            confirmation.locator("button").filter(has_text="OK")
        )
        await confirm_button.click()
        await confirmation.wait_for(state="hidden")

        await _close_assignment_dialogs(self.page)


class GoogleSheetClient:
    api: SheetsApi | None = None

    def __init__(self, session: BrowserSession):
        self.session = session
        self.page: Page | None = None
        config = getattr(session, "config", None)
        if getattr(config, "sheet_write_method", "clipboard") == "api":
            self.api = SheetsApi(
                config.sheet_url, config.sheet_credentials_file, config.timeout_ms,
            )

    async def open(self) -> Page | None:
        if self.api:
            return None
        page = await self.session.page_for("docs.google.com/spreadsheets")
        if self.session.config.sheet_url.split("/edit", 1)[0] not in page.url:
            await page.goto(self.session.config.sheet_url, wait_until="domcontentloaded")
        self.page = page
        print("Đăng nhập Google trong cửa sổ Chromium nếu được yêu cầu...")
        # Google Sheets has used both an id and a class for this container.
        # #docs-editor is the stable outer shell across those variants.
        await page.wait_for_selector("#docs-editor, .docs-sheet-container, #waffle-grid-container", timeout=0)
        return page

    async def activate_sheet(self, sheet_name: str | None = None) -> None:
        """Activate the exact visible sheet tab and verify it became active."""
        if self.api:
            raise RuntimeError("Chế độ Google Sheets API không mở tab trên Chromium.")
        page = self.page or await self.open()
        names = page.locator(".docs-sheet-tab-name")
        wanted_name = sheet_name or self.session.config.sheet_name
        wanted = normalize(wanted_name)
        target: Locator | None = None
        for index in range(await names.count()):
            candidate = names.nth(index)
            if await candidate.is_visible() and normalize(await candidate.inner_text()) == wanted:
                target = candidate
                break
        if target is None:
            raise RuntimeError(f"Không tìm thấy tab {wanted_name}")
        tab = target.locator(
            "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), "
            "' docs-sheet-tab ')][1]"
        )
        await tab.click()
        await self.page.wait_for_function(
            "element => element.classList.contains('docs-sheet-active-tab')",
            arg=await tab.element_handle(),
        )

    async def assignment_source(
        self, score_member_names: tuple[str, ...] = (),
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, Decimal]]:
        """Load historical routing, current-month identities, and monthly scores."""
        if self.api:
            properties = await self.api.sheet_properties()
            tab_names = [
                tab["title"].strip()
                for tab in sorted(properties, key=lambda tab: tab.get("index", 0))
                if not tab.get("hidden") and tab["title"].strip()
            ]
        else:
            page = self.page or await self.open()
            tab_names = [
                text.strip()
                for text in await page.locator(".docs-sheet-tab-name").all_inner_texts()
                if text.strip()
            ]
        monthly_names = [
            name for name in tab_names
            if re.fullmatch(r"tháng\s+\d{1,2}/\d{4}", normalize(name))
        ]
        current_name = _sheet_name_for_timestamp(
            "",
            self.session.config.sheet_name_template,
            self.session.config.timezone,
        )
        if not any(normalize(name) == normalize(current_name) for name in monthly_names):
            monthly_names.append(current_name)

        if self.api:
            history = await self.api.batch_rows(monthly_names, "A:E")
            exported = [
                (name, [[str(value) for value in row] for row in rows])
                for name, rows in zip(monthly_names, history, strict=True)
            ]
        else:
            exported = [(name, await self.export_rows(name)) for name in monthly_names]
        current_rows = next(
            (rows for name, rows in exported if normalize(name) == normalize(current_name)),
            [],
        )
        service_assignments = {
            service: _sheet_service_assignment_index(current_rows, service)
            for service in (
                "B-FONE", "SIP", "Điện thoại cố định", "Thuê bao POTS",
                "1800-1900",
            )
        }
        assignments = SheetAssignmentSource(
            _sheet_assignment_index(exported),
            _sheet_assignment_index([(current_name, current_rows)]),
            service_assignments,
        )
        scores = await self.read_month_balance(current_name)
        print(
            f"Đã đọc Google Sheet làm dữ liệu chuẩn: {len(assignments)} mã phiếu, "
            f"{len(scores.ratios)} vị trí nhân sự có tỷ lệ tháng."
        )
        return assignments, scores

    async def read_month_balance(self, current_name: str | None = None) -> SheetBalance:
        """Read the actual names, points and row 5 ratios from the same columns."""
        current_name = current_name or _sheet_name_for_timestamp(
            "", self.session.config.sheet_name_template, self.session.config.timezone
        )
        if self.api:
            values = await self.api.rows(
                current_name, "2:5", "UNFORMATTED_VALUE", date_time_render="FORMATTED_STRING",
            )
            score_rows = [[str(value) if value is not None else "" for value in row]
                          for row in values]
        else:
            score_rows = await self._read_month_balance_xlsx(current_name)
        if len(score_rows) != 4 or any(
            not score_rows[index] or unaccent(score_rows[index][0]) != expected
            for index, expected in (
                (0, "nhan su thuc hien"),
                (2, "diem quy doi"),
                (3, "ti le thuc hien trong nhom"),
            )
        ):
            raise SheetBalanceError('Không xác định được hàng nhân sự, điểm hoặc tỷ lệ dòng 5 trên Google Sheet')
        names, points = score_rows[0], score_rows[2]
        if any(value.strip() and (i >= len(names) or not names[i].strip())
               for i, value in enumerate(points[1:19], start=1)):
            raise SheetBalanceError('Thiếu tên nhân sự tại cột có điểm trên Google Sheet')
        for i, name in enumerate(names[1:19], start=1):
            if not name.strip():
                continue
            try:
                value = Decimal(points[i].strip().replace(' ', '').replace(',', '.'))
                if not value.is_finite():
                    raise InvalidOperation
            except (IndexError, InvalidOperation):
                raise SheetBalanceError(f'Điểm Google Sheet không hợp lệ cho {name} ở cột {i + 1}') from None
        ratios: dict[str, Decimal] = {}
        for i, name in enumerate(names[1:19], start=1):
            if not name.strip():
                continue
            try:
                raw_ratio = score_rows[3][i].strip().replace(' ', '').replace(',', '.')
                ratio = Decimal(raw_ratio.rstrip('%'))
                if raw_ratio.endswith('%'):
                    ratio /= 100
                if not ratio.is_finite() or ratio < 0:
                    raise InvalidOperation
            except (IndexError, InvalidOperation):
                raise SheetBalanceError(f'Tỷ lệ dòng 5 không hợp lệ cho {name} ở cột {i + 1}') from None
            group = 'Nhóm 1' if i <= 14 else 'Nhóm 2'
            key = member_score_key(group, name)
            if key in ratios:
                raise SheetBalanceError(f'Trùng nhân sự {name} trong {group} trên Google Sheet')
            ratios[key] = ratio
        scores = _sheet_month_scores(score_rows[:3])
        if not scores:
            raise SheetBalanceError('Không đọc được điểm nhân sự trên Google Sheet')
        return SheetBalance(scores, ratios)

    async def _read_month_balance_xlsx(self, current_name: str) -> list[list[str]]:
        assert self.session.context
        sheet_id = self.session.config.sheet_url.split('/d/', 1)[1].split('/', 1)[0]
        response = await self.session.context.request.get(
            f'https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx'
        )
        if not response.ok:
            raise RuntimeError(f'Không đọc được điểm Google Sheet (HTTP {response.status})')
        workbook = load_workbook(io.BytesIO(await response.body()), read_only=True, data_only=True)
        try:
            exported_name = re.sub(r'[\\/*?:\[\]]', '', current_name)
            matching = [s for s in workbook.worksheets if normalize(s.title) == normalize(exported_name)]
            if len(matching) != 1:
                raise SheetBalanceError(f'Không xác định được tab điểm {current_name} trong bản xuất Google Sheet')
            return [[str(value if value is not None else '') for value in row]
                    for row in matching[0].iter_rows(min_row=2, max_row=5, values_only=True)]
        finally:
            workbook.close()

    async def append(self, assignments: Iterable[Assignment]) -> None:
        grouped: dict[str, tuple[list[list[str]], list[str]]] = {}
        for assignment in assignments:
            if not assignment.write_to_sheet:
                continue
            for assignee in assignment.assignees:
                values = {
                    "transaction_id": assignment.ticket.transaction_id,
                    "subscriber_id": assignment.ticket.subscriber_id,
                    "service": assignment.sheet_service or assignment.ticket.service_type or assignment.ticket.service,
                    "assignee": assignee,
                    "points": str(assignment.points_per_person),
                    "subscriber_name": assignment.ticket.subscriber_name,
                    "contract_type": assignment.ticket.contract_type,
                    "labor_address": assignment.ticket.labor_address,
                    "labor_province": assignment.ticket.labor_province,
                    "project_name": assignment.project_name,
                    "reassignment": (
                        "Giao lại"
                        if (
                            assignment.sheet_existing
                            if assignment.sheet_reassignment is None
                            else assignment.sheet_reassignment
                        ) else ""
                    ),
                    "count_status": assignment.count_status,
                }
                sheet_name = _sheet_name_for_timestamp(
                    assignment.sheet_timestamp,
                    self.session.config.sheet_name_template,
                    self.session.config.timezone,
                )
                rows, timestamps = grouped.setdefault(sheet_name, ([], []))
                rows.append([values[column] for column in self.session.config.sheet_columns])
                timestamps.append(assignment.sheet_timestamp)
        for sheet_name, (rows, timestamps) in grouped.items():
            await self.append_rows(rows, timestamps, sheet_name)

    async def append_records(self, records: Iterable[dict[str, str]]) -> None:
        records = list(records)
        grouped: dict[str, list[dict[str, str]]] = {}
        for record in records:
            sheet_name = _sheet_name_for_timestamp(
                record.get("sheet_timestamp", ""),
                self.session.config.sheet_name_template,
                self.session.config.timezone,
            )
            grouped.setdefault(sheet_name, []).append(record)
        for sheet_name, items in grouped.items():
            rows = [[
                record.get(column, "")
                if column == "count_status"
                else record[column]
                for column in self.session.config.sheet_columns
            ] for record in items]
            timestamps = [record.get("sheet_timestamp", "") for record in items]
            ordinals = [int(record.get("sheet_ordinal", 1)) for record in items]
            await self.append_rows(rows, timestamps, sheet_name, ordinals)

    async def append_rows(
        self, rows: list[list[str]], timestamps: list[str] | None = None,
        sheet_name: str | None = None,
        ordinals: list[int] | None = None,
    ) -> None:
        if not rows:
            return
        sheet_name = sheet_name or self.session.config.sheet_name
        if not self.api:
            page = self.page or await self.open()
            await self.activate_sheet(sheet_name)
            grid_candidates = page.locator(".docs-sheet-container, #docs-sheet-container, #waffle-grid-container")
            grid = await _visible(grid_candidates)
        timestamps = timestamps or [""] * len(rows)
        now_timestamp = datetime.now(ZoneInfo(self.session.config.timezone)).strftime(
            "%d/%m/%Y %H:%M"
        )
        timestamps = [value or now_timestamp for value in timestamps]
        if ordinals is None:
            ordinals = []
            input_counts: Counter[tuple[str, str, str, str, str]] = Counter()
            for row, stamp in zip(rows, timestamps, strict=True):
                identity = (
                    stamp,
                    row[0].strip(),
                    _sheet_subscriber_key(row[1]),
                    normalize(row[2]),
                    normalize(row[3]),
                )
                input_counts[identity] += 1
                ordinals.append(input_counts[identity])
        keyed_rows = list(zip(rows, timestamps, ordinals, strict=True))
        columns = self.session.config.sheet_columns
        invalid = [
            row for row, _stamp, _ordinal in keyed_rows
            if len(row) != len(columns)
        ]
        if invalid:
            raise RuntimeError(
                "Dữ liệu Google Sheet không khớp số cột đã cấu hình"
            )

        expected_rows = [
            (_sheet_assignment_key(stamp, row, columns), row, stamp, ordinal)
            for row, stamp, ordinal in keyed_rows
        ]
        last_missing = list(expected_rows)

        def existing_counts(exported: list[list[str]]) -> Counter[tuple[str, ...]]:
            return Counter(
                _sheet_assignment_key(
                    cell_row[0],
                    [
                        cell_row[index + 1] if len(cell_row) > index + 1 else ""
                        for index in range(len(columns))
                    ],
                    columns,
                )
                for cell_row in exported if _is_sheet_data_row(cell_row)
            )

        def missing_rows(
            counts: Counter[tuple[str, ...]],
        ) -> list[tuple[tuple[str, ...], list[str], str, int]]:
            return [
                item for item in expected_rows if counts[item[0]] < item[3]
            ]

        for attempt in range(1, 4):
            existing = (
                await self._api_ticket_rows(sheet_name)
                if self.api else await self.export_rows(sheet_name)
            )
            existing_data = [
                cell_row for cell_row in existing if _is_sheet_data_row(cell_row)
            ]
            last_missing = missing_rows(existing_counts(existing_data))
            if not last_missing:
                return

            if self.api:
                start = self.session.config.sheet_data_start_row
                header = existing[start - 2] if len(existing) >= start - 1 else []
                if len(header) < 5 or (
                    normalize(header[1]), normalize(header[2]), normalize(header[4])
                ) != (normalize("Mã giao dịch"), normalize("Mã thuê bao"), normalize("Người thực hiện")):
                    raise RuntimeError(f"Tab {sheet_name!r} có tiêu đề dữ liệu không khớp tại dòng {start - 1}.")
                if len(columns) < 4 or tuple(columns[:4]) != (
                    "transaction_id", "subscriber_id", "service", "assignee",
                ) or len(columns) > 11:
                    raise RuntimeError("Các cột Google Sheet không khớp phạm vi A:L.")
                last_column = chr(ord("A") + len(columns))
                await self.api.write_empty_rows(
                    sheet_name, len(existing) + 1, last_column,
                    [
                        [ticket_timestamp(stamp)] + [
                            value.replace("\t", " ").replace("\n", " ") for value in row
                        ]
                        for _key, row, stamp, _ordinal in last_missing
                    ],
                    format_timestamp=True,
                )
                return

            # GViz CSV removes trailing blank rows. Assignment data is kept
            # contiguous from data_start_row, so its count identifies the
            # first free physical row without relying on the visible viewport.
            start_row = self.session.config.sheet_data_start_row + len(existing_data)
            sheet_rows = [
                [stamp] + [
                    _sheet_text_input(value)
                    if column in {"transaction_id", "subscriber_id"}
                    else value
                    for column, value in zip(columns, row, strict=True)
                ]
                for _key, row, stamp, _ordinal in last_missing
            ]
            gid = page.url.rsplit("gid=", 1)[1].split("&", 1)[0].split("#", 1)[0]
            base = self.session.config.sheet_url.split("/edit", 1)[0]
            await page.goto(
                f"{base}/edit?gid={gid}#gid={gid}&range=A{start_row}",
                wait_until="domcontentloaded",
            )
            await page.wait_for_selector("#docs-editor")
            await page.wait_for_timeout(800)
            name_box = await _visible(page.locator("#t-name-box"))
            if await name_box.input_value() != f"A{start_row}":
                raise RuntimeError(
                    f"Google Sheet không có hàng {start_row}; cần bổ sung thêm hàng"
                )
            tsv = "\n".join(
                "\t".join(
                    value.replace("\t", " ").replace("\n", " ") for value in row
                )
                for row in sheet_rows
            )
            await page.evaluate("text => navigator.clipboard.writeText(text)", tsv)
            await page.keyboard.press("Meta+V")

            # Verify only the rows pasted in this attempt. A failed/partial
            # paste is retried at the newly calculated first free row, so a
            # successful row can never be appended twice.
            attempt_deadline = (
                asyncio.get_running_loop().time()
                + self.session.config.timeout_ms / 1000
            )
            while asyncio.get_running_loop().time() < attempt_deadline:
                await asyncio.sleep(1)
                current = await self.export_rows(sheet_name)
                last_missing = missing_rows(existing_counts(current))
                if not last_missing:
                    return
            if attempt < 3:
                print(
                    f"Google Sheet còn thiếu {len(last_missing)} dòng; "
                    f"thử ghi lại lần {attempt + 1}/3..."
                )

        details = ", ".join(
            f"{key[1]}/{key[2]} → {row[3]} (lần {ordinal})"
            for key, row, _stamp, ordinal in last_missing
        )
        raise RuntimeError(
            f"Google Sheet chưa xác nhận {len(last_missing)} dòng sau 3 lần ghi: "
            + details
        )

    async def ensure_rows_below(self, last_row: int, count: int) -> None:
        """Extend a sheet whose last data row is also its maximum row."""
        page = self.page or await self.open()
        name_box = await _visible(page.locator("#t-name-box"))
        # If the first target already exists, no structural edit is needed.
        await name_box.fill(f"A{last_row + 1}")
        await name_box.press("Enter")
        await page.wait_for_timeout(200)
        if await name_box.input_value() == f"A{last_row + 1}":
            return
        current_last = last_row
        for _ in range(count):
            await name_box.fill(f"A{current_last}")
            await name_box.press("Enter")
            await page.locator("#docs-insert-menu").click()
            main_items = page.locator('[role="menu"]:visible [role="menuitem"]')
            await main_items.nth(1).hover()  # Hàng / Rows
            submenus = page.locator('[role="menu"]:visible')
            await submenus.last.locator('[role="menuitem"]').last.click()
            current_last += 1
            await page.wait_for_timeout(100)

    async def _api_ticket_rows(self, sheet_name: str) -> list[list[str]]:
        assert self.api
        rows = await self.api.rows(sheet_name, "A:L")
        return [[str(value) for value in row] for row in rows]

    async def export_rows(self, sheet_name: str | None = None) -> list[list[str]]:
        """Read the configured tab using the selected Google Sheets method."""
        if self.api:
            return await self._api_ticket_rows(sheet_name or self.session.config.sheet_name)
        assert self.session.context
        sheet_id = self.session.config.sheet_url.split("/d/", 1)[1].split("/", 1)[0]
        url = (
            f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq"
            f"?tqx=out:csv&sheet={quote(sheet_name or self.session.config.sheet_name)}"
            f"&_={time.time_ns()}"
        )
        response = await self.session.context.request.get(url)
        if not response.ok:
            raise RuntimeError(f"Không đọc được Google Sheet (HTTP {response.status})")
        return list(csv.reader(io.StringIO(await response.text())))

    async def append_calendar_events(
        self, rows: list[list[str]], sheet_name: str,
    ) -> None:
        """Append calendar change events to the dedicated regional tab."""
        if not rows:
            return
        if any(len(row) != len(HEADER) for row in rows):
            raise RuntimeError(
                f"Dòng đồng bộ lịch phải có đúng {len(HEADER)} cột."
            )
        if self.api:
            existing = await self.export_rows(sheet_name)
            header = existing[0] if existing else []
            if header == HEADER[:-1] or header == [*HEADER[:-1], ""]:
                await self.api.write_empty_rows(sheet_name, 1, "L", [[HEADER[-1]]], first_column="L")
            elif header != HEADER:
                raise RuntimeError(f"Tab {sheet_name!r} có tiêu đề lịch không hợp lệ.")
            visible_ids = {row[0] for row in existing[1:] if row}
            missing = [row for row in rows if row[0] not in visible_ids]
            if missing:
                await self.api.write_empty_rows(sheet_name, len(existing) + 1, "L", missing)
            return
        page = self.page or await self.open()
        await self.activate_sheet(sheet_name)
        written_ids = {row[0] for row in rows}
        last_missing = written_ids.copy()
        name_box = await _visible(page.locator("#t-name-box"))

        for attempt in range(1, 4):
            existing = await self.export_rows(sheet_name)
            if not existing:
                raise RuntimeError(
                    f"Tab Google Sheet '{sheet_name}' chưa có hàng tiêu đề lịch."
                )
            legacy_header = HEADER[:-1]
            if existing[0][:len(legacy_header)] == legacy_header and (
                len(existing[0]) < len(HEADER) or not existing[0][len(HEADER) - 1]
            ):
                await name_box.fill("L1")
                await name_box.press("Enter")
                await page.evaluate(
                    "text => navigator.clipboard.writeText(text)", HEADER[-1]
                )
                await page.keyboard.press(
                    "Control+V" if os.name == "nt" else "Meta+V"
                )
                deadline = asyncio.get_running_loop().time() + 10
                while asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(1)
                    existing = await self.export_rows(sheet_name)
                    if existing and existing[0][:len(HEADER)] == HEADER:
                        break
                else:
                    raise RuntimeError(
                        f"Không thể thêm cột '{HEADER[-1]}' vào tab lịch."
                    )
            if existing[0][:len(HEADER)] != HEADER:
                raise RuntimeError(
                    f"Tab Google Sheet '{sheet_name}' có hàng tiêu đề lịch không hợp lệ."
                )
            visible_ids = {
                row[0] for row in existing if row and row[0] in written_ids
            }
            last_missing = written_ids - visible_ids
            if not last_missing:
                return

            missing_rows = [row for row in rows if row[0] in last_missing]
            last_row = max(
                (index for index, row in enumerate(existing, start=1)
                 if any(str(value).strip() for value in row)),
                default=1,
            )
            start_row = last_row + 1
            await name_box.fill(f"A{start_row}")
            await name_box.press("Enter")
            await page.wait_for_timeout(800)
            if await name_box.input_value() != f"A{start_row}":
                raise RuntimeError(
                    f"Google Sheet không có hàng {start_row}; "
                    "cần bổ sung thêm hàng"
                )
            tsv = "\n".join(
                "\t".join(
                    str(value).replace("\t", " ").replace("\n", " ")
                    for value in row
                )
                for row in missing_rows
            )
            await page.evaluate(
                "text => navigator.clipboard.writeText(text)", tsv
            )
            await page.keyboard.press(
                "Control+V" if os.name == "nt" else "Meta+V"
            )

            deadline = (
                asyncio.get_running_loop().time()
                + self.session.config.timeout_ms / 1000
            )
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(1)
                exported = await self.export_rows(sheet_name)
                visible_ids = {
                    row[0] for row in exported if row and row[0] in written_ids
                }
                last_missing = written_ids - visible_ids
                if not last_missing:
                    return
            if attempt < 3:
                print(
                    "Google Sheet chưa xác nhận đủ sự kiện lịch; "
                    f"đang kiểm tra và ghi lại phần còn thiếu "
                    f"({attempt + 1}/3)..."
                )

        missing = ", ".join(sorted(last_missing))
        raise RuntimeError(
            f"Google Sheet chưa xác nhận đủ sự kiện lịch sau 3 lần thử: {missing}"
        )

    async def replace_assignee(
        self, record: Mapping[str, str], new_assignee: str
    ) -> None:
        """Replace the existing Sheet assignee; safe to call repeatedly."""
        timestamp = record.get("sheet_timestamp", "")
        sheet_name = _sheet_name_for_timestamp(
            timestamp,
            self.session.config.sheet_name_template,
            self.session.config.timezone,
        )
        if self.api:
            rows = await self._api_ticket_rows(sheet_name)
            data_rows = rows[self.session.config.sheet_data_start_row - 1:]
        else:
            page = self.page or await self.open()
            await self.activate_sheet(sheet_name)
            rows = await self.export_rows(sheet_name)
            data_rows = [row for row in rows if _is_sheet_data_row(row)]
        transaction_id = record["transaction_id"].strip()
        subscriber_id = _sheet_subscriber_key(record.get("subscriber_id", ""))
        previous = normalize(record["current_assignee"])
        wanted = normalize(new_assignee)

        def same_ticket(row: list[str]) -> bool:
            return (
                len(row) >= 5
                and row[1].strip() == transaction_id
                and _sheet_subscriber_key(row[2]) == subscriber_id
                and (not timestamp or row[0].strip() == timestamp)
            )

        matching = [
            (index, row) for index, row in enumerate(data_rows)
            if same_ticket(row)
        ]
        if self.api and len(matching) > 1:
            raise RuntimeError("Có nhiều dòng Google Sheet trùng phiếu và thời điểm giao.")
        if any(normalize(row[4]) == wanted for _, row in matching):
            return
        target = next(
            ((index, row) for index, row in reversed(matching)
             if normalize(row[4]) == previous),
            None,
        )
        if target is None:
            raise RuntimeError(
                "Không tìm thấy dòng Google Sheet tương ứng với người nhận cũ"
            )
        physical_row = self.session.config.sheet_data_start_row + target[0]
        if self.api:
            cells = f"B{physical_row}:E{physical_row}"
            current = await self.api.rows(sheet_name, cells)
            if current != [target[1][1:5]]:
                raise RuntimeError("Dòng Google Sheet đã thay đổi trước khi giao lại.")
            assignee_cell = f"E{physical_row}"
            formula = await self.api.rows(sheet_name, assignee_cell, "FORMULA")
            if formula != [[target[1][4]]]:
                raise RuntimeError("Ô người nhận có công thức hoặc đã thay đổi trước khi ghi.")
            await self.api.update(sheet_name, assignee_cell, [[new_assignee]])
            current = await self.api.rows(sheet_name, cells)
            if current != [[*target[1][1:4], new_assignee]]:
                raise RuntimeError("Google Sheets API chưa xác nhận người nhận mới.")
            print("Google Sheets API đã xác nhận cập nhật 1 dòng giao lại.")
            return
        gid = page.url.rsplit("gid=", 1)[1].split("&", 1)[0].split("#", 1)[0]
        base = self.session.config.sheet_url.split("/edit", 1)[0]
        await page.goto(
            f"{base}/edit?gid={gid}#gid={gid}&range=E{physical_row}",
            wait_until="domcontentloaded",
        )
        await page.wait_for_selector("#docs-editor")
        cell_address = f"E{physical_row}"
        for attempt in range(1, 4):
            # Far-away rows are loaded lazily. Google may display an error if
            # editing starts before that region is ready; dismiss it, wait,
            # and reselect the exact cell before each bounded retry.
            await page.wait_for_timeout(2_500)
            loading_errors = page.locator("[role='dialog']").filter(
                has_text="Các ô này hiện đang được tải"
            )
            for index in range(await loading_errors.count()):
                loading_error = loading_errors.nth(index)
                if await loading_error.is_visible():
                    ok = loading_error.get_by_text("OK", exact=True)
                    if await ok.count():
                        await ok.click()
                        await loading_error.wait_for(state="hidden")
            name_box = await _visible(page.locator("#t-name-box"))
            await name_box.fill(cell_address)
            await name_box.press("Enter")
            await page.wait_for_timeout(750)
            if await name_box.input_value() != cell_address:
                raise RuntimeError("Google Sheet không chọn đúng ô người thực hiện")

            # Assignment columns use data-validation dropdowns. Choosing the
            # configured option is more reliable than pasting into a lazily
            # loaded cell and also prevents an invalid employee spelling.
            await page.keyboard.press("Enter")
            await page.wait_for_timeout(300)
            options = page.locator(
                ".waffle-data-validation-auto-complete-row",
                has_text=new_assignee,
            )
            selected = False
            for index in range(await options.count()):
                option = options.nth(index)
                if (
                    await option.is_visible()
                    and normalize(await option.inner_text()) == wanted
                ):
                    await option.click()
                    selected = True
                    break
            if not selected:
                await page.keyboard.press("Escape")
                await page.evaluate(
                    "text => navigator.clipboard.writeText(text)", new_assignee
                )
                await page.keyboard.press("Meta+V")
                await page.keyboard.press("Enter")

            deadline = asyncio.get_running_loop().time() + 10
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(1)
                current = await self.export_rows(sheet_name)
                if any(
                    same_ticket(row) and normalize(row[4]) == wanted
                    for row in current if _is_sheet_data_row(row)
                ):
                    return
            if attempt < 3:
                await page.reload(wait_until="domcontentloaded")
                await page.wait_for_selector("#docs-editor")
        raise RuntimeError("Google Sheet chưa xác nhận người nhận mới")
