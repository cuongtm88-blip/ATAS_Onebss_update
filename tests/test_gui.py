import os
import hashlib
from pathlib import Path

import ats_onebss.gui as gui


def test_remote_supervisor_detection_reports_version_pid_and_start(monkeypatch):
    calls = iter([
        type("Result", (), {
            "stdout": (
                "20956 /Applications/ATS-OneBSS-0.9.113.app/Contents/MacOS/"
                "ATS-OneBSS-0.9.113 --supervisor north\n"
                "30000 /Applications/ATS-OneBSS-0.9.119.app/Contents/MacOS/"
                "ATS-OneBSS-0.9.119 --supervisor south\n"
                "30001 /Applications/ATS-OneBSS-0.9.113.app/Contents/MacOS/"
                "ATS-OneBSS-0.9.113 --run north\n"
            )
        })(),
        type("Result", (), {"stdout": "Tue Dec  8 13:30:41 2026"})(),
    ])
    monkeypatch.setattr(gui.sys, "platform", "darwin")
    monkeypatch.setattr(gui.subprocess, "run", lambda *args, **kwargs: next(calls))

    assert gui.remote_supervisor_processes("north") == [{
        "pid": "20956",
        "version": "0.9.113",
        "started": "Tue Dec  8 13:30:41 2026",
    }]


def test_worker_command_uses_cli_and_exclusions(monkeypatch):
    monkeypatch.setattr(gui.sys, "frozen", False, raising=False)

    command = gui.worker_command(
        Path("/tmp/north/config.toml"),
        "run",
        ("Lê Đức Vinh", "Nguyễn Duy Thành"),
    )

    assert command[:4] == [
        gui.sys.executable, "-m", "ats_onebss.gui_main", "--worker",
    ]
    assert command[4:8] == [
        "--config", "/tmp/north/config.toml", "run", "--yes",
    ]
    assert command[-4:] == [
        "--exclude", "Lê Đức Vinh", "--exclude", "Nguyễn Duy Thành",
    ]


def test_worker_command_does_not_confirm_plan(monkeypatch):
    monkeypatch.setattr(gui.sys, "frozen", False, raising=False)

    command = gui.worker_command(Path("config.toml"), "plan", ())

    assert "--yes" not in command


def test_worker_command_passes_selected_poll_interval(monkeypatch):
    monkeypatch.setattr(gui.sys, "frozen", False, raising=False)

    command = gui.worker_command(Path("config.toml"), "run", (), 7)

    assert command[4:9] == [
        "--config", "config.toml", "--poll-interval-minutes", "7", "run",
    ]


def test_worker_command_passes_outside_working_hours_option(monkeypatch):
    monkeypatch.setattr(gui.sys, "frozen", False, raising=False)

    command = gui.worker_command(
        Path("config.toml"), "run", (), 15, allow_outside_working_hours=True
    )

    assert command[4:10] == [
        "--config", "config.toml", "--poll-interval-minutes", "15",
        "--allow-outside-working-hours", "run",
    ]


def test_queue_reassignment_does_not_read_table_item_after_modal_refresh(monkeypatch):
    class Item:
        deleted = False

        def data(self, _role):
            return ("ledger-key", "Người cũ")

        def text(self):
            if self.deleted:
                raise RuntimeError("QTableWidgetItem already deleted")
            return "GD-123"

    item = Item()
    calls = {}

    class Table:
        class Row:
            def row(self):
                return 0

        class Selection:
            def selectedRows(self):
                return [Table.Row()]

        def selectionModel(self):
            return Table.Selection()

        def isRowHidden(self, _row):
            return False

        def item(self, _row, _column):
            return item

    class Assignee:
        def currentText(self):
            return "Người mới"

    class FakeLedger:
        def __init__(self, *_args, **_kwargs):
            pass

        def queue_reassignments(self, *args):
            calls["queue"] = args
            return len(args[0])

    def confirm(*_args):
        # A table refresh during the modal invalidates the original C++ item.
        item.deleted = True
        return gui.QMessageBox.Yes

    class Window:
        assigned_table = Table()
        reassign_assignee_combo = Assignee()
        database_path = Path("/tmp/ledger.sqlite")

        def _append_log(self, message):
            calls["log"] = message

    monkeypatch.setattr(gui, "Ledger", FakeLedger)
    monkeypatch.setattr(gui.QMessageBox, "question", confirm)

    gui.ATSOneBSSWindow._queue_reassignment(Window())

    assert calls["queue"] == ([("ledger-key", "Người cũ")], "Người mới")
    assert "Đã đưa 1/1 yêu cầu giao lại" in calls["log"]


