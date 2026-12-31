from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .telegram import (
    TelegramError,
    answer_callback_query,
    edit_message_text,
    _otp_from_update,
    _otp_from_update_for_waiter,
    _otp_waiter_active,
    _store_otp_for_waiter,
    _telegram_updates,
    load_bot_token,
    send_message,
    set_bot_commands,
)
from .text import unaccent


MENU_KEYBOARD = {
    "keyboard": [
        [{"text": "🔐 Login"}, {"text": "🔎 Tìm phiếu"}],
        [{"text": "🔁 Giao lại phiếu"}, {"text": "🏖 Thêm nghỉ phép"}],
        [{"text": "🗂 Phiếu chưa giao"}, {"text": "📖 Đọc phiếu"}],
        [{"text": "▶️ Bắt đầu tự động"}, {"text": "⏸ Dừng tự động"}],
        [{"text": "⬆️ Cập nhật phiên bản"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}


def _command_text(update: dict, allowed_chat_id: str) -> str | None:
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    if (
        str(chat.get("id", "")) != allowed_chat_id.strip()
        or chat.get("type") != "private"
    ):
        return None
    return str(message.get("text", "")).strip()


def _is_unmatched_otp(update: dict, chat_id: str, conversations: dict) -> bool:
    """A late OTP must not fall through as a menu command or ticket number."""
    return bool(
        not _otp_waiter_active(chat_id)
        and _otp_from_update(update, chat_id)
        and not conversations.get(chat_id, {}).get("flow")
    )


def _menu_text() -> str:
    return (
        "ATS OneBSS — Miền Bắc\n"
        "/resume — đăng nhập/tiếp tục\n"
        "/tim — tra cứu phiếu theo mã\n"
        "/giaolai — yêu cầu giao lại phiếu\n"
        "/nghiphep — thêm lịch nghỉ\n"
        "/chuagiao — xem và chỉ định phiếu chưa giao\n"
        "/docphieu — đọc lại danh sách phiếu chưa giao từ OneBSS\n"
        "/chay — bắt đầu hoặc tiếp tục giao phiếu\n"
        "/dung — tạm dừng giao phiếu an toàn\n"
        "/capnhat — kiểm tra và cài bản mới khi app đang dừng\n"
        "/huy — hủy thao tác đang nhập"
    )


def _matching_member(value: str, members: tuple[str, ...]) -> str | None:
    key = value.strip().casefold()
    return next((name for name in members if name.casefold() == key), None)


LOOKUP_PAGE_SIZE = 5


def _lookup_text(rows: list[dict[str, str]], page: int = 0) -> str:
    if not rows:
        return "Không tìm thấy mã phiếu trong sổ cục bộ của app hoặc danh sách phiếu chưa giao hiện tại."
    pages = max(1, (len(rows) + LOOKUP_PAGE_SIZE - 1) // LOOKUP_PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    start = page * LOOKUP_PAGE_SIZE
    lines = [f"Kết quả trong sổ app ({len(rows)} phiếu) — trang {page + 1}/{pages}:"]
    for row in rows[start:start + LOOKUP_PAGE_SIZE]:
        lines.append(
            f"• Mã phiếu: {row['transaction_id']}\n"
            f"  Mã thuê bao: {row['subscriber_id'] or '—'}\n"
            f"  Tên khách hàng: {row['customer_name'] or '—'}\n"
            f"  Tên thuê bao: {row['subscriber_name'] or '—'}\n"
            f"  Dịch vụ: {row['service'] or '—'}\n"
            f"  Người nhận gần nhất: {row['assignee'] or '—'}\n"
            f"  Trạng thái: {row.get('ticket_status', 'Đã giao')}"
        )
    lines.append("Chọn nút của phiếu để giao lại hoặc chỉ định người nhận.")
    return "\n".join(lines)


def _find_all_ticket_rows(ledger, query: str) -> list[dict[str, str]]:
    """Search assigned and unassigned tickets by any supported display field."""
    needle = unaccent(query)
    if not needle:
        return []
    merged: dict[tuple[str, str], dict[str, str]] = {}
    for row in ledger.search_assignments(query):
        key = (row["transaction_id"].casefold(), row["subscriber_id"].casefold())
        merged.setdefault(key, {**row, "ticket_status": "Đã giao"})
    for row in ledger.unassigned_rows():
        if not any(
            needle in unaccent(row.get(field) or "")
            for field in (
                "transaction_id", "subscriber_id", "customer_name",
                "subscriber_name", "service",
            )
        ):
            continue
        key = (row["transaction_id"].casefold(), row["subscriber_id"].casefold())
        merged[key] = {
            **row,
            "ledger_key": "",
            "assignee": "",
            "ticket_status": "Chưa giao",
        }
    return list(merged.values())


def _lookup_markup(rows: list[dict[str, str]], page: int = 0) -> dict | None:
    if not rows:
        return None
    pages = max(1, (len(rows) + LOOKUP_PAGE_SIZE - 1) // LOOKUP_PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    start = page * LOOKUP_PAGE_SIZE
    keyboard = []
    for index, row in enumerate(rows[start:start + LOOKUP_PAGE_SIZE], start):
        mode = "r" if row.get("ticket_status") == "Đã giao" else "a"
        callback = f"mbs:{mode}:{index}:{_ticket_callback_ref(row)}"
        verb = "Giao lại" if mode == "r" else "Chỉ định"
        keyboard.append([{
            "text": f"{verb}: {row['transaction_id']} · {row['subscriber_id'] or '—'}"[:64],
            "callback_data": callback,
        }])
    if pages > 1:
        navigation = []
        if page > 0:
            navigation.append({"text": "⬅ Trước", "callback_data": f"mbs:p:{page - 1}"})
        navigation.append({"text": f"{page + 1}/{pages}", "callback_data": "mbs:noop"})
        if page + 1 < pages:
            navigation.append({"text": "Tiếp ➡", "callback_data": f"mbs:p:{page + 1}"})
        keyboard.append(navigation)
    return {"inline_keyboard": keyboard} if keyboard else None


UNASSIGNED_PAGE_SIZE = 5


def _ticket_callback_ref(row: dict[str, str]) -> str:
    identity = f"{row['transaction_id']}|{row['subscriber_id']}".casefold()
    return hashlib.blake2s(identity.encode("utf-8"), digest_size=4).hexdigest()


def _unassigned_page_text(rows: list[dict[str, str]], page: int) -> str:
    if not rows:
        return "Hiện không có phiếu chưa giao trong danh sách app."
    pages = max(1, (len(rows) + UNASSIGNED_PAGE_SIZE - 1) // UNASSIGNED_PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    start = page * UNASSIGNED_PAGE_SIZE
    lines = [f"Phiếu chưa giao ({len(rows)} phiếu) — trang {page + 1}/{pages}:"]
    for index, row in enumerate(rows[start:start + UNASSIGNED_PAGE_SIZE], start):
        lines.append(
            f"\n{index + 1}. {row['transaction_id']} / {row['subscriber_id'] or '—'}"
            f"\n   {row['service'] or 'Chưa rõ dịch vụ'} — "
            f"{row['customer_name'] or row['subscriber_name'] or 'Chưa có tên KH/TB'}"
            f"\n   Lý do: {row['reason'] or 'Chưa khớp quy tắc'}"
        )
    lines.append("\nNhấn nút của phiếu để chọn người nhận.")
    return "\n".join(lines)[:3900]


def _unassigned_page_markup(
    rows: list[dict[str, str]], page: int,
) -> dict | None:
    if not rows:
        return None
    pages = max(1, (len(rows) + UNASSIGNED_PAGE_SIZE - 1) // UNASSIGNED_PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    start = page * UNASSIGNED_PAGE_SIZE
    keyboard = [
        [{
            "text": f"👤 {row['transaction_id']} · {row['subscriber_id'] or '—'}"[:64],
            "callback_data": f"mbu:t:{index}:{_ticket_callback_ref(row)}",
        }]
        for index, row in enumerate(rows[start:start + UNASSIGNED_PAGE_SIZE], start)
    ]
    if pages > 1:
        navigation = []
        if page > 0:
            navigation.append({"text": "⬅ Trước", "callback_data": f"mbu:p:{page - 1}"})
        navigation.append({"text": f"{page + 1}/{pages}", "callback_data": "mbu:noop"})
        if page + 1 < pages:
            navigation.append({"text": "Tiếp ➡", "callback_data": f"mbu:p:{page + 1}"})
        keyboard.append(navigation)
    return {"inline_keyboard": keyboard}


def _member_markup(members: tuple[str, ...], prefix: str = "mbu") -> dict:
    keyboard = []
    for index in range(0, len(members), 2):
        keyboard.append([
            {"text": members[position][:64], "callback_data": f"{prefix}:m:{position}"}
            for position in range(index, min(index + 2, len(members)))
        ])
    keyboard.append([{"text": "Hủy", "callback_data": f"{prefix}:cancel"}])
    return {"inline_keyboard": keyboard}


def _current_unassigned_row(config_path: Path, transaction_id: str, subscriber_id: str):
    from .config import load_config
    from .ledger import Ledger

    config = load_config(config_path)
    return next(
        (
            row for row in Ledger(config.database).unassigned_rows()
            if row["transaction_id"].casefold() == transaction_id.casefold()
            and row["subscriber_id"].casefold() == subscriber_id.casefold()
        ),
        None,
    )


def _handle_bot_message(
    text: str, chat_id: str, region_key: str, token: str,
    data_root: Path, region, members: tuple[str, ...], states: dict[str, dict],
    *, log=None,
) -> tuple[bool, str | None]:
    """Handle an authorized chat message; return (resume_requested, reply)."""
    from datetime import date
    from decimal import Decimal, InvalidOperation

    from .attendance import (
        default_leave_deduction_percent, load_calendar, save_calendar,
    )
    from .config import load_config
    from .ledger import Ledger

    if text.startswith("/"):
        text = re.sub(r"^(/\w+)@\w+", r"\1", text)
    state = states.setdefault(chat_id, {})
    normalized = text.casefold()
    if normalized in {"/start", "/menu", "menu", "📋 menu"}:
        state.clear()
        return False, _menu_text()
    if normalized in {"/huy", "hủy", "huy", "❌ hủy"}:
        state.clear()
        return False, "Đã hủy thao tác đang nhập."
    if normalized in {"🔐 login", "/resume", "▶️ bắt đầu tự động", "/chay", "/batdau"}:
        message = Ledger(load_config(region.config_path).database, initialize=False).set_dispatch_paused(
            False, source=f"Telegram {normalized}",
        )
        if message and log:
            log(message)
        state.clear()
        return True, None
    if normalized in {"⏸ dừng tự động", "/dung", "/pause"}:
        message = Ledger(load_config(region.config_path).database, initialize=False).set_dispatch_paused(
            True, source=f"Telegram {normalized}",
        )
        if message and log:
            log(message)
        state.clear()
        return False, (
            "Đã yêu cầu tạm dừng giao tự động. App sẽ dừng an toàn trước lô kế tiếp; "
            "phiếu đang xử lý hiện tại có thể hoàn tất trước."
        )
    if normalized in {"⬆️ cập nhật phiên bản", "/capnhat", "/update"}:
        if _active_worker(data_root / f"{region_key}-worker-state.json"):
            return False, "App đang giao phiếu. Hãy gửi /dung, chờ dừng hẳn rồi yêu cầu cập nhật lại."
        if not region.update_repository:
            return False, "Miền này chưa cấu hình kho cập nhật GitHub."
        request_id = hashlib.blake2s(
            f"{region_key}:{time.time_ns()}".encode(), digest_size=8
        ).hexdigest()
        request_path = data_root / f"remote-command-{region_key}.json"
        if request_path.exists():
            return False, "Đang có một lệnh Telegram chờ app xử lý; vui lòng chờ rồi thử lại."
        payload = {"action": "update", "region": region_key, "request_id": request_id}
        temporary = request_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.replace(request_path)
        if not _gui_running(data_root):
            _launch_app(region_key, remote_control=True)
        state.clear()
        return False, "Đã gửi yêu cầu kiểm tra/cập nhật. App chỉ cài gói sau khi xác minh SHA-256; chờ bot báo kết quả."
    if normalized in {"🔎 tìm phiếu", "/tim"}:
        state.clear()
        state["flow"] = "lookup"
        return False, (
            "Gửi nội dung cần tìm trong Mã giao dịch, Mã thuê bao, Tên khách hàng, "
            "Tên thuê bao, Dịch vụ hoặc Người thực hiện. Có thể gửi một phần nội dung."
        )
    if normalized in {"🔁 giao lại phiếu", "/giaolai"}:
        state.clear()
        state["flow"] = "reassign_ticket"
        return False, "Gửi mã giao dịch của phiếu đã giao cần giao lại."
    if normalized in {"🏖 thêm nghỉ phép", "/nghiphep"}:
        state.clear()
        state["flow"] = "leave_member"
        state["reply_markup"] = _member_markup(members, prefix="mlv")
        return False, "Chọn nhân sự muốn thêm lịch nghỉ bên dưới hoặc gửi đúng tên."
    if normalized in {"🗂 phiếu chưa giao", "/chuagiao", "/chua_giao"}:
        state.clear()
        config = load_config(region.config_path)
        rows = Ledger(config.database).unassigned_rows()
        state.update(flow="unassigned_list", rows=rows, page=0)
        state["reply_markup"] = _unassigned_page_markup(rows, 0)
        return False, _unassigned_page_text(rows, 0)
    if normalized in {"📖 đọc phiếu", "/docphieu", "/readtickets"}:
        state.clear()
        if not _active_worker(data_root / f"{region_key}-worker-state.json"):
            return False, "Hãy bật chạy tự động để app đọc danh sách phiếu từ OneBSS."
        config = load_config(region.config_path)
        ledger = Ledger(config.database)
        if not ledger.request_unassigned_read():
            status = ledger.unassigned_read_status()
            if status.get("status") == "reading":
                return False, "App đang đọc và đánh giá danh sách phiếu chưa giao."
            return False, "Yêu cầu đọc phiếu đã nằm trong hàng đợi; app sẽ xử lý tuần tự."
        return False, (
            "Đã đưa yêu cầu đọc lại danh sách Phiếu chưa giao vào hàng đợi. "
            "App sẽ đọc và đánh giá từ OneBSS, không tự giao phiếu."
        )

    flow = state.get("flow")
    if flow in {"unassigned_list", "unassigned_assignee"}:
        return False, "Hãy chọn một nút trên danh sách Telegram, hoặc gửi /huy để thoát."
    if flow == "lookup":
        state.clear()
        config = load_config(region.config_path)
        rows = _find_all_ticket_rows(Ledger(config.database), text)
        state.update(flow="lookup_results", rows=rows, page=0)
        state["reply_markup"] = _lookup_markup(rows, 0)
        return False, _lookup_text(rows, 0)
    if flow == "reassign_ticket":
        config = load_config(region.config_path)
        rows = Ledger(config.database).find_assignments(text)
        if not rows:
            return False, "Không tìm thấy phiếu đã giao trong sổ app. Gửi lại mã phiếu hoặc /huy."
        if len(rows) > 1:
            state.update(flow="reassign_subscriber", rows=rows)
            options = "\n".join(
                f"• {row['subscriber_id'] or '—'} — {row['service']} — {row['assignee']}"
                for row in rows[:10]
            )
            return False, "Mã phiếu có nhiều thuê bao; gửi mã thuê bao cần giao lại:\n" + options
        state.update(flow="reassign_member", row=rows[0])
        state["reply_markup"] = _member_markup(members, prefix="mbr")
        return False, (
            f"Phiếu {rows[0]['transaction_id']} / {rows[0]['subscriber_id']} hiện app ghi nhận "
            f"người nhận {rows[0]['assignee']}. Chọn nhân sự nhận mới bên dưới hoặc gửi tên."
        )
    if flow == "reassign_subscriber":
        rows = state.get("rows", [])
        row = next((item for item in rows if item["subscriber_id"].casefold() == text.casefold()), None)
        if row is None:
            return False, "Không khớp mã thuê bao trong kết quả. Gửi đúng mã hoặc /huy."
        state.update(flow="reassign_member", row=row)
        state["reply_markup"] = _member_markup(members, prefix="mbr")
        return False, (
            f"Phiếu đang ghi nhận {row['assignee']}. "
            "Chọn nhân sự nhận mới bên dưới hoặc gửi tên."
        )
    if flow == "reassign_member":
        member = _matching_member(text, members)
        if member is None:
            return False, "Tên nhân sự không có trong danh sách Miền Bắc. Gửi lại tên chính xác hoặc /huy."
        row = state["row"]
        if member.casefold() == row["assignee"].casefold():
            state.clear()
            return False, "Phiếu hiện đã ghi nhận người này; không cần giao lại."
        state.pop("reply_markup", None)
        state.update(flow="reassign_confirm", requested=member)
        return False, (
            f"Xác nhận yêu cầu giao lại {row['transaction_id']} / {row['subscriber_id']}\n"
            f"Từ: {row['assignee']}\nĐến: {member}\n"
            "Gửi /xacnhan để đưa vào hàng đợi hoặc /huy để hủy."
        )
    if flow == "reassign_confirm":
        if normalized not in {"/xacnhan", "/confirm", "xacnhan", "xác nhận", "yes"}:
            return False, "Chưa xác nhận. Gửi /xacnhan để tiếp tục hoặc /huy để hủy."
        row = state["row"]
        config = load_config(region.config_path)
        queued = Ledger(config.database).queue_reassignments(
            [(row["ledger_key"], row["assignee"])], state["requested"]
        )
        requested = state["requested"]
        state.clear()
        if not queued:
            return False, "Yêu cầu giao lại này đã có trong hàng đợi."
        if _active_worker(data_root / f"{region_key}-worker-state.json"):
            return False, f"Đã đưa phiếu vào hàng đợi giao lại cho {requested}; app sẽ xử lý tuần tự."
        return False, (
            f"Đã lưu yêu cầu giao lại cho {requested}. App sẽ xử lý khi được mở/chạy tiếp. "
            "OneBSS và Google Sheet chưa được cập nhật ở thời điểm này."
        )
    if flow == "leave_member":
        member = _matching_member(text, members)
        if member is None:
            return False, "Tên nhân sự không có trong danh sách Miền Bắc. Gửi lại tên chính xác hoặc /huy."
        state.pop("reply_markup", None)
        state.update(flow="leave_dates", member=member)
        return False, "Gửi ngày bắt đầu và kết thúc theo dạng YYYY-MM-DD | YYYY-MM-DD."
    if flow == "leave_dates":
        parts = [part.strip() for part in text.split("|")]
        try:
            if len(parts) != 2:
                raise ValueError
            start, end = date.fromisoformat(parts[0]), date.fromisoformat(parts[1])
            if end < start:
                raise ValueError
        except ValueError:
            return False, "Ngày không hợp lệ. Gửi lại YYYY-MM-DD | YYYY-MM-DD hoặc /huy."
        state.update(flow="leave_session", start=start.isoformat(), end=end.isoformat())
        return False, "Chọn buổi nghỉ: full, morning hoặc afternoon."
    if flow == "leave_session":
        session = {"cả ngày": "full", "full": "full", "sáng": "morning", "morning": "morning",
                   "chiều": "afternoon", "afternoon": "afternoon"}.get(normalized)
        if session is None:
            return False, "Buổi nghỉ không hợp lệ. Chọn full, morning hoặc afternoon."
        state["session"] = session
        state["flow"] = "leave_percent"
        return False, "Gửi phần trăm trừ tải mỗi ngày (0–100), hoặc gửi 'mặc định'."
    if flow == "leave_percent":
        config = load_config(region.config_path)
        calendar_path = config.attendance_calendar_file
        if calendar_path is None:
            state.clear()
            return False, "Cấu hình app chưa có file lịch làm việc; không thể lưu nghỉ phép."
        calendar = load_calendar(calendar_path)
        if normalized in {"mặc định", "mac dinh", "default"}:
            start = date.fromisoformat(state["start"])
            percent = default_leave_deduction_percent(start.year, start.month, calendar)
        else:
            try:
                percent = Decimal(text.replace("%", "").replace(",", ".").strip())
                if not percent.is_finite() or percent < 0 or percent > 100:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                return False, "Phần trăm phải từ 0 đến 100. Gửi số phần trăm hoặc 'mặc định'."
        calendar["leave"].append({
            "member": state["member"], "start_date": state["start"],
            "end_date": state["end"], "session": state["session"],
            "deduction_percent": format(percent.normalize(), "f"),
        })
        try:
            save_calendar(calendar_path, calendar)
        except ValueError as error:
            return False, f"Không lưu được lịch nghỉ: {error}"
        member, start, end = state["member"], state["start"], state["end"]
        session = state["session"]
        state.clear()
        return False, (
            f"Đã lưu lịch nghỉ Miền Bắc: {member}, {start} đến {end}, "
            f"{session}, trừ {percent.normalize()}%/ngày. Lịch sẽ đồng bộ lên Google Sheet "
            "trong chu kỳ app tiếp theo."
        )
    return False, "Không hiểu nội dung. Gửi /menu để xem các lựa chọn."


def _handle_bot_callback(
    update: dict, chat_id: str, region, members: tuple[str, ...],
    states: dict[str, dict], data_root: Path,
) -> tuple[str | None, dict | None, str]:
    """Handle authorized inline buttons for ticket lookup and assignment menus."""
    callback = update.get("callback_query") or {}
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    if (
        str(chat.get("id", "")) != chat_id.strip()
        or chat.get("type") != "private"
    ):
        return None, None, "Chat này không được phép dùng menu ATS OneBSS."
    data = str(callback.get("data", ""))
    state = states.get(chat_id, {})
    if data == "mbr:cancel":
        states.pop(chat_id, None)
        return "Đã hủy yêu cầu giao lại phiếu.", None, "Đã hủy."
    if data.startswith("mbr:m:"):
        if state.get("flow") != "reassign_member":
            return "Yêu cầu giao lại đã hết phiên. Hãy bắt đầu lại.", None, "Thao tác hết phiên."
        try:
            requested = members[int(data.rsplit(":", 1)[1])]
            row = state["row"]
        except (ValueError, IndexError, KeyError, TypeError):
            return "Không xác định được nhân sự. Hãy mở lại yêu cầu giao lại.", None, "Nhân sự không hợp lệ."
        if requested.casefold() == row["assignee"].casefold():
            states.pop(chat_id, None)
            return "Phiếu hiện đã ghi nhận người này; không cần giao lại.", None, "Người nhận không đổi."
        state.pop("reply_markup", None)
        state.update(flow="reassign_confirm", requested=requested)
        return (
            f"Xác nhận yêu cầu giao lại {row['transaction_id']} / {row['subscriber_id']}\n"
            f"Từ: {row['assignee']}\nĐến: {requested}\n"
            "Gửi /xacnhan để đưa vào hàng đợi hoặc /huy để hủy.",
            None,
            f"Đã chọn {requested}.",
        )
    if data == "mlv:cancel":
        states.pop(chat_id, None)
        return "Đã hủy thêm lịch nghỉ.", None, "Đã hủy."
    if data.startswith("mlv:m:"):
        if state.get("flow") != "leave_member":
            return "Yêu cầu thêm lịch nghỉ đã hết phiên. Hãy bắt đầu lại.", None, "Thao tác hết phiên."
        try:
            member = members[int(data.rsplit(":", 1)[1])]
        except (ValueError, IndexError, TypeError):
            return "Không xác định được nhân sự. Hãy mở lại danh sách.", None, "Nhân sự không hợp lệ."
        state.pop("reply_markup", None)
        state.update(flow="leave_dates", member=member)
        return (
            f"Đã chọn {member}. Gửi ngày bắt đầu và kết thúc theo dạng YYYY-MM-DD | YYYY-MM-DD.",
            None,
            f"Đã chọn {member}.",
        )
    if data == "mbs:noop":
        return None, None, ""
    if data.startswith("mbs:p:"):
        try:
            page = int(data.rsplit(":", 1)[1])
        except ValueError:
            return "Nút trang không hợp lệ. Hãy tìm lại phiếu.", None, "Nút hết hạn."
        if state.get("flow") != "lookup_results":
            return "Kết quả tra cứu đã hết phiên. Hãy tìm lại phiếu.", None, "Kết quả hết phiên."
        rows = state.get("rows", [])
        pages = max(1, (len(rows) + LOOKUP_PAGE_SIZE - 1) // LOOKUP_PAGE_SIZE)
        page = min(max(page, 0), pages - 1)
        state["page"] = page
        return _lookup_text(rows, page), _lookup_markup(rows, page), f"Trang {page + 1}/{pages}."
    if data == "mbs:cancel":
        states.pop(chat_id, None)
        return "Đã hủy thao tác với phiếu.", None, "Đã hủy."
    if data.startswith("mbs:r:") or data.startswith("mbs:a:"):
        try:
            _, mode, raw_index, reference = data.split(":", 3)
            index = int(raw_index)
            cached = state.get("rows", [])[index]
        except (ValueError, IndexError, TypeError):
            return "Kết quả tra cứu đã hết phiên. Hãy tìm lại phiếu.", None, "Kết quả hết phiên."
        if state.get("flow") != "lookup_results" or reference != _ticket_callback_ref(cached):
            return "Kết quả tra cứu đã thay đổi. Hãy tìm lại phiếu.", None, "Kết quả đã thay đổi."
        from .config import load_config
        from .ledger import Ledger

        ledger = Ledger(load_config(region.config_path).database)
        current = next(
            (row for row in _find_all_ticket_rows(ledger, cached["transaction_id"])
             if row["subscriber_id"].casefold() == cached["subscriber_id"].casefold()),
            None,
        )
        expected_status = "Đã giao" if mode == "r" else "Chưa giao"
        if current is None or current.get("ticket_status") != expected_status:
            return "Trạng thái phiếu vừa thay đổi. Hãy tra cứu lại trước khi thao tác.", None, "Trạng thái đã thay đổi."
        state.update(
            flow="lookup_assignee", selected=current,
            selected_mode=mode,
        )
        verb = "giao lại" if mode == "r" else "chỉ định người nhận"
        reply = (
            f"Chọn người nhận để {verb} phiếu {current['transaction_id']} / "
            f"{current['subscriber_id'] or '—'}\n"
            f"Trạng thái: {expected_status}\n"
            f"Người nhận hiện tại: {current['assignee'] or 'Chưa giao'}\n"
            "Lệnh sẽ được đưa vào hàng đợi; bot chỉ báo hoàn tất sau khi app xác minh OneBSS và Google Sheet."
        )
        return reply, _member_markup(members, prefix="mbs"), "Đã mở danh sách người nhận."
    if data.startswith("mbs:m:"):
        if state.get("flow") != "lookup_assignee":
            return "Thao tác tra cứu đã hết phiên. Hãy tìm lại phiếu.", None, "Thao tác hết phiên."
        try:
            index = int(data.rsplit(":", 1)[1])
            requested = members[index]
            row = state["selected"]
            mode = state["selected_mode"]
        except (ValueError, IndexError, KeyError, TypeError):
            return "Không xác định được người nhận. Hãy mở lại kết quả tra cứu.", None, "Người nhận không hợp lệ."
        from .config import load_config
        config = load_config(region.config_path)
        from .ledger import Ledger

        ledger = Ledger(config.database)
        if mode == "r":
            if requested.casefold() == row["assignee"].casefold():
                states.pop(chat_id, None)
                return "Phiếu đã giao cho nhân sự này rồi; không tạo yêu cầu giao lại.", None, "Người nhận không đổi."
            queued = ledger.queue_reassignments([(row["ledger_key"], row["assignee"])], requested)
            if not queued:
                return "Yêu cầu giao lại phiếu này đã có trong hàng đợi.", None, "Đã có trong hàng đợi."
            states.pop(chat_id, None)
            return (
                f"Đã đưa yêu cầu giao lại {row['transaction_id']} / {row['subscriber_id'] or '—'} "
                f"từ {row['assignee']} cho {requested} vào hàng đợi. Kết quả sẽ được báo sau khi xác minh OneBSS và Google Sheet.",
                None,
                f"Đã xếp hàng cho {requested}.",
            )
        current = _current_unassigned_row(region.config_path, row["transaction_id"], row["subscriber_id"])
        if current is None:
            states.pop(chat_id, None)
            return "Phiếu vừa được giao hoặc rời hàng chờ; không lưu chỉ định. Hãy tra cứu lại.", None, "Phiếu đã thay đổi."
        ledger.set_manual_override(current["transaction_id"], current["subscriber_id"], requested)
        states.pop(chat_id, None)
        return (
            f"Đã lưu chỉ định {current['transaction_id']} / {current['subscriber_id'] or '—'} cho {requested}. "
            "App áp dụng ở lượt xử lý tiếp theo; bot chưa xác nhận giao thành công.",
            None,
            f"Đã chỉ định cho {requested}.",
        )
    if data == "mbu:noop":
        return None, None, ""
    if data == "mbu:cancel":
        states.pop(chat_id, None)
        return "Đã hủy thao tác chỉ định phiếu.", None, "Đã hủy."

    if data.startswith("mbu:p:"):
        try:
            page = int(data.rsplit(":", 1)[1])
        except ValueError:
            return "Nút trang không hợp lệ. Hãy mở lại menu Phiếu chưa giao.", None, "Nút hết hạn."
        if state.get("flow") != "unassigned_list":
            return "Danh sách đã hết phiên. Hãy mở lại menu Phiếu chưa giao.", None, "Danh sách hết phiên."
        from .config import load_config
        from .ledger import Ledger

        rows = Ledger(load_config(region.config_path).database).unassigned_rows()
        pages = max(1, (len(rows) + UNASSIGNED_PAGE_SIZE - 1) // UNASSIGNED_PAGE_SIZE)
        page = min(max(page, 0), pages - 1)
        state.update(rows=rows, page=page)
        return (
            _unassigned_page_text(rows, page),
            _unassigned_page_markup(rows, page),
            "Đã tải danh sách mới.",
        )

    if data.startswith("mbu:t:"):
        try:
            _, _, raw_index, reference = data.split(":", 3)
            index = int(raw_index)
            cached = state.get("rows", [])[index]
        except (ValueError, IndexError, TypeError):
            return "Phiếu này không còn trong danh sách. Hãy làm mới menu.", None, "Phiếu không còn trong danh sách."
        if reference != _ticket_callback_ref(cached):
            return "Danh sách đã thay đổi; hãy mở lại menu Phiếu chưa giao.", None, "Danh sách đã thay đổi."
        row = _current_unassigned_row(
            region.config_path, cached["transaction_id"], cached["subscriber_id"]
        )
        if row is None:
            return "Phiếu đã được xử lý hoặc không còn chưa giao. Hãy mở lại danh sách.", None, "Phiếu đã thay đổi."
        state.update(flow="unassigned_assignee", selected=row)
        reply = (
            f"Chỉ định người nhận cho {row['transaction_id']} / "
            f"{row['subscriber_id'] or '—'}\n"
            f"Dịch vụ: {row['service'] or '—'}\n"
            f"Tên KH/TB: {row['customer_name'] or row['subscriber_name'] or '—'}\n"
            f"Lý do chưa giao: {row['reason'] or 'Chưa khớp quy tắc'}\n\n"
            "Chọn người nhận bên dưới. App sẽ áp dụng chỉ định riêng ở lượt xử lý tiếp theo."
        )
        return reply, _member_markup(members), "Đã mở danh sách nhân sự."

    if data.startswith("mbu:m:"):
        if state.get("flow") != "unassigned_assignee":
            return "Thao tác đã hết phiên. Hãy mở lại menu Phiếu chưa giao.", None, "Thao tác hết phiên."
        try:
            index = int(data.rsplit(":", 1)[1])
            requested = members[index]
            selected = state["selected"]
        except (ValueError, IndexError, KeyError, TypeError):
            return "Không xác định được nhân sự. Hãy mở lại danh sách phiếu.", None, "Nhân sự không hợp lệ."
        current = _current_unassigned_row(
            region.config_path, selected["transaction_id"], selected["subscriber_id"]
        )
        if current is None:
            states.pop(chat_id, None)
            return "Phiếu vừa được xử lý; không lưu chỉ định. Hãy làm mới danh sách.", None, "Phiếu đã thay đổi."
        from .config import load_config
        from .ledger import Ledger

        config = load_config(region.config_path)
        Ledger(config.database).set_manual_override(
            current["transaction_id"], current["subscriber_id"], requested
        )
        states.pop(chat_id, None)
        worker_active = _active_worker(data_root / f"{region.key}-worker-state.json")
        if worker_active:
            status = "App sẽ giao theo chỉ định ở lượt xử lý tiếp theo."
        else:
            status = "Chỉ định đã lưu; app sẽ áp dụng khi được mở/chạy tiếp."
        return (
            f"✅ Đã chỉ định {current['transaction_id']} / "
            f"{current['subscriber_id'] or '—'} cho {requested}.\n{status}\n"
            "OneBSS và Google Sheet chỉ cập nhật sau khi app giao thành công.",
            None,
            f"Đã chỉ định cho {requested}.",
        )
    return "Nút này không còn hợp lệ. Hãy mở lại menu Phiếu chưa giao.", None, "Nút không hợp lệ."


def _pid_running(value: object) -> bool:
    try:
        pid = int(value)
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except (TypeError, ValueError, OSError):
        return False


def _resume_command(update: dict, allowed_chat_id: str) -> bool:
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    if (
        str(chat.get("id", "")) != allowed_chat_id.strip()
        or chat.get("type") != "private"
    ):
        return False
    return bool(re.fullmatch(r"/resume(?:@\w+)?", str(message.get("text", "")).strip(), re.I))


def _settings(data_root: Path, region_key: str) -> tuple[bool, str]:
    try:
        values = json.loads((data_root / "gui-settings.json").read_text(encoding="utf-8"))
        region = values.get("regions", {}).get(region_key, {}).get("telegram", {})
        return bool(region.get("enabled")), str(region.get("chat_id", "")).strip()
    except (OSError, ValueError, TypeError):
        return False, ""


def _active_worker(path: Path) -> bool:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    if state.get("starting"):
        return True
    if _pid_running(state.get("pid")):
        return True
    path.unlink(missing_ok=True)
    return False


def _gui_running(data_root: Path) -> bool:
    try:
        pid = (data_root / "ats-onebss-gui.lock").read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        return False
    return _pid_running(pid)


def _write_resume_request(data_root: Path, region_key: str) -> None:
    path = data_root / f"remote-resume-{region_key}.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"region": region_key}), encoding="utf-8")
    temporary.replace(path)


def _launch_app(region_key: str, *, remote_control: bool = False) -> None:
    if getattr(sys, "frozen", False):
        bundle = next(
            (parent for parent in Path(sys.executable).resolve().parents if parent.suffix == ".app"),
            None,
        )
        if bundle is None:
            raise RuntimeError("Không xác định được ứng dụng ATS OneBSS để mở lại.")
        mode = "--remote-control" if remote_control else "--resume"
        command = ["/usr/bin/open", "-a", str(bundle), "--args", mode, region_key]
    else:
        mode = "--remote-control" if remote_control else "--resume"
        command = [sys.executable, "-m", "ats_onebss.gui_main", mode, region_key]
    subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def run_supervisor(region_key: str) -> None:
    """Keep the authorized Telegram menu available alongside the app worker."""
    if sys.platform != "darwin":
        return
    import fcntl

    from .gui import (
        load_app_region_catalog, prepare_runtime_root, region_member_names,
        resource_root, user_data_root,
    )

    data_root = user_data_root()
    data_root.mkdir(parents=True, exist_ok=True)
    runtime_root = prepare_runtime_root()
    catalog = load_app_region_catalog(
        runtime_root / "regions.toml", resource_root() / "regions.toml"
    )
    region = catalog.get(region_key)
    members = region_member_names(region)
    lock_path = data_root / f"telegram-supervisor-{region_key}.lock"
    with lock_path.open("a+") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        log_path = data_root / "logs" / f"{region_key}-supervisor.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        def log(message: str) -> None:
            with log_path.open("a", encoding="utf-8") as output:
                output.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")

        offset: int | None = None
        initialized = False
        commands_installed = False
        conversations: dict[str, dict] = {}
        state_path = data_root / f"{region_key}-worker-state.json"
        sent_remote_results: set[str] = set()
        while True:
            try:
                enabled, chat_id = _settings(data_root, region_key)
                token = load_bot_token(region_key) if enabled and chat_id else ""
                if not token:
                    time.sleep(5)
                    continue
                if not commands_installed:
                    try:
                        set_bot_commands(token)
                        log("Đã cập nhật menu lệnh Telegram cho Miền Bắc.")
                    except TelegramError as error:
                        log(f"Không cập nhật được menu Telegram; vẫn tiếp tục nghe lệnh: {error}")
                    commands_installed = True
                result_path = data_root / f"remote-result-{region_key}.json"
                try:
                    result = json.loads(result_path.read_text(encoding="utf-8"))
                    request_id = str(result.get("request_id", ""))
                    if request_id and request_id not in sent_remote_results:
                        send_message(token, chat_id, str(result.get("message", "Lệnh từ xa đã hoàn tất.")))
                        sent_remote_results.add(request_id)
                        result_path.unlink(missing_ok=True)
                except (OSError, ValueError, TypeError):
                    pass
                if not initialized:
                    updates = _telegram_updates(token, None, 0)
                    offset = max(
                        (int(update.get("update_id", -1)) for update in updates),
                        default=-1,
                    ) + 1
                    initialized = True
                    time.sleep(2)
                    continue
                updates = _telegram_updates(token, offset, 0)
                for update in updates:
                    try:
                        offset = max(offset or 0, int(update.get("update_id", -1)) + 1)
                    except (TypeError, ValueError):
                        continue
                    if update.get("callback_query"):
                        callback = update["callback_query"]
                        callback_id = str(callback.get("id", ""))
                        try:
                            reply, markup, acknowledgement = _handle_bot_callback(
                                update, chat_id, region, members, conversations,
                                data_root,
                            )
                        except Exception as error:
                            log(
                                "Lỗi xử lý nút Phiếu chưa giao Telegram: "
                                f"{type(error).__name__}: {error}"
                            )
                            reply, markup, acknowledgement = (
                                "Không xử lý được nút này. Hãy làm mới danh sách hoặc thử lại.",
                                None,
                                "Có lỗi khi xử lý.",
                            )
                        try:
                            if callback_id:
                                answer_callback_query(
                                    token, callback_id, acknowledgement
                                )
                            source_message = callback.get("message") or {}
                            source_chat = source_message.get("chat") or {}
                            message_id = source_message.get("message_id")
                            if (
                                reply is not None
                                and str(source_chat.get("id", "")) == chat_id
                                and message_id is not None
                            ):
                                edit_message_text(
                                    token, chat_id, int(message_id), reply, markup
                                )
                        except TelegramError as error:
                            log(f"Không gửi được phản hồi nút Telegram: {error}")
                        continue
                    message_text = _command_text(update, chat_id)
                    if message_text is None:
                        continue
                    otp = _otp_from_update_for_waiter(update, chat_id)
                    if otp:
                        _store_otp_for_waiter(chat_id, otp)
                        continue
                    # Ignore a bare OTP arriving just as login is finishing;
                    # otherwise it falls through to the menu's generic reply.
                    # Numeric inputs remain valid inside an active menu flow.
                    if _is_unmatched_otp(update, chat_id, conversations):
                        continue
                    try:
                        resume_requested, reply = _handle_bot_message(
                            message_text, chat_id, region_key, token, data_root,
                            region, members, conversations, log=log,
                        )
                    except Exception as error:
                        log(f"Lỗi xử lý menu Telegram: {type(error).__name__}: {error}")
                        reply = "Không xử lý được yêu cầu. Kiểm tra nhật ký app hoặc thử lại."
                        resume_requested = False
                    if resume_requested:
                        if _active_worker(state_path):
                            reply = "Đã tiếp tục giao tự động. App đang chạy sẽ tiếp tục ở ranh giới xử lý an toàn kế tiếp."
                        else:
                            reply = (
                                "Đã nhận /resume. ATS OneBSS đang khởi động lại "
                                "chế độ giao phiếu."
                            )
                            if _gui_running(data_root):
                                _write_resume_request(data_root, region_key)
                            else:
                                _launch_app(region_key)
                            log("Đã nhận lệnh /resume từ Chat ID được cấu hình.")
                            time.sleep(1)
                    if reply:
                        pending_markup = conversations.get(chat_id, {}).pop(
                            "reply_markup", None
                        )
                        menu_requested = message_text.casefold() in {
                            "/start", "/menu", "menu", "📋 menu"
                        }
                        send_message(
                            token,
                            chat_id,
                            reply,
                            reply_markup=(
                                pending_markup
                                or (MENU_KEYBOARD if menu_requested else None)
                            ),
                        )
                time.sleep(2)
            except TelegramError as error:
                log(f"Không đọc được lệnh Telegram: {error}")
                time.sleep(10)
            except Exception as error:
                log(f"Lỗi giám sát Telegram: {type(error).__name__}: {error}")
                time.sleep(10)
