import ats_onebss.telegram as telegram
import ats_onebss.remote as remote


def test_reply_menu_groups_unassigned_and_read_tickets_together():
    rows = remote.MENU_KEYBOARD["keyboard"]

    assert len(rows) == 5
    assert [button["text"] for button in rows[2]] == [
        "🗂 Phiếu chưa giao", "📖 Đọc phiếu"
    ]
    assert [button["text"] for button in rows[3]] == [
        "▶️ Bắt đầu tự động", "⏸ Dừng tự động"
    ]
from ats_onebss.ledger import Ledger
from ats_onebss.models import Assignment, Ticket
from decimal import Decimal
from types import SimpleNamespace


class FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return b'{"ok": true, "result": {"message_id": 1}}'


def test_send_message_posts_encoded_chat_and_text(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout, **kwargs):
        captured["url"] = request.full_url
        captured["body"] = request.data.decode("utf-8")
        captured["timeout"] = timeout
        captured["context"] = kwargs.get("context")
        return FakeResponse()

    monkeypatch.setattr(telegram, "urlopen", fake_urlopen)

    telegram.send_message("TOKEN", "-100123", "Lỗi đăng nhập")

    assert captured["url"].endswith("/botTOKEN/sendMessage")
    assert "chat_id=-100123" in captured["body"]
    assert "L%E1%BB%97i+%C4%91%C4%83ng+nh%E1%BA%ADp" in captured["body"]
    assert captured["timeout"] == 12
    if telegram.sys.platform == "darwin":
        assert captured["context"] is not None


def test_set_bot_commands_registers_menu_commands(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout, **kwargs):
        captured["url"] = request.full_url
        captured["body"] = request.data.decode("utf-8")
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(telegram, "urlopen", fake_urlopen)

    telegram.set_bot_commands("TOKEN")

    import json
    commands = json.loads(captured["body"])["commands"]
    assert captured["url"].endswith("/botTOKEN/setMyCommands")
    assert {item["command"] for item in commands} >= {
        "menu", "resume", "tim", "giaolai", "nghiphep", "chuagiao",
        "confirm", "huy", "chay", "dung", "capnhat"
    }


def test_telegram_updates_uses_macos_truststore(monkeypatch):
    calls = {}

    class FakeContext:
        def __init__(self, protocol):
            calls["protocol"] = protocol

    monkeypatch.setattr(telegram.sys, "platform", "darwin")
    monkeypatch.setitem(
        __import__("sys").modules,
        "truststore",
        type("Truststore", (), {"SSLContext": FakeContext}),
    )
    monkeypatch.setattr(
        telegram, "urlopen",
        lambda request, timeout, context=None: calls.update(
            request=request, timeout=timeout, context=context
        ) or FakeResponse(),
    )

    telegram._telegram_urlopen(telegram.Request("https://example.test"), 7)

    assert calls["protocol"] == telegram.ssl.PROTOCOL_TLS_CLIENT
    assert calls["timeout"] == 7
    assert isinstance(calls["context"], FakeContext)


def test_resume_command_requires_configured_private_chat():
    update = {
        "message": {
            "chat": {"id": 12345, "type": "private"},
            "text": "/resume@atsonebss_bot",
        }
    }
    assert remote._resume_command(update, "12345")
    assert not remote._resume_command(update, "999")
    update["message"]["chat"]["type"] = "group"
    assert not remote._resume_command(update, "12345")


def test_menu_handler_starts_lookup_and_reassignment_flows():
    states = {}
    is_resume, reply = remote._handle_bot_message(
        "/menu", "12345", "north", "TOKEN", __import__("pathlib").Path("/tmp"),
        None, (), states,
    )
    assert not is_resume
    assert "/tim" in reply and "/giaolai" in reply and "/nghiphep" in reply

    is_resume, reply = remote._handle_bot_message(
        "🔎 Tìm phiếu", "12345", "north", "TOKEN", __import__("pathlib").Path("/tmp"),
        None, (), states,
    )
    assert not is_resume
    assert states["12345"]["flow"] == "lookup"
    assert "mã giao dịch" in reply.casefold()