def test_reassignment_ignores_selected_rows_hidden_by_filters(monkeypatch):
    calls = {}
    visible_rows = {2, 8, 15}
    selected_range = range(2, 16)

    class Index:
        def __init__(self, row):
            self._row = row

        def row(self):
            return self._row

    class Item:
        def __init__(self, row):
            self.row = row

        def data(self, _role):
            return (f"key-{self.row}", "Người cũ")

        def text(self):
            return f"GD-{self.row}"

    class Selection:
        def selectedRows(self):
            return [Index(row) for row in selected_range]

        def select(self, _index, _flags):
            pass

    class Table:
        def selectionModel(self):
            return Selection()

        def isRowHidden(self, row):
            return row not in visible_rows

        def item(self, row, _column):
            return Item(row)

    class Assignee:
        def currentText(self):
            return "Đoàn Hải Hà"

    class FakeLedger:
        def __init__(self, *_args, **_kwargs):
            pass

        def queue_reassignments(self, changes, requested):
            calls["queue"] = (changes, requested)
            return len(changes)

    def confirm(_parent, _title, message, *_args):
        calls["confirmation"] = message
        return gui.QMessageBox.Yes

    class Window:
        assigned_table = Table()
        reassign_assignee_combo = Assignee()
        database_path = Path("/tmp/ledger.sqlite")

        def _append_log(self, _message):
            pass

    monkeypatch.setattr(gui, "Ledger", FakeLedger)
    monkeypatch.setattr(gui.QMessageBox, "question", confirm)

    gui.ATSOneBSSWindow._queue_reassignment(Window())

    assert calls["queue"] == (
        ([(f"key-{row}", "Người cũ") for row in sorted(visible_rows)], "Đoàn Hải Hà")
    )
    assert "Giao lại 3 phiếu" in calls["confirmation"]
    assert "Bỏ qua 11 dòng đang bị ẩn" in calls["confirmation"]


def test_login_does_not_receive_exclusions(monkeypatch):
    monkeypatch.setattr(gui.sys, "frozen", False, raising=False)

    command = gui.worker_command(
        Path("config.toml"), "login", ("Nguyễn Duy Thành",)
    )

    assert command[-3:] == ["--config", "config.toml", "login"]
    assert "--exclude" not in command


def test_vinaphone_logo_is_available():
    assert (gui.resource_root() / "assets" / "vinaphone-logo.png").is_file()


def test_region_catalog_fills_missing_update_repo_without_overwriting_user_value(tmp_path):
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    runtime_catalog = tmp_path / "runtime-regions.toml"
    runtime_catalog.write_text(
        '''default_region = "north"
[regions.north]
name = "Miền Bắc"
enabled = true
config = "config.toml"
[regions.central]
name = "Miền Trung"
enabled = false
config = "central.toml"
update_repository = "owner/custom-central"
''',
        encoding="utf-8",
    )
    packaged_catalog = tmp_path / "packaged-regions.toml"
    packaged_catalog.write_text(
        '''default_region = "north"
[regions.north]
name = "Miền Bắc"
enabled = true
config = "config.toml"
update_repository = "owner/north"
[regions.central]
name = "Miền Trung"
enabled = false
config = "central.toml"
update_repository = "owner/central"
''',
        encoding="utf-8",
    )

    catalog = gui.load_app_region_catalog(runtime_catalog, packaged_catalog)

    assert catalog.get("north").update_repository == "owner/north"
    assert catalog.get("central").update_repository == "owner/custom-central"


