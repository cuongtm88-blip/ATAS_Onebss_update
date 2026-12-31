import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ats_onebss.browser import GoogleSheetClient
from ats_onebss.calendar_sync import HEADER
from ats_onebss.sheets_api import SheetsApi, SheetsApiError, ticket_timestamp


def make_client():
    session = SimpleNamespace(config=SimpleNamespace(
        sheet_write_method="api", sheet_url="https://docs.google.com/spreadsheets/d/test/edit",
        sheet_credentials_file=Path("unused.json"), timeout_ms=100,
        sheet_name="Tháng 12/2026", attendance_sheet_name="Lịch ATS",
        sheet_name_template="Tháng {month}/{year}", timezone="Asia/Ho_Chi_Minh",
        sheet_data_start_row=9,
        sheet_columns=("transaction_id", "subscriber_id", "service", "assignee"),
    ))
    return GoogleSheetClient(session)


def test_ticket_write_batches_and_skips_existing_rows():
    client = make_client()
    stamp = "15/12/2026 08:19"
    first = ["000054", "000001", "Fiber", "Nhân viên"]
    second = ["000054", "000002", "Fiber", "Nhân viên"]
    client.api.rows = AsyncMock(return_value=[
        *([[]] * 7), ["Ngày giao", "Mã giao dịch", "Mã thuê bao", "Dịch vụ", "Người thực hiện"],
        [stamp, *first],
    ])
    client.api.write_empty_rows = AsyncMock()
    asyncio.run(client.append_rows([first, second], [stamp, stamp]))
    client.api.write_empty_rows.assert_awaited_once_with(
        "Tháng 12/2026", 10, "E", [[ticket_timestamp(stamp), *second]], format_timestamp=True,
    )


def test_ticket_write_preserves_types_and_uses_one_batch():
    api = make_client().api
    data = [[46200.5, "00054", "00012"], [46200.5, "00055", "00013"]]
    api._request = AsyncMock(side_effect=[
        {}, {"sheets": [{"properties": {"title": "Tháng 12/2026", "sheetId": 12}}]},
        {}, {"values": data},
    ])
    asyncio.run(api.write_empty_rows("Tháng 12/2026", 9, "C", data, format_timestamp=True))
    call = api._request.await_args_list[2]
    assert call.args == ("POST", ":batchUpdate")
    write, date_format = call.kwargs["json"]["requests"]
    assert write["updateCells"]["rows"][0]["values"][1] == {
        "userEnteredValue": {"stringValue": "00054"},
    }
    assert date_format["repeatCell"]["range"]["endColumnIndex"] == 1


@pytest.mark.parametrize("responses,call_count", [
    ([{"values": [["=IF(TRUE,0,0)"]]}], 1),
    ([{}, SheetsApiError("timeout")], 2),
    ([{}, {"updatedRows": 1}, {"values": [["unexpected"]]}], 3),
])
def test_write_refuses_occupied_cells_or_unconfirmed_result(responses, call_count):
    api = make_client().api
    api._request = AsyncMock(side_effect=responses)
    with pytest.raises(SheetsApiError):
        asyncio.run(api.write_empty_rows("Lịch ATS", 2, "A", [["event"]]))
    assert api._request.await_count == call_count


def test_calendar_migrates_header_and_deduplicates():
    client = make_client()
    client.api.rows = AsyncMock(return_value=[HEADER[:-1], ["recorded"]])
    client.api.write_empty_rows = AsyncMock()
    event = ["new-event", *([""] * (len(HEADER) - 1))]
    asyncio.run(client.append_calendar_events([["recorded", *event[1:]], event], "Lịch ATS"))
    calls = client.api.write_empty_rows.await_args_list
    assert calls[0].args == ("Lịch ATS", 1, "L", [[HEADER[-1]]])
    assert calls[0].kwargs == {"first_column": "L"}
    assert calls[1].args == ("Lịch ATS", 3, "L", [event])


def test_reassignment_preserves_physical_row_after_blank():
    client = make_client()
    stamp = "15/12/2026 08:19"
    values = ["000054", "000001", "Fiber", "Người cũ"]
    client.api.rows = AsyncMock(side_effect=[
        [*([[]] * 9), [stamp, *values]], [values], [["Người cũ"]],
        [[*values[:3], "Người mới"]],
    ])
    client.api.update = AsyncMock()
    asyncio.run(client.replace_assignee({
        "sheet_timestamp": stamp, "transaction_id": values[0],
        "subscriber_id": values[1], "current_assignee": values[3],
    }, "Người mới"))
    client.api.update.assert_awaited_once_with("Tháng 12/2026", "E10", [["Người mới"]])


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_http_failures_are_reported_without_retry_or_response_body(monkeypatch, status):
    from unittest.mock import MagicMock

    api = make_client().api
    api.__dict__["credentials"] = object()
    session = MagicMock()
    session.__enter__.return_value.request.return_value.status_code = status
    monkeypatch.setattr("google.auth.transport.requests.AuthorizedSession", lambda *a, **k: session)
    with pytest.raises(SheetsApiError, match=f"HTTP {status}"):
        asyncio.run(api.update("Lịch ATS", "L1", [["deduction_percent"]]))
    session.__enter__.return_value.request.assert_called_once()