def test_lookup_merges_assigned_and_unassigned_by_transaction_and_subscriber(tmp_path):
    ledger = Ledger(tmp_path / "lookup.db")
    assignment = ledger.stage(Assignment(
        Ticket("GD-200", "TB-1", "Fiber", customer_name="Khách A"),
        ("An",), Decimal("17"), 3,
    ))
    ledger.mark(assignment, "onebss_saved")
    ledger.remember_unassigned([
        Ticket("GD-200", "TB-2", "Mega NT", customer_name="Khách B"),
    ], {"GD-200|TB-2": "Thiếu quy tắc"})

    rows = remote._find_all_ticket_rows(ledger, " gd-200 ")

    assert [(row["subscriber_id"], row["ticket_status"]) for row in rows] == [
        ("TB-1", "Đã giao"), ("TB-2", "Chưa giao"),
    ]
    markup = remote._lookup_markup(rows)
    assert markup["inline_keyboard"][0][0]["callback_data"].startswith("mbs:r:0:")
    assert markup["inline_keyboard"][1][0]["callback_data"].startswith("mbs:a:1:")
    text = remote._lookup_text(rows)
    assert "Khách A" in text and "Khách B" in text


def test_lookup_searches_all_six_ticket_fields(tmp_path):
    ledger = Ledger(tmp_path / "lookup-fields.db")
    assigned = ledger.stage(Assignment(
        Ticket(
            "GD-200", "TB-1", "Fiber", customer_name="Công ty Ánh Dương",
            subscriber_name="Đường truyền kế toán",
        ),
        ("Nguyễn Duy Thành",), Decimal("17"), 3,
    ))
    ledger.mark(assigned, "onebss_saved")
    ledger.remember_unassigned([
        Ticket(
            "GD-201", "TB-2", "Mega NT", customer_name="Công ty Sao Mai",
            subscriber_name="Đường truyền dự phòng",
        ),
    ], {"GD-201|TB-2": "Thiếu quy tắc"})

    searches = {
        "gd-200": "GD-200",
        "tb-1": "GD-200",
        "ánh dương": "GD-200",
        "kế toán": "GD-200",
        "fiber": "GD-200",
        "duy thành": "GD-200",
        "sao mai": "GD-201",
    }
    for query, expected_transaction in searches.items():
        rows = remote._find_all_ticket_rows(ledger, query)
        assert [row["transaction_id"] for row in rows] == [expected_transaction]


def test_remote_start_and_stop_toggle_dispatch_pause(tmp_path, monkeypatch):
    database = tmp_path / "north.db"
    config = SimpleNamespace(database=database)
    monkeypatch.setattr("ats_onebss.config.load_config", lambda _path: config)
    region = SimpleNamespace(config_path=tmp_path / "config.toml")
    args = ("123", "north", "TOKEN", tmp_path / "support", region, ("An",), {})
    ledger = Ledger(database)

    stopped = remote._handle_bot_message("/dung", *args)
    assert not stopped[0] and "tạm dừng" in stopped[1]
    assert ledger.dispatch_paused()

    started = remote._handle_bot_message("/chay", *args)
    assert started[0]
    assert not ledger.dispatch_paused()


def test_remote_update_queues_request_and_launches_idle_gui(tmp_path, monkeypatch):
    config = SimpleNamespace(database=tmp_path / "north.db")
    monkeypatch.setattr("ats_onebss.config.load_config", lambda _path: config)
    monkeypatch.setattr(remote, "_active_worker", lambda _path: False)
    monkeypatch.setattr(remote, "_gui_running", lambda _root: False)
    launched = []
    monkeypatch.setattr(
        remote, "_launch_app",
        lambda region_key, *, remote_control=False: launched.append((region_key, remote_control)),
    )
    region = SimpleNamespace(
        config_path=tmp_path / "config.toml", update_repository="owner/repo",
    )
    data_root = tmp_path / "support"
    data_root.mkdir()

    result = remote._handle_bot_message(
        "/capnhat", "123", "north", "TOKEN", data_root,
        region, ("An",), {},
    )

    request = __import__("json").loads(
        (data_root / "remote-command-north.json").read_text(encoding="utf-8")
    )
    assert not result[0] and "SHA-256" in result[1]
    assert request["action"] == "update" and request["region"] == "north"
    assert request["request_id"]
    assert launched == [("north", True)]


