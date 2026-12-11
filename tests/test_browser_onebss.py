import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ats_onebss.browser import (
    BrowserProfileInUseError,
    BrowserSession,
    OneBSSClient,
    ReassignmentVerificationError,
    _contract_type_from_api,
    _click_dialog_action,
    _set_grid_row_selection,
    _visible_grid_row_index,
    _installation_type_from_api,
    _is_employee_assignment_grid,
    _province_from_address,
    _project_details_from_api,
    _row_matches_ticket,
    _ticket_metadata_from_api,
)
from ats_onebss.models import ProjectRoute, ProjectRule, ServiceRule, Ticket


@pytest.mark.parametrize("headers", [
    "Đơn vị Tên nhân viên Mã nhân viên Số ĐT Nhiệm vụ Ghi chú Mã ND",
    "TEN NHAN VIEN | NHIEM VU",
])
def test_employee_grid_is_identified_by_stable_headers_not_task_widget(headers):
    assert _is_employee_assignment_grid(headers)


@pytest.mark.parametrize("headers", [
    "Số TT Mã nhân viên Ngày giao Số ĐT Nhiệm vụ Trạng thái",
    "Đơn vị Tên nhân viên Mã nhân viên Ghi chú",
    "",
])
def test_non_employee_assignment_grid_is_not_mistaken_for_employee_grid(headers):
    assert not _is_employee_assignment_grid(headers)


def test_dialog_action_click_does_not_depend_on_viewport_coordinates(monkeypatch):
    class Action:
        def __init__(self):
            self.script = None

        async def evaluate(self, script):
            self.script = script

    class Dialog:
        def __init__(self):
            self.selector = None

        def locator(self, selector, *, has_text):
            self.selector = (selector, has_text)
            return object()

    action = Action()
    dialog = Dialog()
    wait = AsyncMock(return_value=action)
    monkeypatch.setattr("ats_onebss.browser._visible", wait)

    asyncio.run(_click_dialog_action(dialog, "Ghi lại"))

    assert dialog.selector == ("a", "Ghi lại")
    wait.assert_awaited_once()
    assert "element.click()" in action.script
    assert "getClientRects()" in action.script


def test_grid_row_selection_uses_syncfusion_api_and_confirms_dom_state():
    class Grid:
        def __init__(self):
            self.commands = []
            self.state = {"selected": [], "checked": []}

        async def evaluate(self, script, indexes=None):
            if indexes is not None:
                self.commands.append((script, indexes))
                self.state = {"selected": indexes, "checked": indexes}
                return None
            return self.state

    grid = Grid()

    asyncio.run(_set_grid_row_selection(grid, [1, 4]))

    assert grid.commands[0][1] == [1, 4]
    assert "clearRowSelection" in grid.commands[0][0]
    assert "selectRows(indexes)" in grid.commands[0][0]


def test_visible_grid_row_index_uses_current_page_row_order():
    class Row:
        async def evaluate(self, script):
            assert "querySelectorAll('tr.e-row')" in script
            return 2

    assert asyncio.run(_visible_grid_row_index(Row())) == 2


def test_reassignment_filter_changes_chua_giao_to_tat_ca(monkeypatch):
    class Checkbox:
        async def count(self):
            return 1

        async def is_checked(self):
            return False

    class Option:
        async def count(self):
            return 1

        async def inner_text(self):
            return select.selected

    class Select:
        selected = "Chưa giao"

        def locator(self, selector):
            if selector.startswith("xpath="):
                return widget
            return Option()

        def nth(self, _index):
            return self

    select = Select()

    class Clickable:
        def __init__(self, callback=None):
            self.callback = callback
            self.clicked = False

        async def click(self):
            self.clicked = True
            if self.callback:
                self.callback()

    option = Clickable(lambda: setattr(select, "selected", "Tất cả"))
    widget = Clickable()

    class Panel:
        visible = False

        def locator(self, selector):
            if selector == "#chkLoc":
                return Checkbox()
            if selector == "select":
                return select
            raise AssertionError(selector)

        async def evaluate(self, _script):
            self.visible = False

        async def is_visible(self):
            return self.visible

    panel = Panel()

    class Summary:
        async def click(self):
            panel.visible = True

    class Backdrop:
        async def count(self):
            return 0

        async def is_visible(self):
            return False

        async def evaluate_all(self, _script):
            pass

    class Page:
        def locator(self, selector, **kwargs):
            if selector == "#frmGiaoViecVIP .form-control.bold":
                return SimpleNamespace(filter=lambda **_kw: SimpleNamespace(first=Summary()))
            if selector == "#frmGiaoViecVIP .popupContainerControl1":
                return SimpleNamespace(first=panel)
            if selector == "#frmGiaoViecVIP .popupContainerControl1Drop":
                return Backdrop()
            if selector == ".select2-container--open .select2-results__option":
                assert kwargs["has_text"] == "Tất cả"
                return option
            raise AssertionError(selector)

        async def wait_for_timeout(self, _ms):
            pass

    async def visible(locator):
        return locator

    monkeypatch.setattr("ats_onebss.browser._visible", visible)
    client = OneBSSClient(SimpleNamespace())
    client.page = Page()

    asyncio.run(client.ensure_assignment_filters("Tất cả"))
    assert widget.clicked
    assert option.clicked
    assert select.selected == "Tất cả"