def test_north_only_package_ignores_stale_regions_and_default(tmp_path):
    (tmp_path / "north.toml").write_text("", encoding="utf-8")
    (tmp_path / "south.toml").write_text("", encoding="utf-8")
    runtime_catalog = tmp_path / "runtime-regions.toml"
    runtime_catalog.write_text(
        '''default_region = "south"
[regions.north]
name = "Miền Bắc"
enabled = true
config = "north.toml"
[regions.south]
name = "Miền Nam"
enabled = true
config = "south.toml"
''',
        encoding="utf-8",
    )
    packaged_catalog = tmp_path / "packaged-regions.toml"
    packaged_catalog.write_text(
        '''default_region = "north"
[regions.north]
name = "Miền Bắc"
enabled = true
config = "north.toml"
update_repository = "owner/north"
''',
        encoding="utf-8",
    )

    catalog = gui.load_app_region_catalog(runtime_catalog, packaged_catalog)

    assert [region.key for region in catalog.regions] == ["north"]
    assert catalog.default_region == "north"


def test_prepare_runtime_root_refreshes_newer_editable_rules(monkeypatch, tmp_path):
    project = tmp_path / "project"
    resources = tmp_path / "resources"
    runtime = tmp_path / "runtime"
    executable = project / "dist" / "ATS-OneBSS.app" / "Contents" / "MacOS" / "ATS-OneBSS"
    executable.parent.mkdir(parents=True)
    executable.touch()
    resources.mkdir()
    for relative in gui.RESOURCE_FILES:
        (resources / relative).write_text("bundled", encoding="utf-8")
    runtime.mkdir()
    runtime_rules = runtime / "Giao phiếu.xlsx"
    runtime_rules.write_text("old runtime", encoding="utf-8")
    editable_rules = project / "Giao phiếu.xlsx"
    editable_rules.parent.mkdir(parents=True, exist_ok=True)
    editable_rules.write_text("new editable", encoding="utf-8")
    os.utime(runtime_rules, (1, 1))
    os.utime(editable_rules, (2, 2))
    monkeypatch.setattr(gui.sys, "frozen", True, raising=False)
    monkeypatch.setattr(gui.sys, "executable", str(executable))
    monkeypatch.setattr(gui.sys, "_MEIPASS", str(resources), raising=False)
    monkeypatch.setattr(gui, "user_data_root", lambda: runtime)

    assert gui.prepare_runtime_root() == runtime
    assert runtime_rules.read_text(encoding="utf-8") == "new editable"


def test_prepare_runtime_root_copies_ascii_packaged_rules_to_canonical_name(
    monkeypatch, tmp_path
):
    project = tmp_path / "project"
    resources = tmp_path / "resources"
    runtime = tmp_path / "runtime"
    executable = project / "dist" / "ATS-OneBSS.app" / "Contents" / "MacOS" / "ATS-OneBSS"
    executable.parent.mkdir(parents=True)
    executable.touch()
    resources.mkdir()
    for relative in gui.RESOURCE_FILES:
        if relative != "Giao phiếu.xlsx":
            (resources / relative).write_text("bundled", encoding="utf-8")
    (resources / "assignment_rules.xlsx").write_text("ascii bundled", encoding="utf-8")
    monkeypatch.setattr(gui.sys, "frozen", True, raising=False)
    monkeypatch.setattr(gui.sys, "executable", str(executable))
    monkeypatch.setattr(gui.sys, "_MEIPASS", str(resources), raising=False)
    monkeypatch.setattr(gui, "user_data_root", lambda: runtime)

    assert gui.prepare_runtime_root() == runtime
    assert (runtime / "Giao phiếu.xlsx").read_text(encoding="utf-8") == "ascii bundled"
    assert (runtime / ".bundled_rules_sha256").read_text(encoding="ascii") == hashlib.sha256(
        b"ascii bundled"
    ).hexdigest()