def test_remote_update_refuses_active_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "_active_worker", lambda _path: True)
    region = SimpleNamespace(update_repository="owner/repo")
    result = remote._handle_bot_message(
        "/capnhat", "123", "north", "TOKEN", tmp_path / "support",
        region, ("An",), {},
    )
    assert not result[0]
    assert "App đang giao phiếu" in result[1]


def test_unassigned_menu_lists_tickets_and_queues_exact_ticket_override(tmp_path, monkeypatch):
    database = tmp_path / "north.db"
    ledger = Ledger(database)
    ledger.remember_unassigned([
        Ticket("GD-100", "TB-1", "Fiber", customer_name="Khách A"),
        Ticket("GD-100", "TB-2", "Mega NT", customer_name="Khách B"),
    ], {"GD-100|TB-1": "Thiếu quy tắc", "GD-100|TB-2": "Thiếu quy tắc"})
    config = SimpleNamespace(database=database)
    monkeypatch.setattr("ats_onebss.config.load_config", lambda _path: config)
    region = SimpleNamespace(config_path=tmp_path / "config.toml", key="north")
    data_root = tmp_path / "support"
    states = {}
    args = ("123", "north", "TOKEN", data_root, region,
            ("An", "Bình"), states)

    is_resume, reply = remote._handle_bot_message("🗂 Phiếu chưa giao", *args)
    assert not is_resume
    assert "2 phiếu" in reply
    markup = states["123"].pop("reply_markup")
    first_ticket_callback = markup["inline_keyboard"][0][0]["callback_data"]
    second_ticket_callback = markup["inline_keyboard"][1][0]["callback_data"]
    assert first_ticket_callback.startswith("mbu:t:0:")
    assert second_ticket_callback.startswith("mbu:t:1:")

    update = {"callback_query": {
        "id": "cb-1", "data": second_ticket_callback,
        "message": {"chat": {"id": 123, "type": "private"}, "message_id": 50},
    }}
    reply, member_markup, _ack = remote._handle_bot_callback(
        update, "123", region, ("An", "Bình"), states, data_root
    )
    assert "GD-100 / TB-2" in reply
    assert member_markup["inline_keyboard"][0][0]["callback_data"] == "mbu:m:0"

    update["callback_query"]["data"] = "mbu:m:1"
    reply, final_markup, _ack = remote._handle_bot_callback(
        update, "123", region, ("An", "Bình"), states, data_root
    )
    assert "đã chỉ định" in reply.casefold()
    assert final_markup is None
    assert ledger.manual_overrides() == {"GD-100|TB-2": "Bình"}
    assert states.get("123") is None


def test_unassigned_inline_buttons_reject_other_chat(tmp_path):
    region = SimpleNamespace(config_path=tmp_path / "config.toml", key="north")
    update = {"callback_query": {
        "id": "cb-1", "data": "mbu:t:0",
        "message": {"chat": {"id": 999, "type": "private"}, "message_id": 50},
    }}
    reply, markup, acknowledgement = remote._handle_bot_callback(
        update, "123", region, ("An",), {}, tmp_path
    )
    assert reply is None and markup is None
    assert "không được phép" in acknowledgement


def test_unassigned_list_is_paginated_and_has_ticket_action_buttons():
    rows = [
        {"transaction_id": f"GD-{index}", "subscriber_id": f"TB-{index}",
         "service": "Fiber", "customer_name": "KH", "subscriber_name": "",
         "reason": "Thiếu quy tắc"}
        for index in range(12)
    ]
    markup = remote._unassigned_page_markup(rows, 1)
    assert len(markup["inline_keyboard"]) == 6
    assert markup["inline_keyboard"][0][0]["callback_data"].startswith("mbu:t:5:")
    assert markup["inline_keyboard"][-1][0]["callback_data"] == "mbu:p:0"
    assert "trang 2/3" in remote._unassigned_page_text(rows, 1)