def test_reassignment_verification_reopens_onebss_and_rejects_stale_owner(monkeypatch):
    events = []

    class Locator:
        def __init__(self, *, rows=()):
            self.rows = rows

        def locator(self, _selector):
            return self

        @property
        def first(self):
            return self

        async def all_inner_texts(self):
            return list(self.rows)

        async def click(self):
            events.append("open-assignment-dialog")

    class Page:
        def locator(self, _selector, **_kwargs):
            return Locator()

        async def wait_for_timeout(self, _ms):
            pass

        async def wait_for_function(self, _script):
            pass

    class Grid:
        pass

    class Row:
        def locator(self, _selector):
            return Cell()

    class Cell:
        @property
        def first(self):
            return self

        async def count(self):
            return 1

        async def click(self):
            events.append("activate-ticket-row")

    class Dialog:
        def locator(self, _selector):
            return Locator(rows=["NDH-LD/00485965 dvk000bk3"])

    class AssignedGrid:
        def locator(self, _selector):
            return Locator()

    client = OneBSSClient(
        SimpleNamespace(config=SimpleNamespace(timeout_ms=1000))
    )
    client.page = Page()

    async def close_dialogs(_page):
        events.append("close-dialog")

    async def set_selection(_grid, _indexes):
        events.append("select-ticket")

    async def visible_employee_grid(_page, _timeout):
        return Dialog(), Grid()

    async def assigned_grid(_dialog, _timeout):
        return AssignedGrid()

    async def visible(locator):
        return locator

    async def name_count(_rows, name):
        return 1 if name == "Lê Đức Tuấn" else 0

    monkeypatch.setattr("ats_onebss.browser._close_assignment_dialogs", close_dialogs)
    monkeypatch.setattr("ats_onebss.browser._set_grid_row_selection", set_selection)
    monkeypatch.setattr("ats_onebss.browser._visible_employee_grid", visible_employee_grid)
    monkeypatch.setattr("ats_onebss.browser._visible_assigned_grid", assigned_grid)
    monkeypatch.setattr("ats_onebss.browser._visible", visible)
    monkeypatch.setattr("ats_onebss.browser._assigned_name_count", name_count)
    monkeypatch.setattr("ats_onebss.browser._visible_grid_row_index", AsyncMock(return_value=0))
    monkeypatch.setattr(client, "ensure_assignment_filters", AsyncMock())
    monkeypatch.setattr(client, "refresh_tickets", AsyncMock())
    monkeypatch.setattr(client, "_main_grid", AsyncMock(return_value=Grid()))
    monkeypatch.setattr(client, "_filter_main_grid_ticket", AsyncMock(return_value=Row()))
    monkeypatch.setattr(client, "_ticket_row", AsyncMock(return_value=Row()))
    monkeypatch.setattr(client, "_wait_for_ticket_detail", AsyncMock(return_value=True))

    ticket = Ticket("NDH-LD/00485965", "dvk000bk3", "Dịch vụ CNTT")
    with pytest.raises(ReassignmentVerificationError, match="đọc lại OneBSS"):
        asyncio.run(
            client._verify_reassignment_after_reload(
                ticket, "Lê Đức Tuấn", "Trần Thị Thu Hằng"
            )
        )

    assert "open-assignment-dialog" in events
    assert "activate-ticket-row" in events
    assert events.count("close-dialog") >= 2
    client.ensure_assignment_filters.assert_awaited_once_with("Tất cả")
    client.refresh_tickets.assert_awaited_once()


def test_detail_row_identity_requires_exact_transaction_and_subscriber_ids():
    class Cells:
        async def evaluate_all(self, _script):
            # The subscriber matches, but this is a different sale transaction.
            return [{
                "text": "OTHER-TX/1",
                "label": "OTHER-TX/1 column header Mã giao dịch bán",
            }, {
                "text": "inf0007d1",
                "label": "inf0007d1 column header Mã thuê bao bán",
            }]

    class Row:
        def locator(self, selector):
            assert selector == "td"
            return Cells()

    ticket = Ticket("LCI-LD/00301693", "inf0007d1", "Tên Miền Việt Nam")

    assert not asyncio.run(_row_matches_ticket(Row(), ticket))


def test_detail_row_identity_rejects_subscriber_mismatch_even_if_transaction_matches():
    class Cells:
        async def evaluate_all(self, _script):
            return [{
                "text": "LCI-LD/00301693",
                "label": "LCI-LD/00301693 column header Mã giao dịch bán",
            }, {
                "text": "wrong-subscriber",
                "label": "wrong-subscriber column header Mã thuê bao bán",
            }]

    class Row:
        def locator(self, selector):
            assert selector == "td"
            return Cells()

    ticket = Ticket("LCI-LD/00301693", "inf0007d1", "Tên Miền Việt Nam")

    assert not asyncio.run(_row_matches_ticket(Row(), ticket))