def test_prepare_runtime_root_migrates_old_bundle_but_preserves_custom_rules(
    monkeypatch, tmp_path
):
    project = tmp_path / "project"
    resources = tmp_path / "resources"
    runtime = tmp_path / "runtime"
    executable = project / "dist" / "ATS-OneBSS.app" / "Contents" / "MacOS" / "ATS-OneBSS"
    executable.parent.mkdir(parents=True)
    executable.touch()
    resources.mkdir()
    for relative in gui.RESOURCE_FILES:
        if relative != "Giao phiếu.xlsx":
            (resources / relative).write_text("bundled", encoding="utf-8")
    new_rules = resources / "assignment_rules.xlsx"
    new_rules.write_bytes(b"new bundled rules")
    runtime.mkdir()
    runtime_rules = runtime / "Giao phiếu.xlsx"
    runtime_rules.write_bytes(b"old bundled rules")
    monkeypatch.setattr(gui, "PREVIOUS_BUNDLED_RULES_SHA256", {
        hashlib.sha256(b"old bundled rules").hexdigest()
    })
    monkeypatch.setattr(gui.sys, "frozen", True, raising=False)
    monkeypatch.setattr(gui.sys, "executable", str(executable))
    monkeypatch.setattr(gui.sys, "_MEIPASS", str(resources), raising=False)
    monkeypatch.setattr(gui, "user_data_root", lambda: runtime)

    gui.prepare_runtime_root()

    assert runtime_rules.read_bytes() == b"new bundled rules"
    assert (runtime / ".bundled_rules_sha256").read_text(encoding="ascii") == hashlib.sha256(
        b"new bundled rules"
    ).hexdigest()

    runtime_rules.write_bytes(b"custom uploaded rules")
    new_rules.write_bytes(b"next release defaults")
    gui.prepare_runtime_root()

    assert runtime_rules.read_bytes() == b"custom uploaded rules"


def test_project_rule_sync_adds_missing_bundled_rules_without_replacing_user_rules(tmp_path):
    runtime = tmp_path / "runtime-projects.toml"
    packaged = tmp_path / "bundled-projects.toml"
    original = '''[[projects]]
name = "Dự án BCA"
priority = 1
match_fields = ["customer_name"]
contains = "BCA tùy chỉnh"
fixed_assignee = "Người dùng"
'''
    runtime.write_text(original, encoding="utf-8")
    packaged.write_text('''[[projects]]
name = "Dự án BCA"
priority = 90
match_fields = ["customer_name"]
contains = "BCA mặc định"
fixed_assignee = "Người mặc định"

[[projects]]
name = "Quy tắc Chứng Khoán"
priority = 90
is_project = false
match_fields = ["customer_name"]
contains = "Chứng Khoán"
fixed_assignee = "Đào Anh Vũ"

[[projects]]
name = "Quy tắc Truyền Hình Cáp"
priority = 90
is_project = false
match_fields = ["customer_name"]
contains = "Truyền Hình Cáp Việt Nam"
fixed_assignee = "Đào Anh Vũ"
''', encoding="utf-8")

    backup = gui.sync_missing_project_rules(runtime, packaged)

    assert backup is not None
    assert backup.read_text(encoding="utf-8") == original
    merged = gui.load_project_rules(runtime)
    assert next(rule for rule in merged if rule.name == "Dự án BCA").contains == "BCA tùy chỉnh"
    assert {rule.name for rule in merged} == {
        "Dự án BCA", "Quy tắc Chứng Khoán", "Quy tắc Truyền Hình Cáp",
    }