def test_private_chat_filter_rejects_unauthorized_and_group_messages():
    message = {"message": {"chat": {"id": 456, "type": "private"}, "text": "/menu"}}
    assert remote._command_text(message, "123") is None
    message["message"]["chat"] = {"id": 123, "type": "group"}
    assert remote._command_text(message, "123") is None


def test_telegram_reassignment_requires_confirmation_and_queues_existing_worker(tmp_path, monkeypatch):
    database = tmp_path / "north.db"
    ledger = Ledger(database)
    assignment = ledger.stage(
        Assignment(
            Ticket("GD-100", "TB-1", "Fiber", customer_name="Khách A"),
            ("An",), Decimal("17"), 3,
        )
    )
    ledger.mark(assignment, "onebss_saved")
    config = SimpleNamespace(database=database)
    monkeypatch.setattr(
        "ats_onebss.config.load_config", lambda _path: config
    )
    region = SimpleNamespace(config_path=tmp_path / "config.toml")
    states = {}
    data_root = tmp_path / "support"
    args = ("123", "north", "TOKEN", data_root, region, ("An", "Bình"), states)

    start = remote._handle_bot_message("/giaolai", *args)
    assert not start[0] and "Gửi mã giao dịch" in start[1]
    ticket = remote._handle_bot_message("GD-100", *args)
    assert "người nhận An" in ticket[1] and "Chọn nhân sự nhận mới" in ticket[1]
    assert [button["text"] for row in states["123"]["reply_markup"]["inline_keyboard"][:-1]
            for button in row] == ["An", "Bình"]
    callback = {"callback_query": {
        "message": {"chat": {"id": "123", "type": "private"}},
        "data": "mbr:m:1",
    }}
    selected, markup, _ack = remote._handle_bot_callback(
        callback, "123", region, ("An", "Bình"), states, data_root
    )
    assert "Đến: Bình" in selected and markup is None
    reply = remote._handle_bot_message("Bình", *args)[1]
    assert "Gửi /xacnhan" in reply
    assert ledger.next_reassignment() is None
    confirmation = remote._handle_bot_message("/confirm", *args)[1]
    assert "Đã lưu yêu cầu giao lại" in confirmation
    command = ledger.next_reassignment()
    assert command["ledger_key"] == assignment.ledger_key
    assert command["requested_assignee"] == "Bình"


def test_telegram_leave_flow_saves_calendar_entry(tmp_path, monkeypatch):
    calendar_path = tmp_path / "attendance.json"
    config = SimpleNamespace(
        database=tmp_path / "north.db", attendance_calendar_file=calendar_path,
    )
    monkeypatch.setattr("ats_onebss.config.load_config", lambda _path: config)
    region = SimpleNamespace(config_path=tmp_path / "config.toml")
    states = {}
    args = ("123", "north", "TOKEN", tmp_path / "support", region,
            ("Phạm Thị Duyên",), states)

    remote._handle_bot_message("/nghiphep", *args)
    assert states["123"]["reply_markup"]["inline_keyboard"][0][0]["text"] == "Phạm Thị Duyên"
    assert "YYYY-MM-DD" in remote._handle_bot_message("Phạm Thị Duyên", *args)[1]
    remote._handle_bot_message("2026-12-10 | 2026-12-10", *args)
    assert "phần trăm" in remote._handle_bot_message("full", *args)[1]
    reply = remote._handle_bot_message("3", *args)[1]

    assert "trừ 3%/ngày" in reply
    import json
    entry = json.loads(calendar_path.read_text(encoding="utf-8"))["leave"][0]
    assert entry == {
        "member": "Phạm Thị Duyên", "start_date": "2026-12-10",
        "end_date": "2026-12-10", "session": "full",
        "deduction_percent": "3",
    }