def test_ticket_metadata_reads_channel_type_from_matching_api_record():
    ticket = Ticket("GD-1", "TB-1", "MegaWan")
    payload = {"data": [
        {"maGiaoDichBan": "GD-1", "maThueBaoBan": "TB-1", "tenLoaiKenh": "Nội Tỉnh"},
        {"maGiaoDichBan": "GD-2", "maThueBaoBan": "TB-2", "tenLoaiKenh": "Liên Tỉnh"},
    ]}

    assert _ticket_metadata_from_api(payload, ticket)["channel_type"] == "Nội Tỉnh"


def test_technical_value_accepts_channel_label_with_colon():
    class Label:
        async def is_visible(self):
            return True

        async def inner_text(self):
            return "Loại kênh :"

        async def evaluate(self, _script):
            return "Liên Tỉnh Nội Vùng"

    class Labels:
        def filter(self, *, has_text):
            assert has_text == "Loại kênh"
            return self

        async def count(self):
            return 1

        def nth(self, _index):
            return Label()

    async def run():
        client = OneBSSClient(SimpleNamespace())
        client.page = SimpleNamespace(locator=lambda selector: Labels())
        return await client._technical_value("Loại kênh")

    assert asyncio.run(run()) == "Liên Tỉnh Nội Vùng"


def test_channel_type_is_read_from_verified_ticket_technical_panel():
    class Cells:
        async def evaluate_all(self, _script):
            return [{"text": "GD-1", "label": "GD-1 column header Mã giao dịch bán"},
                    {"text": "TB-1", "label": "TB-1 column header Mã thuê bao bán"}]

    class Row:
        click = AsyncMock()

        def locator(self, selector):
            assert selector == "td"
            return Cells()

    async def run():
        client = OneBSSClient(SimpleNamespace())
        client.page = SimpleNamespace(wait_for_timeout=AsyncMock())
        client._ticket_row = AsyncMock(return_value=Row())
        client._wait_for_ticket_detail = AsyncMock(return_value=True)
        client._detail_value = AsyncMock(return_value="Customer")
        client._technical_value = AsyncMock(return_value="Nội Tỉnh")
        ticket = Ticket("GD-1", "TB-1", "MegaWan", subscriber_name="Customer")
        service_rule = SimpleNamespace(service="MegaWan", condition="Loại kênh: Nội tỉnh")
        result = await client.enrich_ticket_details([ticket], [], [service_rule])
        return result[0], client

    enriched, client = asyncio.run(run())
    assert enriched.channel_type == "Nội Tỉnh"
    client._technical_value.assert_awaited_once_with("Loại kênh")


def test_mega_connection_reference_is_read_from_verified_technical_panel():
    class Cells:
        async def evaluate_all(self, _script):
            return [
                {"text": "GD-1", "label": "GD-1 column header Mã giao dịch bán"},
                {"text": "TB-1", "label": "TB-1 column header Mã thuê bao bán"},
            ]

    class Row:
        click = AsyncMock()

        def locator(self, selector):
            assert selector == "td"
            return Cells()

    async def run():
        client = OneBSSClient(SimpleNamespace())
        client.page = SimpleNamespace(wait_for_timeout=AsyncMock())
        client._ticket_row = AsyncMock(return_value=Row())
        client._wait_for_ticket_detail = AsyncMock(return_value=True)
        client._detail_value = AsyncMock(return_value="Customer")
        client._technical_value = AsyncMock(return_value="mwk0012tz")
        ticket = Ticket("GD-1", "TB-1", "MegaWan LT", customer_name="Customer")
        rule = ServiceRule(3, "MegaWan LT", 2, "", (), service_group="Mega LT")
        result = await client.enrich_ticket_details([ticket], [], [rule])
        return result[0], client

    enriched, client = asyncio.run(run())
    assert enriched.connection_reference == "mwk0012tz"
    client._technical_value.assert_awaited_once_with("Hướng kết nối")


def test_activate_ticket_detail_retries_once_and_reports_loaded_values():
    class Cell:
        count = AsyncMock(return_value=1)
        click = AsyncMock()

    class Row:
        def locator(self, selector):
            assert selector == "td.e-rowcell:not(.e-gridchkbox)"
            return SimpleNamespace(first=Cell())

    async def run():
        client = OneBSSClient(SimpleNamespace())
        client.page = SimpleNamespace(
            wait_for_function=AsyncMock(),
            wait_for_timeout=AsyncMock(),
        )
        client._ticket_row = AsyncMock(return_value=Row())
        client._wait_for_ticket_detail = AsyncMock(
            side_effect=[False, True]
        )
        client._detail_value = AsyncMock(side_effect=["OLD-GD", "OLD-TB"])
        ticket = Ticket("GD-1", "TB-1", "Fiber", subscriber_name="Khách A")
        result = await client._activate_ticket_detail(ticket)
        return client, result

    client, result = asyncio.run(run())
    assert result is None
    assert client._ticket_row.await_count == 2
    assert client._wait_for_ticket_detail.await_count == 2