def test_api_month_balance_matches_xlsx_for_same_positions_and_values():
    from decimal import Decimal
    from io import BytesIO

    from openpyxl import Workbook

    client = make_client()
    client.session.config.sheet_name_template = "Tháng 12/2026"
    position_gap = [""] * 12
    rows = [
        ["Nhân sự thực hiện", "An", "Bình", *position_gap, "An"],
        [],
        ["Điểm quy đổi", 24.5, 0, *position_gap, 36],
        ["Tỉ lệ thực hiện trong nhóm", 0.4, "25,5%", *position_gap, 0.6],
    ]
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Tháng 122026"
    for row_number, row in enumerate(rows, start=2):
        for column, value in enumerate(row, start=1):
            worksheet.cell(row_number, column, value)
    worksheet["B5"].number_format = "0.0%"
    exported = BytesIO()
    workbook.save(exported)
    workbook.close()

    client.api.rows = AsyncMock(return_value=rows)
    api_balance = asyncio.run(client.read_month_balance())
    client.api.rows.assert_awaited_once_with(
        "Tháng 12/2026", "2:5", "UNFORMATTED_VALUE", date_time_render="FORMATTED_STRING",
    )

    client.api = None
    request = AsyncMock(return_value=SimpleNamespace(
        ok=True, body=AsyncMock(return_value=exported.getvalue()),
    ))
    client.session.context = SimpleNamespace(request=SimpleNamespace(get=request))
    xlsx_balance = asyncio.run(client.read_month_balance())
    assert api_balance == xlsx_balance
    assert api_balance.ratios == xlsx_balance.ratios
    assert set(api_balance.values()) == {Decimal("24.5"), Decimal("0"), Decimal("36")}
    assert set(api_balance.ratios.values()) == {Decimal("0.4"), Decimal("0.255"), Decimal("0.6")}
    assert request.await_args.args[0].endswith("/export?format=xlsx")


@pytest.mark.parametrize(("names", "points", "ratios", "message"), [
    ([], [24], [0.4], "Không xác định được hàng nhân sự"),
    ([""], [24], [0.4], "Thiếu tên nhân sự"),
    (["An"], ["#DIV/0!"], [0.4], "Điểm Google Sheet không hợp lệ cho An"),
    (["An"], [""], [0.4], "Điểm Google Sheet không hợp lệ cho An"),
    (["An"], ["15/12/2026"], [0.4], "Điểm Google Sheet không hợp lệ cho An"),
    (["An"], [24], ["#REF!"], "Tỷ lệ dòng 5 không hợp lệ cho An"),
    (["An"], [24], [], "Tỷ lệ dòng 5 không hợp lệ cho An"),
])
def test_api_month_balance_rejects_invalid_or_missing_cells(names, points, ratios, message):
    from ats_onebss.models import SheetBalanceError

    client = make_client()
    client.api.rows = AsyncMock(return_value=[
        ["Nhân sự thực hiện", *names] if names else [],
        [],
        ["Điểm quy đổi", *points],
        ["Tỉ lệ thực hiện trong nhóm", *ratios],
    ])
    with pytest.raises(SheetBalanceError, match=message):
        asyncio.run(client.read_month_balance())


def test_batch_rows_uses_ordered_ranges_and_keeps_empty_tabs():
    api = make_client().api
    tabs = ["Tháng 1/2026", "Tab d'ao", *[f"T{i}" for i in range(11)]]
    api._request = AsyncMock(side_effect=[
        {"valueRanges": [{"values": [["0001"]]}, *[{} for _ in range(11)]]},
        {"valueRanges": [{"values": [["0002"]]}]},
    ])
    assert asyncio.run(api.batch_rows(tabs, "A:E")) == [
        [["0001"]], *[[] for _ in range(11)], [["0002"]],
    ]
    first, second = api._request.await_args_list
    assert first.args == second.args == ("GET", "values:batchGet")
    assert first.kwargs["params"]["ranges"][:2] == ["'Tháng 1/2026'!A:E", "'Tab d''ao'!A:E"]
    assert second.kwargs["params"]["ranges"] == ["'T10'!A:E"]