def test_telegram_leave_flow_can_choose_member_from_inline_list(tmp_path, monkeypatch):
    config = SimpleNamespace(
        database=tmp_path / "north.db", attendance_calendar_file=tmp_path / "attendance.json",
    )
    monkeypatch.setattr("ats_onebss.config.load_config", lambda _path: config)
    region = SimpleNamespace(config_path=tmp_path / "config.toml")
    states = {"123": {"flow": "leave_member"}}
    callback = {"callback_query": {
        "message": {"chat": {"id": "123", "type": "private"}},
        "data": "mlv:m:1",
    }}

    reply, markup, _ack = remote._handle_bot_callback(
        callback, "123", region, ("An", "Bình"), states, tmp_path / "support"
    )

    assert "Đã chọn Bình" in reply
    assert markup is None
    assert states["123"]["flow"] == "leave_dates"
    assert states["123"]["member"] == "Bình"


def test_notifier_suppresses_immediate_duplicate(monkeypatch):
    messages = []
    monkeypatch.setattr(
        telegram, "send_message", lambda token, chat_id, text: messages.append(text)
    )
    notifier = telegram.TelegramNotifier(
        token="TOKEN", chat_id="123", region_name="Miền Bắc"
    )

    assert notifier.notify_error("Chu kỳ gặp lỗi", RuntimeError("checkbox"))
    assert not notifier.notify_error("Chu kỳ gặp lỗi", RuntimeError("checkbox"))

    assert len(messages) == 1
    assert "Miền Bắc" in messages[0]
    assert "checkbox" in messages[0]


def test_safe_error_redacts_token():
    assert "SECRET" not in telegram._safe_error(
        RuntimeError("URL contains SECRET"), "SECRET"
    )


def test_otp_accepts_only_numeric_code_from_configured_chat(monkeypatch, tmp_path):
    messages = []
    waiter_path = tmp_path / "otp.waiting"
    monkeypatch.setattr(telegram, "_otp_waiter_path", lambda _chat: waiter_path)
    mailbox = {"code": None}

    def fake_updates(*_args):
        raise AssertionError("OTP waiter must not race the supervisor getUpdates consumer")

    def fake_take(_chat):
        assert telegram._otp_waiter_active("123")
        code, mailbox["code"] = mailbox["code"], None
        return code

    def fake_sleep(_seconds):
        mailbox["code"] = "908172"

    monkeypatch.setattr(telegram, "_telegram_updates", fake_updates)
    monkeypatch.setattr(telegram, "_take_otp_for_waiter", fake_take)
    monkeypatch.setattr(telegram.time, "sleep", fake_sleep)
    monkeypatch.setattr(
        telegram, "send_message", lambda _token, _chat, message: messages.append(message)
    )

    assert telegram.wait_for_otp("TOKEN", "123", "Miền Bắc", 2) == "908172"
    assert "OTP" in messages[0]
    assert not waiter_path.exists()


def test_numeric_ticket_is_only_routed_as_otp_during_otp_wait(monkeypatch, tmp_path):
    waiter_path = tmp_path / "otp.waiting"
    monkeypatch.setattr(telegram, "_otp_waiter_path", lambda _chat: waiter_path)
    update = {"message": {"chat": {"id": 123, "type": "private"}, "text": "00054252"}}

    assert telegram._otp_from_update_for_waiter(update, "123") is None
    waiter_path.touch()
    assert telegram._otp_from_update_for_waiter(update, "123") == "00054252"


def test_otp_parser_rejects_text_and_untrusted_chat():
    update = {"message": {"chat": {"id": 456}, "text": "111111"}}
    assert telegram._otp_from_update(update, "123") is None
    update["message"]["chat"]["id"] = 123
    update["message"]["text"] = "Mã là 111111"
    assert telegram._otp_from_update(update, "123") is None
    update["message"]["text"] = "111111"
    update["message"]["chat"]["type"] = "group"
    assert telegram._otp_from_update(update, "123") is None


def test_late_otp_is_ignored_instead_of_replied_to_as_unknown(monkeypatch, tmp_path):
    waiter_path = tmp_path / "otp.waiting"
    monkeypatch.setattr(telegram, "_otp_waiter_path", lambda _chat: waiter_path)
    update = {"message": {"chat": {"id": 123, "type": "private"}, "text": "559218"}}

    assert remote._is_unmatched_otp(update, "123", {})
    assert not remote._is_unmatched_otp(update, "123", {"123": {"flow": "ticket_lookup"}})
    waiter_path.touch()
    assert not remote._is_unmatched_otp(update, "123", {})