def test_project_details_wait_for_form_to_refresh_instead_of_using_previous_ticket():
    class Cells:
        async def evaluate_all(self, _script):
            return [{
                "text": "LCI-LD/00301693",
                "label": "LCI-LD/00301693 column header Mã giao dịch bán",
            }, {
                "text": "inf0007d1",
                "label": "inf0007d1 column header Mã thuê bao bán",
            }]

    class Row:
        click = AsyncMock()

        def locator(self, selector):
            assert selector == "td"
            return Cells()

    async def run():
        client = OneBSSClient(SimpleNamespace())
        form_ready = False

        async def wait_for_timeout(milliseconds):
            nonlocal form_ready
            if milliseconds == 250:
                form_ready = True

        client.page = SimpleNamespace(
            wait_for_timeout=AsyncMock(side_effect=wait_for_timeout),
            wait_for_function=AsyncMock(),
        )
        client._ticket_row = AsyncMock(return_value=Row())

        async def detail_value(label):
            if not form_ready:
                return {
                    "Mã GD bán": "OLD-TICKET",
                    "Tên TB": "Khách hàng trước đó",
                    "Tên KH": "Ban Quản Lý Đầu Tư Và Xây Dựng Ngành Bảo Hiểm Xã Hội",
                }.get(label, "")
            return {
                "Mã GD bán": "LCI-LD/00301693",
                "Tên TB": "Trường THCS và THPT Khánh Yên",
                "Tên KH": "Trường THCS và THPT Khánh Yên",
                "Địa chỉ LĐ": "Thôn Độc Lập, Xã Khánh Yên, Tỉnh Lào Cai",
            }.get(label, "")

        client._detail_value = AsyncMock(side_effect=detail_value)
        ticket = Ticket(
            "LCI-LD/00301693",
            "inf0007d1",
            "Tên Miền Việt Nam (Thẩm định)",
            subscriber_name="Trường THCS và THPT Khánh Yên",
            customer_name="Ban Quản Lý Đầu Tư Và Xây Dựng Ngành Bảo Hiểm Xã Hội",
        )
        project = ProjectRule(
            name="Dự án BHXH",
            contains="Ban Quản Lý Đầu Tư Và Xây Dựng Ngành Bảo Hiểm Xã Hội",
            match_fields=("customer_name",),
            priority=90,
            route_field="labor_address",
            routes=(ProjectRoute("Đoàn Hải Hà", ("Lào Cai",)),),
        )

        enriched = await client.enrich_ticket_details([ticket], [project])
        return enriched[0]

    enriched_ticket = asyncio.run(run())

    assert enriched_ticket.customer_name == "Trường THCS và THPT Khánh Yên"


def test_detail_value_accepts_renamed_customer_label():
    class Field:
        @property
        def first(self):
            return self

        async def count(self):
            return 1

        async def input_value(self):
            return "Ngân Hàng Tmcp Lộc Phát Việt Nam"

    class Keys:
        @property
        def first(self):
            return self

        async def count(self):
            return 1

        async def inner_text(self):
            return "Tên khách hàng"

    class Row:
        def locator(self, selector):
            return Keys() if selector == ".key" else Field()

        async def is_visible(self):
            return True

    class Rows:
        async def count(self):
            return 1

        def nth(self, index):
            assert index == 0
            return Row()

    client = OneBSSClient(SimpleNamespace())
    client.page = SimpleNamespace(
        locator=lambda selector: Rows() if selector == "#frmGiaoViecVIP .info-row" else None
    )

    assert asyncio.run(client._detail_value("Tên KH")) == "Ngân Hàng Tmcp Lộc Phát Việt Nam"


def test_detail_value_falls_back_when_onebss_detail_markup_changes():
    class Rows:
        async def count(self):
            return 0

    class Root:
        async def evaluate(self, script, expected_labels):
            assert "querySelectorAll('*')" in script
            assert "textarea" in script
            assert "caption.htmlFor" in script
            assert expected_labels == ["tên kh", "tên khách hàng"]
            return "Cục Tin Học Và Thống Kê Tài Chính"

    class Page:
        def locator(self, selector):
            if selector == "#frmGiaoViecVIP .info-row":
                return Rows()
            assert selector == "#frmGiaoViecVIP"
            return Root()

    client = OneBSSClient(SimpleNamespace())
    client.page = Page()

    assert asyncio.run(client._detail_value("Tên KH")) == "Cục Tin Học Và Thống Kê Tài Chính"