def test_project_rule_sync_adds_new_groups_and_btc_alias_without_losing_routes(tmp_path):
    runtime = tmp_path / "project_rules.toml"
    runtime.write_text('''[[projects]]
name = "Dự án BTC"
priority = 90
match_fields = ["customer_name"]
contains = ["Kho Bạc Nhà Nước"]
route_field = "labor_address"
[[projects.routes]]
assignee = "Người phụ trách tùy chỉnh"
locations = ["Hà Nội"]
''', encoding="utf-8")
    packaged = tmp_path / "package.toml"
    packaged.write_text('''[[projects]]
name = "Dự án BTC"
priority = 90
required_service_groups = ["Fiber", "Mega NT"]
match_fields = ["customer_name"]
contains = ["Kho Bạc Nhà Nước", "Cục Tin Học Và Thống Kê Tài Chính"]
route_field = "labor_address"
[[projects.routes]]
assignee = "Người mặc định"
locations = ["Hà Nội"]
''', encoding="utf-8")

    backup = gui.sync_missing_project_rules(runtime, packaged)
    rules = gui.load_project_rules(runtime)

    assert backup is not None
    assert rules[0].required_service_groups == ("Fiber", "Mega NT")
    assert {rule.contains for rule in rules} == {
        "Kho Bạc Nhà Nước", "Cục Tin Học Và Thống Kê Tài Chính"
    }
    assert all(rule.routes[0].assignee == "Người phụ trách tùy chỉnh" for rule in rules)
    assert gui.sync_missing_project_rules(runtime, packaged) is None


def test_install_rules_file_validates_replaces_and_keeps_backup(tmp_path):
    source = gui.resource_root() / "Giao phiếu.xlsx"
    target = tmp_path / "Giao phiếu.xlsx"
    target.write_text("previous rules", encoding="utf-8")

    backup = gui.install_rules_file(source, target)

    assert backup is not None
    assert backup.read_text(encoding="utf-8") == "previous rules"
    assert gui.load_rules(target)


def test_install_rules_file_accepts_group_percentage_workbook(tmp_path):
    source = gui.resource_root() / "Giao phiếu.xlsx"
    target = tmp_path / "Giao phiếu.xlsx"

    backup = gui.install_rules_file(source, target)

    assert backup is None
    assert len(gui.load_rules(target)) == 73


def test_prepare_runtime_root_migrates_legacy_config_without_deleting_legacy_workbook(
    monkeypatch, tmp_path
):
    project = tmp_path / "project"
    resources = tmp_path / "resources"
    runtime = tmp_path / "runtime"
    executable = project / "dist" / "ATS-OneBSS.app" / "Contents" / "MacOS" / "ATS-OneBSS"
    executable.parent.mkdir(parents=True)
    executable.touch()
    resources.mkdir()
    for relative in gui.RESOURCE_FILES:
        (resources / relative).write_text("bundled", encoding="utf-8")
    runtime.mkdir()
    config = runtime / "config.toml"
    config.write_text('[rules]\nfile = "Giao phiếu_demo2.xlsx"\n', encoding="utf-8")
    legacy = runtime / "Giao phiếu_demo2.xlsx"
    legacy.write_bytes(b"user workbook")
    monkeypatch.setattr(gui.sys, "frozen", True, raising=False)
    monkeypatch.setattr(gui.sys, "executable", str(executable))
    monkeypatch.setattr(gui.sys, "_MEIPASS", str(resources), raising=False)
    monkeypatch.setattr(gui, "user_data_root", lambda: runtime)

    gui.prepare_runtime_root()

    assert 'file = "Giao phiếu.xlsx"' in config.read_text(encoding="utf-8")
    assert legacy.read_bytes() == b"user workbook"
    assert (runtime / "Giao phiếu.xlsx").read_text(encoding="utf-8") == "bundled"


def test_install_rules_file_rejects_non_excel_file(tmp_path):
    source = tmp_path / "Giao phiếu.csv"
    source.write_text("not an Excel workbook", encoding="utf-8")

    try:
        gui.install_rules_file(source, tmp_path / "Giao phiếu.xlsx")
    except ValueError as error:
        assert ".xlsx" in str(error)
    else:
        raise AssertionError("Expected a non-Excel file to be rejected")