def test_api_assignment_source_preserves_tab_order_visibility_and_ticket_keys():
    client = make_client()
    session = client.session
    session.page_for = AsyncMock(side_effect=AssertionError("Unexpected Chromium access"))
    session.config.sheet_name_template = "Tháng 12/2026"
    client.api.sheet_properties = AsyncMock(return_value=[
        {"title": "Tháng 12/2026", "index": 3, "hidden": True},
        {"title": "Tháng 10/2026", "index": 2},
        {"title": "Tổng hợp", "index": 0},
        {"title": "Tháng 11/2026", "index": 1},
        {"title": "Tháng 9/2026", "index": 4, "hidden": True},
    ])
    stamp = "15/12/2026 08:19"
    client.api.batch_rows = AsyncMock(return_value=[
        [[stamp, "000054", "000001", "SIP", "Nhân sự A"]],
        [[stamp, "000054", "000001", "SIP", "Nhân sự B"]],
        [[], ["15/12/2026 08:10", "000054", "000001", "SIP", "Người cũ"],
         [stamp, "000054", "000002", "SIP", "Nhân sự C"],
         [stamp, "000054", "000002", "SIP", "Nhân sự C"],
         ["Ngày sai", "000055", "000001", "SIP", "Bỏ qua"]],
    ])
    client.read_month_balance = AsyncMock(return_value=SimpleNamespace(ratios={}))
    assert asyncio.run(client.open()) is None
    assignments, _ = asyncio.run(client.assignment_source())
    client.api.batch_rows.assert_awaited_once_with(
        ["Tháng 11/2026", "Tháng 10/2026", "Tháng 12/2026"], "A:E",
    )
    assert assignments == {
        "000054|000001": ("Nhân sự A", "Nhân sự B"), "000054|000002": ("Nhân sự C",),
    }
    assert assignments.current_keys == {"000054|000001", "000054|000002"}
    assert assignments.service_assignments["SIP"] == {
        "000054|000001": "Người cũ", "000054|000002": "Nhân sự C",
    }
    session.page_for.assert_not_called()


def test_api_export_rows_uses_api_for_any_tab():
    client = make_client()
    client.api.rows = AsyncMock(return_value=[["000001"]])
    assert asyncio.run(client.export_rows("Lịch ATS")) == [["000001"]]
    assert asyncio.run(client.export_rows()) == [["000001"]]
    assert [call.args for call in client.api.rows.await_args_list] == [
        ("Lịch ATS", "A:L"), ("Tháng 12/2026", "A:L"),
    ]


@pytest.mark.parametrize(("command", "operation"), [
    ("command_sync", "sync_pending"),
    ("command_calendar_sync", "sync_attendance_calendar"),
])
def test_api_sheet_only_commands_do_not_enter_chromium(monkeypatch, command, operation):
    from ats_onebss import cli

    config = make_client().session.config
    config.database = Path("unused.db")
    browser = SimpleNamespace(config=config)
    monkeypatch.setattr(cli, "BrowserSession", lambda _: browser)
    monkeypatch.setattr(cli, "Ledger", lambda _: object())
    monkeypatch.setattr(cli, "DashboardClient", lambda _: SimpleNamespace(enabled=False))
    sync = AsyncMock()
    monkeypatch.setattr(cli, operation, sync)
    asyncio.run(getattr(cli, command)(config))
    sync.assert_awaited_once()


@pytest.mark.parametrize(("exception_type", "message"), [
    ("ConnectionError", "lỗi kết nối"),
    ("Timeout", "hết thời gian chờ"),
    ("RefreshError", "Không xác thực được Google Sheets API"),
])
def test_transport_failure_does_not_retry_or_open_browser(monkeypatch, exception_type, message):
    from google.auth import exceptions as auth_errors
    from requests import exceptions as request_errors
    from unittest.mock import MagicMock

    client = make_client()
    client.session.page_for = AsyncMock(side_effect=AssertionError("Unexpected Chromium access"))
    client.api.__dict__["credentials"] = object()
    error = getattr(request_errors, exception_type, None) or getattr(auth_errors, exception_type)
    session = MagicMock()
    request = session.__enter__.return_value.request
    request.side_effect = error("details omitted")
    monkeypatch.setattr("google.auth.transport.requests.AuthorizedSession", lambda *a, **k: session)
    with pytest.raises(SheetsApiError, match=message):
        asyncio.run(client.assignment_source())
    request.assert_called_once()
    client.session.page_for.assert_not_called()