def test_detail_value_reads_customer_from_real_split_column_dom():
    """Exercise the fallback against Chromium DOM, not a mocked evaluate result."""
    from playwright.async_api import async_playwright

    async def run():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1200, "height": 700})
            await page.set_content("""
                <style>
                  #frmGiaoViecVIP { width: 1000px; font: 16px Arial; }
                  .row { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 12px; }
                  .cell { display: flex; flex-direction: column; min-height: 58px; }
                  .caption { height: 24px; }
                  input { height: 28px; }
                </style>
                <div id="frmGiaoViecVIP">
                  <div class="row">
                    <div class="cell"><span class="caption">Mã GD bán</span><input value="00054331"></div>
                    <div class="cell"><span class="caption">Tên khách hàng</span><input value="Ngân Hàng Tmcp Lộc Phát Việt Nam"></div>
                    <div class="cell"><span class="caption">Tên thuê bao</span><input value="Ngân Hàng Tmcp Lộc Phát Việt Nam"></div>
                  </div>
                  <div class="row">
                    <div class="cell"><span class="caption">Địa chỉ KH</span><input value="Địa chỉ khách hàng"></div>
                    <div class="cell"><span class="caption">Mã khách hàng</span><input value="KDN00000478"></div>
                    <div class="cell"><span class="caption">Loại hình</span><input value="BCĐ0A1VNTVNT002"></div>
                  </div>
                </div>
            """)
            client = OneBSSClient(SimpleNamespace())
            client.page = page
            try:
                customer = await client._detail_value("Tên KH")
                subscriber = await client._detail_value("Tên TB")
                transaction = await client._detail_value("Mã GD bán")
                return customer, subscriber, transaction
            finally:
                await browser.close()

    assert asyncio.run(run()) == (
        "Ngân Hàng Tmcp Lộc Phát Việt Nam",
        "Ngân Hàng Tmcp Lộc Phát Việt Nam",
        "00054331",
    )


def test_verified_subscriber_name_fills_blank_customer_name_for_project_check():
    class Cells:
        async def evaluate_all(self, _script):
            return [{
                "text": "VNP-LD/00080001",
                "label": "VNP-LD/00080001 column header Mã giao dịch bán",
            }, {
                "text": "fbr000001",
                "label": "fbr000001 column header Mã thuê bao bán",
            }]

    class Row:
        async def click(self):
            pass

        def locator(self, selector):
            assert selector == "td"
            return Cells()

    client = OneBSSClient(SimpleNamespace())
    client.page = SimpleNamespace(
        wait_for_timeout=AsyncMock(), wait_for_function=AsyncMock()
    )
    client._ticket_row = AsyncMock(return_value=Row())
    customer = "Cục Tin Học Và Thống Kê Tài Chính"
    client._detail_value = AsyncMock(side_effect=lambda label: {
        "Mã GD bán": "VNP-LD/00080001",
        "Tên TB": customer,
        "Tên KH": "",
        "Ghi chú": "",
        "Địa chỉ LĐ": "Số 1, Hà Nội",
    }.get(label, ""))
    ticket = Ticket(
        "VNP-LD/00080001", "fbr000001", "Fiber", subscriber_name=customer
    )
    project = ProjectRule(
        name="Dự án BTC",
        contains=customer,
        match_fields=("customer_name",),
        priority=90,
        route_field="labor_address",
        routes=(ProjectRoute("Đoàn Hải Hà", ("Hà Nội",)),),
    )

    result = asyncio.run(client.enrich_ticket_details([ticket], [project]))

    assert result[0].customer_name == customer


def test_profile_lock_prevents_two_sessions(tmp_path: Path):
    first = BrowserSession(SimpleNamespace(browser_profile=tmp_path / "profile"))
    second = BrowserSession(SimpleNamespace(browser_profile=tmp_path / "profile"))
    first.config.browser_profile.mkdir(parents=True)
    first._acquire_profile_lock()
    try:
        try:
            second._acquire_profile_lock()
        except BrowserProfileInUseError:
            pass
        else:
            raise AssertionError("expected profile ownership error")
    finally:
        first._release_profile_lock()


def test_browser_session_can_restart_context_without_releasing_profile_lock():
    class FakeContext:
        def __init__(self):
            self.close = AsyncMock()
            self.set_default_timeout = lambda _timeout: None
            self.grant_permissions = AsyncMock()

    class FakeChromium:
        async def launch_persistent_context(self, **_kwargs):
            return replacement

    replacement = FakeContext()
    previous = FakeContext()
    session = BrowserSession(SimpleNamespace(
        browser_profile=Path("/tmp/profile"),
        browser_channel="chrome",
        headless=False,
        timeout_ms=30000,
    ))
    session.context = previous
    session.playwright = SimpleNamespace(chromium=FakeChromium())
    session._profile_lock = object()

    asyncio.run(session.restart_context())

    previous.close.assert_awaited_once()
    replacement.grant_permissions.assert_awaited_once()
    assert session.context is replacement
    assert session._profile_lock is not None


def test_onebss_reload_for_recovery_rebuilds_unassigned_queue():
    page = SimpleNamespace(
        is_closed=lambda: False,
        reload=AsyncMock(),
        wait_for_selector=AsyncMock(),
        wait_for_timeout=AsyncMock(),
    )
    config = SimpleNamespace(timeout_ms=30000)
    client = OneBSSClient(SimpleNamespace(config=config))
    client.page = page
    client.ensure_unassigned_filters = AsyncMock()
    client.refresh_tickets = AsyncMock()

    asyncio.run(client.reload_for_recovery())

    page.reload.assert_awaited_once_with(
        wait_until="domcontentloaded", timeout=30000
    )
    page.wait_for_selector.assert_awaited_once_with(
        "#frmGiaoViecVIP", timeout=30000
    )
    client.ensure_unassigned_filters.assert_awaited_once()
    client.refresh_tickets.assert_awaited_once()