def test_install_rules_file_rejects_selecting_the_active_file():
    active_rules = gui.resource_root() / "Giao phiếu.xlsx"

    try:
        gui.install_rules_file(active_rules, active_rules)
    except ValueError as error:
        assert "chính file quy tắc đang chạy" in str(error)
    else:
        raise AssertionError("Expected selecting the active file to be rejected")


def test_read_skipped_csv_preserves_text_ids_and_utf8(tmp_path):
    path = tmp_path / "preview_skipped.csv"
    path.write_text(
        "\ufeffMã giao dịch,Mã thuê bao,Lý do\n"
        "00005275,00123,Thiếu quy tắc Tên miền\n",
        encoding="utf-8",
    )

    headers, rows = gui.read_skipped_csv(path)

    assert headers == ["Mã giao dịch", "Mã thuê bao", "Lý do"]
    assert rows == [["00005275", "00123", "Thiếu quy tắc Tên miền"]]


def test_read_skipped_csv_returns_empty_when_file_missing(tmp_path):
    assert gui.read_skipped_csv(tmp_path / "missing.csv") == ([], [])


def test_unassigned_snapshot_does_not_rebuild_table_when_unchanged(tmp_path, monkeypatch):
    record = {
        "ticket_key": "GD-1|TB-1",
        "transaction_id": "GD-1",
        "subscriber_id": "TB-1",
        "service": "Fiber",
        "subscriber_name": "Thuê bao",
        "customer_name": "Khách hàng",
        "labor_province": "Hà Nội",
        "reason": "",
        "read_at": "2026-12-04T08:00:00+00:00",
    }
    row = (
        "GD-1", "TB-1", "Fiber", "Thuê bao", "Khách hàng", "Hà Nội", "",
        record["read_at"], "",
    )
    snapshot = ((record["ticket_key"], *row),)
    calls = {"clear": 0}
    database_path = tmp_path / "ledger.sqlite"
    database_path.touch()

    class FakeTable:
        def rowCount(self):
            return 1

        def clear(self):
            calls["clear"] += 1

    class FakeStatus:
        def setText(self, value):
            calls["status"] = value

    class FakeLedger:
        def __init__(self, *_args, **_kwargs):
            pass

        def unassigned_rows(self):
            return [record]

        def manual_overrides(self):
            return {}

    class Window:
        pass

    window = Window()
    window.database_path = database_path
    window._skipped_snapshot = snapshot
    window.skipped_table = FakeTable()
    window.skipped_status = FakeStatus()

    monkeypatch.setattr(gui, "Ledger", FakeLedger)

    gui.ATSOneBSSWindow._refresh_skipped_csv(window)

    assert calls["clear"] == 0
    assert "phiếu chưa giao" in calls["status"]


def test_tpb_fti_route_revision_migrates_existing_rules_once(tmp_path):
    runtime = tmp_path / "project_rules.toml"
    bundle = Path(__file__).parents[1] / "project_rules.toml"
    other = (
        '[[projects]]\nname = "Quy tắc riêng"\ncontains = "Khách riêng"\n'
        'match_fields = ["customer_name"]\nfixed_assignee = "An"\n'
    )
    legacy = (
        '[[projects]]\nname = "Dự án TPB_FTI"\n'
        'contains = ["Viễn Thông Quốc Tế Fpt (triển Khai Cho Tp Bank)"]\n'
        'match_fields = ["customer_name"]\nroute_field = "labor_address"\n'
        '[[projects.routes]]\nlocations = ["Hà Nội"]\nassignee = "Vũ Thế Ninh"\n'
    )
    runtime.write_text(other + "\n" + legacy, encoding="utf-8")

    backup = gui.sync_missing_project_rules(runtime, bundle)

    assert backup.read_text(encoding="utf-8") == other + "\n" + legacy
    assert other in runtime.read_text(encoding="utf-8")
    rules = gui.load_project_rules(runtime)
    hanoi = next(route for rule in rules if rule.name == "Dự án TPB_FTI"
                 for route in rule.routes if route.rotation_key)
    assert len(hanoi.assignees) == 10
    assert gui.sync_missing_project_rules(runtime, bundle) is None
