from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .telegram import (
    TelegramError,
    _otp_from_update_for_waiter,
    _store_otp_for_waiter,
    _telegram_updates,
    load_bot_token,
    send_message,
    set_bot_commands,
)


MENU_KEYBOARD = {
    "keyboard": [
        [{"text": "🔐 Login"}, {"text": "🔎 Tìm phiếu"}],
        [{"text": "🔁 Giao lại phiếu"}, {"text": "🏖 Thêm nghỉ phép"}],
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


def _menu_text() -> str:
    return (
        "ATS OneBSS — Miền Bắc\n"
        "/resume — đăng nhập/tiếp tục\n"
        "/tim — tra cứu phiếu theo mã\n"
        "/giaolai — yêu cầu giao lại phiếu\n"
        "/nghiphep — thêm lịch nghỉ\n"
        "/huy — hủy thao tác đang nhập"
    )


def _matching_member(value: str, members: tuple[str, ...]) -> str | None:
    key = value.strip().casefold()
    return next((name for name in members if name.casefold() == key), None)


def _lookup_text(rows: list[dict[str, str]]) -> str:
    if not rows:
        return "Không tìm thấy mã phiếu trong sổ giao cục bộ của app."
    lines = ["Kết quả trong sổ giao gần nhất của ATS OneBSS:"]
    for row in rows[:10]:
        lines.append(
            f"• Mã phiếu: {row['transaction_id']}\n"
            f"  Mã thuê bao: {row['subscriber_id'] or '—'}\n"
            f"  Tên KH/TB: {row['customer_name'] or row['subscriber_name'] or '—'}\n"
            f"  Dịch vụ: {row['service'] or '—'}\n"
            f"  Người nhận gần nhất: {row['assignee'] or '—'}"
        )
    lines.append("Lưu ý: đây là người nhận gần nhất app đã ghi nhận.")
    return "\n".join(lines)


def _handle_bot_message(
    text: str, chat_id: str, region_key: str, token: str,
    data_root: Path, region, members: tuple[str, ...], states: dict[str, dict],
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
    if normalized in {"🔐 login", "/resume"}:
        state.clear()
        return True, None
    if normalized in {"🔎 tìm phiếu", "/tim"}:
        state.clear()
        state["flow"] = "lookup"
        return False, "Gửi mã giao dịch cần tìm."
    if normalized in {"🔁 giao lại phiếu", "/giaolai"}:
        state.clear()
        state["flow"] = "reassign_ticket"
        return False, "Gửi mã giao dịch của phiếu đã giao cần giao lại."
    if normalized in {"🏖 thêm nghỉ phép", "/nghiphep"}:
        state.clear()
        state["flow"] = "leave_member"
        return False, "Gửi đúng tên nhân sự muốn thêm lịch nghỉ."

    flow = state.get("flow")
    if flow == "lookup":
        state.clear()
        config = load_config(region.config_path)
        return False, _lookup_text(Ledger(config.database).find_assignments(text))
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
        return False, (
            f"Phiếu {rows[0]['transaction_id']} / {rows[0]['subscriber_id']} hiện app ghi nhận "
            f"người nhận {rows[0]['assignee']}. Gửi tên nhân sự nhận mới."
        )
    if flow == "reassign_subscriber":
        rows = state.get("rows", [])
        row = next((item for item in rows if item["subscriber_id"].casefold() == text.casefold()), None)
        if row is None:
            return False, "Không khớp mã thuê bao trong kết quả. Gửi đúng mã hoặc /huy."
        state.update(flow="reassign_member", row=row)
        return False, f"Phiếu đang ghi nhận {row['assignee']}. Gửi tên nhân sự nhận mới."
    if flow == "reassign_member":
        member = _matching_member(text, members)
        if member is None:
            return False, "Tên nhân sự không có trong danh sách Miền Bắc. Gửi lại tên chính xác hoặc /huy."
        row = state["row"]
        if member.casefold() == row["assignee"].casefold():
            state.clear()
            return False, "Phiếu hiện đã ghi nhận người này; không cần giao lại."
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


def _launch_app(region_key: str) -> None:
    if getattr(sys, "frozen", False):
        bundle = next(
            (parent for parent in Path(sys.executable).resolve().parents if parent.suffix == ".app"),
            None,
        )
        if bundle is None:
            raise RuntimeError("Không xác định được ứng dụng ATS OneBSS để mở lại.")
        command = ["/usr/bin/open", "-a", str(bundle), "--args", "--resume", region_key]
    else:
        command = [sys.executable, "-m", "ats_onebss.gui_main", "--resume", region_key]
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
                    message_text = _command_text(update, chat_id)
                    if message_text is None:
                        continue
                    otp = _otp_from_update_for_waiter(update, chat_id)
                    if otp:
                        _store_otp_for_waiter(chat_id, otp)
                        continue
                    try:
                        resume_requested, reply = _handle_bot_message(
                            message_text, chat_id, region_key, token, data_root,
                            region, members, conversations,
                        )
                    except Exception as error:
                        log(f"Lỗi xử lý menu Telegram: {type(error).__name__}: {error}")
                        reply = "Không xử lý được yêu cầu. Kiểm tra nhật ký app hoặc thử lại."
                        resume_requested = False
                    if resume_requested:
                        if _active_worker(state_path):
                            reply = "ATS OneBSS đang chạy; đã bỏ qua lệnh đăng nhập mới."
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
                        send_message(
                            token,
                            chat_id,
                            reply,
                            reply_markup=(MENU_KEYBOARD if message_text.casefold() in {
                                "/start", "/menu", "menu", "📋 menu"
                            } else None),
                        )
                time.sleep(2)
            except TelegramError as error:
                log(f"Không đọc được lệnh Telegram: {error}")
                time.sleep(10)
            except Exception as error:
                log(f"Lỗi giám sát Telegram: {type(error).__name__}: {error}")
                time.sleep(10)