def test_reads_contract_type_from_raw_onebss_response():
    payload = {
        "data": [
            {
                "maGdBan": "GD-KHAC",
                "maTbBan": "TB-KHAC",
                "tenLoaiHD": "Lắp đặt mới",
            },
            {
                "maGdBan": "CBG-GH/00013381",
                "maTbBan": "domain.vn",
                "maLoaiHD": "123",
                "tenLoaiHD": "Thay đổi thông tin - Gia hạn dịch vụ CNTT",
                "kieuLapDat": "Gia hạn và thay đổi gói cước CNTT/GTGT",
            },
        ]
    }
    ticket = Ticket("CBG-GH/00013381", "domain.vn", "Tên miền Việt Nam")
    assert _contract_type_from_api(payload, ticket) == (
        "Thay đổi thông tin - Gia hạn dịch vụ CNTT"
    )


def test_never_uses_installation_type_as_contract_type():
    payload = {
        "data": [{
            "maGdBan": "GD1",
            "maTbBan": "TB1",
            "kieuLapDat": "Gia hạn và thay đổi gói cước CNTT/GTGT",
        }]
    }
    assert _contract_type_from_api(payload, Ticket("GD1", "TB1", "Fiber")) == ""


def test_reads_installation_type_separately_from_raw_onebss_response():
    payload = {
        "data": [{
            "maGdBan": "CBG-GH/00013381",
            "maTbBan": "domain.vn",
            "tenLoaiHD": "Thay đổi thông tin - Gia hạn dịch vụ CNTT",
            "kieuLapDat": "Gia hạn và thay đổi gói cước CNTT/GTGT",
        }]
    }
    ticket = Ticket("CBG-GH/00013381", "domain.vn", "Tên miền Việt Nam")

    assert _installation_type_from_api(payload, ticket) == (
        "Gia hạn và thay đổi gói cước CNTT/GTGT"
    )


def test_reads_project_customer_and_labor_address_from_raw_response():
    payload = {"data": [{
        "maGdBan": "VNP-LD/00077698",
        "maTbBan": "llk0009b6",
        "tenKH": "Trung Tâm Quản Lý, Điều Hành Mạng (noc) - Chi Nhánh Tổng Công Ty Viễn Thông Mobifone",
        "diaChiLD": "Tòa nhà Mobifone Số 1, Phạm Văn Bạch, Thành phố Hà Nội",
    }]}
    ticket = Ticket("VNP-LD/00077698", "llk0009b6", "Kênh thuê riêng")
    assert _project_details_from_api(payload, ticket) == (
        "Trung Tâm Quản Lý, Điều Hành Mạng (noc) - Chi Nhánh Tổng Công Ty Viễn Thông Mobifone",
        "Tòa nhà Mobifone Số 1, Phạm Văn Bạch, Thành phố Hà Nội",
        "",
    )


def test_reads_connection_address_from_raw_onebss_response():
    payload = {"data": [{
        "maGdBan": "VNP-TD/00097957",
        "maTbBan": "MW000020934",
        "tenKH": "Tổng Cục Thuế",
        "diaChiLD": "Chi cục Thuế Cát Hải",
        "diaChiKN": "Cục Thuế TP. Hải Phòng, Tỉnh Hải Phòng",
    }]}
    ticket = Ticket("VNP-TD/00097957", "MW000020934", "Megawan")
    assert _project_details_from_api(payload, ticket) == (
        "Tổng Cục Thuế",
        "Chi cục Thuế Cát Hải",
        "Cục Thuế TP. Hải Phòng, Tỉnh Hải Phòng",
    )


def test_reads_sheet_metadata_from_raw_onebss_response():
    payload = {"data": [{
        "maGdBan": "00052711",
        "maTbBan": "",
        "tenTB": "CÔNG TY CỔ PHẦN THƯƠNG MẠI DỊCH VỤ VIỄN THÔNG RVC",
        "tenKH": "Khách hàng RVC",
        "ghiChu": "Kênh phục vụ HNTH",
        "diaChiLD": "BigC - 255-257 Hùng Vương, Tp Đà Nẵng",
        "tinhLD": "ĐNG",
    }]}

    values = _ticket_metadata_from_api(
        payload, Ticket("00052711", "", "Fiber")
    )

    assert values["subscriber_name"].startswith("CÔNG TY CỔ PHẦN")
    assert values["customer_name"] == "Khách hàng RVC"
    assert values["notes"] == "Kênh phục vụ HNTH"
    assert values["labor_address"].endswith("Tp Đà Nẵng")
    assert values["labor_province"] == "ĐNG"


def test_prefers_complete_api_metadata_for_project_predicates():
    """A short grid record must not hide the fuller matching detail record."""
    payload = {"data": [
        {
            "maGdBan": "VNP-LD/00078722",
            "maTbBan": "mwk00108j",
            "tenKH": "Ngân hàng Nhà nước khu vực 3",
        },
        {
            "maGdBan": "VNP-LD/00078722",
            "maTbBan": "mwk00108j",
            "tenKH": "Cục Quản Trị Ngân Hàng Nhà Nước Việt Nam",
            "ghiChu": "Kênh phục vụ HNTH kết nối đến MCU",
            "diaChiLD": "Tỉnh Điện Biên",
        },
    ]}

    values = _ticket_metadata_from_api(
        payload, Ticket("VNP-LD/00078722", "mwk00108j", "Megawan LT")
    )

    assert values["customer_name"] == "Cục Quản Trị Ngân Hàng Nhà Nước Việt Nam"
    assert values["notes"].startswith("Kênh phục vụ HNTH")


