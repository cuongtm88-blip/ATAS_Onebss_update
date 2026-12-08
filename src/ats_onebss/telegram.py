from __future__ import annotations

import json
import hashlib
import os
import re
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


TELEGRAM_TOKEN_ENV = "ATS_ONEBSS_TELEGRAM_TOKEN"
TELEGRAM_CHAT_ID_ENV = "ATS_ONEBSS_TELEGRAM_CHAT_ID"
TELEGRAM_REGION_ENV = "ATS_ONEBSS_TELEGRAM_REGION"
KEYCHAIN_ACCOUNT = "bot-token"


class TelegramError(RuntimeError):
    pass


def keychain_service(region_key: str) -> str:
    cleaned = "".join(
        character if character.isalnum() or character in "-_." else "-"
        for character in region_key.strip().lower()
    )
    return f"vn.cnttdvs.ats-onebss.telegram.{cleaned or 'default'}"


def save_bot_token(region_key: str, token: str) -> None:
    """Store a Telegram bot token outside the JSON/config files."""
    if sys.platform != "darwin":
        raise TelegramError(
            "Bản hiện tại chỉ hỗ trợ lưu Telegram token trong Keychain macOS."
        )
    value = token.strip()
    if not value:
        raise TelegramError("Telegram Bot Token không được để trống.")
    result = subprocess.run(
        [
            "/usr/bin/security",
            "add-generic-password",
            "-U",
            "-s",
            keychain_service(region_key),
            "-a",
            KEYCHAIN_ACCOUNT,
            "-w",
            value,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "Không rõ nguyên nhân").strip()
        raise TelegramError(f"Không lưu được token vào Keychain: {detail}")


def load_bot_token(region_key: str) -> str:
    if sys.platform != "darwin":
        return ""
    result = subprocess.run(
        [
            "/usr/bin/security",
            "find-generic-password",
            "-s",
            keychain_service(region_key),
            "-a",
            KEYCHAIN_ACCOUNT,
            "-w",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _safe_error(error: BaseException, token: str = "") -> str:
    message = str(error).strip() or error.__class__.__name__
    if token:
        message = message.replace(token, "[TOKEN ĐÃ ẨN]")
    return message[:1200]


def _telegram_urlopen(request: Request, timeout: int):
    """Use macOS system trust roots without disabling TLS verification."""
    if sys.platform == "darwin":
        import truststore

        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        return urlopen(request, timeout=timeout, context=context)
    return urlopen(request, timeout=timeout)


def send_message(
    token: str, chat_id: str, message: str, timeout: int = 12,
    reply_markup: dict | None = None,
) -> None:
    clean_token = token.strip()
    clean_chat_id = chat_id.strip()
    if not clean_token:
        raise TelegramError("Chưa nhập Telegram Bot Token.")
    if not clean_chat_id:
        raise TelegramError("Chưa nhập Telegram Chat ID.")
    fields = {
        "chat_id": clean_chat_id,
        "text": message[:4000],
        "disable_web_page_preview": "true",
    }
    if reply_markup is not None:
        fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    body = urlencode(fields).encode("utf-8")
    request = Request(
        f"https://api.telegram.org/bot{clean_token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with _telegram_urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        try:
            payload = json.loads(error.read().decode("utf-8"))
            description = str(payload.get("description", "")).strip()
        except (ValueError, OSError):
            description = ""
        detail = description or f"HTTP {error.code}"
        raise TelegramError(f"Telegram từ chối yêu cầu: {detail}") from None
    except (URLError, TimeoutError, OSError) as error:
        raise TelegramError(
            "Không kết nối được Telegram: " + _safe_error(error, clean_token)
        ) from None
    except ValueError:
        raise TelegramError("Telegram trả về dữ liệu không hợp lệ.") from None
    if not payload.get("ok"):
        raise TelegramError(
            "Telegram không xác nhận gửi tin: "
            + str(payload.get("description", "Không rõ nguyên nhân"))
        )


def edit_message_text(
    token: str, chat_id: str, message_id: int, message: str,
    reply_markup: dict | None = None, timeout: int = 12,
) -> None:
    """Edit a bot message used for the unassigned-ticket inline menu."""
    fields = {
        "chat_id": str(chat_id).strip(),
        "message_id": str(int(message_id)),
        "text": message[:4000],
        "disable_web_page_preview": "true",
    }
    if reply_markup is not None:
        fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    request = Request(
        f"https://api.telegram.org/bot{token.strip()}/editMessageText",
        data=urlencode(fields).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with _telegram_urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
        raise TelegramError(
            "Không cập nhật được menu phiếu chưa giao: "
            + _safe_error(error, token.strip())
        ) from None
    if not payload.get("ok"):
        description = str(payload.get("description", "Không rõ nguyên nhân"))
        if "message is not modified" in description.casefold():
            return
        raise TelegramError(f"Telegram không cập nhật được menu: {description}")


def answer_callback_query(
    token: str, callback_query_id: str, text: str = "", timeout: int = 12,
) -> None:
    """Acknowledge an inline button so Telegram dismisses its loading state."""
    fields = {
        "callback_query_id": str(callback_query_id),
        "text": text[:180],
    }
    request = Request(
        f"https://api.telegram.org/bot{token.strip()}/answerCallbackQuery",
        data=urlencode(fields).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with _telegram_urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
        raise TelegramError(
            "Không xác nhận được thao tác menu Telegram: "
            + _safe_error(error, token.strip())
        ) from None
    if not payload.get("ok"):
        raise TelegramError(
            "Telegram không xác nhận thao tác menu: "
            + str(payload.get("description", "Không rõ nguyên nhân"))
        )


def set_bot_commands(token: str) -> None:
    """Register the commands shown by Telegram's bot menu."""
    commands = [
        {"command": "menu", "description": "Mở menu ATS OneBSS"},
        {"command": "resume", "description": "Đăng nhập / tiếp tục giao phiếu"},
        {"command": "tim", "description": "Tìm phiếu theo mã giao dịch"},
        {"command": "giaolai", "description": "Yêu cầu giao lại phiếu"},
        {"command": "nghiphep", "description": "Thêm lịch nghỉ nhân sự"},
        {"command": "chuagiao", "description": "Xem phiếu chưa giao và chỉ định người nhận"},
        {"command": "confirm", "description": "Xác nhận giao lại phiếu"},
        {"command": "huy", "description": "Hủy thao tác đang nhập"},
    ]
    request = Request(
        f"https://api.telegram.org/bot{token.strip()}/setMyCommands",
        data=json.dumps({"commands": commands}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with _telegram_urlopen(request, timeout=12) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
        raise TelegramError(
            "Không cấu hình được menu bot Telegram: "
            + _safe_error(error, token.strip())
        ) from None
    if not payload.get("ok"):
        raise TelegramError(
            "Telegram từ chối cấu hình menu bot: "
            + str(payload.get("description", "Không rõ nguyên nhân"))
        )


def _otp_mailbox_path(chat_id: str) -> "Path":
    from pathlib import Path

    digest = hashlib.sha256(chat_id.strip().encode("utf-8")).hexdigest()[:16]
    return (
        Path.home() / "Library" / "Application Support" / "ATS-OneBSS"
        / f"telegram-otp-{digest}.json"
    )


def _otp_waiter_path(chat_id: str) -> "Path":
    return _otp_mailbox_path(chat_id).with_suffix(".waiting")


def _otp_waiter_active(chat_id: str) -> bool:
    """Return whether the app is currently waiting for an OTP in this chat."""
    path = _otp_waiter_path(chat_id)
    try:
        return time.time() - path.stat().st_mtime <= 180
    except OSError:
        return False


def _otp_from_update_for_waiter(update: dict, chat_id: str) -> str | None:
    # Bare numeric ticket IDs can look exactly like OTPs. Only divert a
    # numeric message while the login flow has explicitly marked an OTP wait.
    if not _otp_waiter_active(chat_id):
        return None
    return _otp_from_update(update, chat_id)


@contextmanager
def _mark_otp_waiting(chat_id: str):
    path = _otp_waiter_path(chat_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()), encoding="ascii")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def _store_otp_for_waiter(chat_id: str, code: str) -> None:
    """Bridge an OTP received by the menu listener to the login waiter."""
    path = _otp_mailbox_path(chat_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"code": code, "saved_at": time.time()}), encoding="utf-8"
    )
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(path)


def _take_otp_for_waiter(chat_id: str) -> str | None:
    path = _otp_mailbox_path(chat_id)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        return None
    try:
        if time.time() - float(payload.get("saved_at", 0)) > 180:
            return None
    except (TypeError, ValueError):
        return None
    code = str(payload.get("code", ""))
    return code if re.fullmatch(r"\d{4,8}", code) else None


def _telegram_updates(token: str, offset: int | None, timeout: int) -> list[dict]:
    query = {
        "timeout": max(0, min(timeout, 25)),
        "allowed_updates": '["message","callback_query"]',
    }
    if offset is not None:
        query["offset"] = offset
    request = Request(
        f"https://api.telegram.org/bot{token.strip()}/getUpdates?{urlencode(query)}",
        headers={"Accept": "application/json"},
    )
    try:
        with _updates_lock():
            with _telegram_urlopen(request, timeout=max(5, timeout + 5)) as response:
                payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        try:
            detail = json.loads(error.read().decode("utf-8")).get("description", "")
        except (ValueError, OSError, AttributeError):
            detail = ""
        if "webhook" in str(detail).casefold():
            raise TelegramError(
                "Bot Telegram đang bật webhook nên không thể nhận OTP bằng getUpdates."
            ) from None
        raise TelegramError("Không đọc được mã OTP từ Telegram.") from None
    except (URLError, TimeoutError, OSError, ValueError) as error:
        detail = _safe_error(error, token)
        raise TelegramError(f"Không đọc được mã OTP từ Telegram: {detail}") from None
    if not payload.get("ok") or not isinstance(payload.get("result"), list):
        raise TelegramError("Telegram không trả về danh sách tin nhắn OTP hợp lệ.")
    return payload["result"]


@contextmanager
def _updates_lock():
    """Serialize Telegram long-poll requests shared by the GUI and worker."""
    if sys.platform != "darwin":
        yield
        return
    import fcntl
    from pathlib import Path

    lock_path = (
        Path.home()
        / "Library"
        / "Application Support"
        / "ATS-OneBSS"
        / "telegram-getupdates.lock"
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _otp_from_update(update: dict, allowed_chat_id: str) -> str | None:
    message = update.get("message") or update.get("channel_post") or {}
    chat = message.get("chat") or {}
    if str(chat.get("id", "")) != str(allowed_chat_id).strip():
        return None
    if chat.get("type") not in (None, "private"):
        return None
    text = str(message.get("text", "")).strip()
    match = re.fullmatch(r"(?:/otp(?:@\w+)?\s+)?(\d{4,8})", text, re.IGNORECASE)
    return match.group(1) if match else None


def wait_for_otp(
    token: str, chat_id: str, region_name: str = "Miền Bắc",
    timeout_seconds: int = 180,
) -> str:
    """Accept only a numeric OTP sent by the configured Telegram chat."""
    with _mark_otp_waiting(chat_id):
        return _wait_for_otp_active(token, chat_id, region_name, timeout_seconds)


def _wait_for_otp_active(
    token: str, chat_id: str, region_name: str, timeout_seconds: int,
) -> str:
    deadline = time.monotonic() + timeout_seconds
    updates = _telegram_updates(token, None, 0)
    offset = max((int(item.get("update_id", -1)) for item in updates), default=-1) + 1
    send_message(
        token,
        chat_id,
        f"🔐 ATS OneBSS — {region_name}\nOneBSS đang chờ mã OTP. "
        "Hãy gửi riêng mã số (4–8 chữ số) hoặc /otp <mã> trong cuộc trò chuyện này. "
        "Mã OTP không được ghi vào nhật ký.",
    )
    while time.monotonic() < deadline:
        buffered_code = _take_otp_for_waiter(chat_id)
        if buffered_code:
            return buffered_code
        updates = _telegram_updates(token, offset, min(25, int(deadline - time.monotonic())))
        for update in updates:
            try:
                offset = max(offset, int(update.get("update_id", -1)) + 1)
            except (TypeError, ValueError):
                continue
            code = _otp_from_update(update, chat_id)
            if code:
                return code
    raise TelegramError("Hết thời gian chờ OTP Telegram (3 phút).")


@dataclass
class TelegramNotifier:
    token: str = ""
    chat_id: str = ""
    region_name: str = "ATS OneBSS"
    minimum_repeat_seconds: int = 300
    _last_signature: str = field(default="", init=False, repr=False)
    _last_sent_at: float = field(default=0.0, init=False, repr=False)

    @classmethod
    def from_environment(cls) -> "TelegramNotifier":
        return cls(
            token=os.environ.get(TELEGRAM_TOKEN_ENV, "").strip(),
            chat_id=os.environ.get(TELEGRAM_CHAT_ID_ENV, "").strip(),
            region_name=os.environ.get(
                TELEGRAM_REGION_ENV, "ATS OneBSS"
            ).strip()
            or "ATS OneBSS",
        )

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def notify_error(self, context: str, error: BaseException | str) -> bool:
        if not self.enabled:
            return False
        detail = _safe_error(
            error if isinstance(error, BaseException) else RuntimeError(error),
            self.token,
        )
        signature = f"{context}\n{detail}"
        now = time.monotonic()
        if (
            signature == self._last_signature
            and now - self._last_sent_at < self.minimum_repeat_seconds
        ):
            return False
        timestamp = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        send_message(
            self.token,
            self.chat_id,
            "\n".join(
                [
                    f"🚨 ATS OneBSS — {self.region_name}",
                    context,
                    f"Lỗi: {detail}",
                    f"Thời gian: {timestamp}",
                ]
            ),
        )
        self._last_signature = signature
        self._last_sent_at = now
        return True

    def notify_session_expiring(self, expires_at: int) -> None:
        if not self.enabled:
            return
        expiry = datetime.fromtimestamp(expires_at).astimezone().strftime(
            "%d/%m/%Y %H:%M:%S"
        )
        send_message(
            self.token,
            self.chat_id,
            "\n".join(
                [
                    f"⚠️ ATS OneBSS — {self.region_name}",
                    "Phiên đăng nhập OneBSS sẽ hết hạn trong 15 phút hoặc ít hơn.",
                    f"Thời điểm hết hạn dự kiến: {expiry}",
                ]
            ),
        )

    def notify_session_expired(self, expires_at: int | None = None) -> None:
        if not self.enabled:
            return
        expiry_line = (
            "Thời điểm hết hạn: "
            + datetime.fromtimestamp(expires_at).astimezone().strftime(
                "%d/%m/%Y %H:%M:%S"
            )
            if expires_at is not None else "OneBSS không còn hiển thị trang làm việc đã đăng nhập."
        )
        send_message(
            self.token,
            self.chat_id,
            "\n".join(
                [
                    f"🚨 ATS OneBSS — {self.region_name}",
                    "Phiên đăng nhập OneBSS đã hết hạn hoặc bị ngắt.",
                    expiry_line,
                    "Hãy đăng nhập lại trong ứng dụng.",
                ]
            ),
        )