def test_infers_missing_labor_province_from_explicit_address():
    assert _province_from_address(
        "Toà nhà Elcom, Phường Cầu Giấy, Thành phố Hà Nội"
    ) == "Thành phố Hà Nội"
    assert _province_from_address("Điểm lắp đặt tại Tỉnh Khánh Hòa") == (
        "Tỉnh Khánh Hòa"
    )


def test_detail_enrichment_reads_subscriber_for_ticket_without_subscriber_id():
    class Cells:
        async def evaluate_all(self, _script):
            return [{
                "text": "00052711",
                "label": "00052711 column header Mã giao dịch bán",
            }]

    class Row:
        click = AsyncMock()

        def locator(self, selector):
            assert selector == "td"
            return Cells()

    client = OneBSSClient(SimpleNamespace())
    client.page = SimpleNamespace(
        wait_for_timeout=AsyncMock(), wait_for_function=AsyncMock()
    )
    client._ticket_row = AsyncMock(return_value=Row())
    client._detail_value = AsyncMock(side_effect=lambda label: {
        "Mã GD bán": "00052711",
        "Tên KH": "Khách hàng RVC",
        "Tên TB": "Thuê bao RVC",
        "Địa chỉ LĐ": "BigC, Tp Đà Nẵng",
    }.get(label, ""))
    ticket = Ticket(
        "00052711", "", "Fiber",
        labor_address="BigC, Tp Đà Nẵng",
    )

    enriched = asyncio.run(client.enrich_ticket_details([ticket], []))

    assert enriched[0].subscriber_name == "Thuê bao RVC"
    assert enriched[0].labor_province == "Tp Đà Nẵng"
    Row.click.assert_awaited_once()


def test_detail_enrichment_validates_sale_subscriber_not_construction_code():
    class Cells:
        async def evaluate_all(self, _script):
            return [{
                "text": "VNP-KP/00001068",
                "label": "VNP-KP/00001068 column header Mã giao dịch bán",
            }, {
                "text": "MN001008776",
                "label": "MN001008776 column header Mã thuê bao bán",
            }]

    class Row:
        click = AsyncMock()

        def locator(self, selector):
            assert selector == "td"
            return Cells()

    client = OneBSSClient(SimpleNamespace())
    client.page = SimpleNamespace(
        wait_for_timeout=AsyncMock(), wait_for_function=AsyncMock()
    )
    client._ticket_row = AsyncMock(return_value=Row())

    async def detail_value(label):
        assert label != "Mã TB thi công"
        return {
            "Mã GD bán": "VNP-KP/00001068",
            "Tên TB": "Cục Viễn Thông Và Cơ Yếu-bộ Công An",
            "Tên KH": "Cục Viễn Thông & Cơ Yếu Bca",
            "Địa chỉ LĐ": "Thị xã Sơn Tây, Hà Nội, Việt Nam",
        }.get(label, "")

    client._detail_value = AsyncMock(side_effect=detail_value)
    client._technical_value = AsyncMock(side_effect=lambda label: {
        "Mã VNPT": "MN001008776",
        "Địa chỉ KN": "Điểm kết nối tại Hà Nội",
    }.get(label, ""))
    ticket = Ticket(
        "VNP-KP/00001068",
        "MN001008776",
        "Metronet",
        subscriber_name="Cục Viễn Thông Và Cơ Yếu-bộ Công An",
    )
    project = ProjectRule(
        name="Dự án BCA",
        contains="Cục Viễn Thông & Cơ Yếu Bca",
        match_fields=("customer_name", "subscriber_name"),
        priority=90,
        route_field="labor_address",
        routes=(ProjectRoute("Đào Anh Vũ", ("Hà Nội",)),),
    )

    enriched = asyncio.run(client.enrich_ticket_details([ticket], [project]))

    assert enriched[0].customer_name == "Cục Viễn Thông & Cơ Yếu Bca"
    assert enriched[0].labor_address == "Thị xã Sơn Tây, Hà Nội, Việt Nam"
    assert enriched[0].connection_address == ""
    client._technical_value.assert_not_awaited()


def test_auth_route_is_not_mistaken_for_logged_in_spa_with_stale_work_dom():
    class WorkForm:
        async def count(self):
            return 1

        async def is_visible(self):
            return True

    class Page:
        url = "https://onebss.vnpt.vn/#/auth/login"

        def locator(self, _selector):
            return WorkForm()

    client = OneBSSClient(SimpleNamespace())
    client.page = Page()

    assert asyncio.run(client.session_is_logged_in()) is False


def test_otp_transition_waits_for_login_even_while_otp_inputs_remain_visible():
    class Page:
        wait_for_timeout = AsyncMock()

        def locator(self, _selector):
            return SimpleNamespace(count=AsyncMock(return_value=0))

    client = OneBSSClient(SimpleNamespace())
    client.page = Page()
    login_checks = 0

    async def logged_in_after_processing():
        nonlocal login_checks
        login_checks += 1
        return login_checks >= 3

    async def otp_fields_still_visible():
        return [object()]

    client.session_is_logged_in = logged_in_after_processing
    client._visible_otp_fields = otp_fields_still_visible

    asyncio.run(client._wait_for_auth_transition(2, allow_otp=False))

    assert login_checks == 3
    client.page.wait_for_timeout.assert_awaited()


def test_detail_enrichment_verifies_note_qualified_project_from_form():
    """A non-empty grid customer must not bypass an HNTH form check."""
    class Cells:
        async def evaluate_all(self, _script):
            return [{
                "text": "VNP-LD/00078730",
                "label": "VNP-LD/00078730 column header Mã giao dịch bán",
            }, {
                "text": "mwk00109h",
                "label": "mwk00109h column header Mã thuê bao bán",
            }]

    class Row:
        click = AsyncMock()

        def locator(self, selector):
            assert selector == "td"
            return Cells()

    client = OneBSSClient(SimpleNamespace())
    client.page = SimpleNamespace(
        wait_for_timeout=AsyncMock(), wait_for_function=AsyncMock()
    )
    client._ticket_row = AsyncMock(return_value=Row())
    client._detail_value = AsyncMock(side_effect=lambda label: {
        "Mã GD bán": "VNP-LD/00078730",
        "Tên KH": "Cục Quản Trị Ngân Hàng Nhà Nước Việt Nam",
        "Tên TB": "Ngân hàng nhà nước khu vực 7",
        "Ghi chú": "Kênh phục vụ HNTH kết nối đến MCU",
        "Địa chỉ LĐ": "Tỉnh Thanh Hóa",
    }.get(label, ""))
    ticket = Ticket(
        "VNP-LD/00078730", "mwk00109h", "Megawan LT",
        customer_name="Ngân hàng nhà nước khu vực 7",
        subscriber_name="Ngân hàng nhà nước khu vực 7",
    )
    project = ProjectRule(
        name="Cục Quản Trị NHNN - Kênh phục vụ HNTH",
        contains="Cục Quản Trị Ngân Hàng Nhà Nước Việt Nam",
        match_fields=("customer_name",),
        priority=95,
        fixed_assignee="Nguyễn Hoàng Dương",
        required_contains=(("notes", "Kênh phục vụ HNTH"),),
    )

    enriched = asyncio.run(client.enrich_ticket_details([ticket], [project]))

    assert enriched[0].customer_name == "Cục Quản Trị Ngân Hàng Nhà Nước Việt Nam"
    assert enriched[0].notes.startswith("Kênh phục vụ HNTH")
    Row.click.assert_awaited_once()


def test_detail_enrichment_keeps_labor_province_as_project_fallback():
    class Cells:
        async def evaluate_all(self, _script):
            return [{
                "text": "VNP-TD/00097957",
                "label": "VNP-TD/00097957 column header Mã giao dịch bán",
            }, {
                "text": "MW000020934",
                "label": "MW000020934 column header Mã thuê bao bán",
            }]

    class Row:
        click = AsyncMock()

        def locator(self, selector):
            assert selector == "td"
            return Cells()

    client = OneBSSClient(SimpleNamespace())
    client.page = SimpleNamespace(
        wait_for_timeout=AsyncMock(), wait_for_function=AsyncMock()
    )
    client._ticket_row = AsyncMock(return_value=Row())
    client._detail_value = AsyncMock(side_effect=lambda label: {
        "Mã GD bán": "VNP-TD/00097957",
        "Tên TB": "Cục Viễn Thông & Cơ Yếu Bca",
        "Tên KH": "Cục Viễn Thông & Cơ Yếu Bca",
        "Địa chỉ LĐ": "Điểm lắp đặt Cát Hải",
    }.get(label, ""))
    client._technical_value = AsyncMock(side_effect=lambda label: {
        "Mã VNPT": "MW000020934",
        "Địa chỉ KN": "Cục Thuế TP. Hải Phòng, Tỉnh Hải Phòng",
    }.get(label, ""))
    ticket = Ticket(
        "VNP-TD/00097957", "MW000020934", "Megawan",
        subscriber_name="Cục Viễn Thông & Cơ Yếu Bca",
        labor_province="Tp Hải Phòng",
    )
    project = ProjectRule(
        name="Dự án BCA",
        contains="Cục Viễn Thông & Cơ Yếu Bca",
        match_fields=("customer_name",),
        priority=90,
        route_field="labor_address",
        routes=(ProjectRoute("Vũ Thế Ninh", ("Hải Phòng",)),),
    )

    enriched = asyncio.run(client.enrich_ticket_details([ticket], [project]))

    assert enriched[0].labor_address == "Điểm lắp đặt Cát Hải"
    assert enriched[0].labor_province == "Tp Hải Phòng"
    assert enriched[0].connection_address == ""
    client._technical_value.assert_not_awaited()
