import asyncio

from ats_onebss.attendance import load_calendar, save_calendar
from ats_onebss.calendar_sync import HEADER, sync_calendar


def test_calendar_sync_keeps_leave_after_app_update_and_does_not_duplicate_events(tmp_path):
    local = tmp_path / "attendance_calendar.json"
    baseline = tmp_path / "attendance_calendar.synced.json"
    leave = {
        "member": "Ngô Thị Minh Phương",
        "start_date": "2026-10-29",
        "end_date": "2026-10-29",
        "session": "full",
    }
    save_calendar(local, {"overrides": [], "leave": [leave]})
    cloud_rows = []

    async def append(rows):
        cloud_rows.extend(rows)

    asyncio.run(sync_calendar(local, baseline, cloud_rows, append))
    assert load_calendar(local)["leave"] == [leave]
    assert load_calendar(baseline)["leave"] == [leave]
    assert len(cloud_rows) == 1

    asyncio.run(sync_calendar(local, baseline, cloud_rows, append))
    assert len(cloud_rows) == 1


def test_calendar_sync_reads_remote_leave_before_assignment(tmp_path):
    local = tmp_path / "attendance_calendar.json"
    baseline = tmp_path / "attendance_calendar.synced.json"
    row = dict.fromkeys(HEADER, "")
    row.update({
        "event_id": "remote-event",
        "operation": "put",
        "record_type": "leave",
        "record_key": "remote-key",
        "member": "Nguyễn Duy Thành",
        "start_date": "2026-10-29",
        "end_date": "2026-10-29",
        "session": "full",
    })

    async def append(_rows):
        raise AssertionError("Remote-only event must not be written again")

    asyncio.run(sync_calendar(local, baseline, [[row[key] for key in HEADER]], append))
    assert load_calendar(local)["leave"][0]["member"] == "Nguyễn Duy Thành"


def test_calendar_sync_preserves_daily_deduction_percent(tmp_path):
    local = tmp_path / "attendance_calendar.json"
    baseline = tmp_path / "attendance_calendar.synced.json"
    leave = {
        "member": "Ngô Thị Minh Phương",
        "start_date": "2026-10-29",
        "end_date": "2026-10-30",
        "session": "full",
        "deduction_percent": "3.75",
    }
    save_calendar(local, {"overrides": [], "leave": [leave]})
    cloud_rows = []

    async def append(rows):
        cloud_rows.extend(rows)

    asyncio.run(sync_calendar(local, baseline, cloud_rows, append))
    assert len(cloud_rows[0]) == len(HEADER) == 12
    assert cloud_rows[0][HEADER.index("deduction_percent")] == "3,75"
    assert load_calendar(local)["leave"] == [leave]

    asyncio.run(sync_calendar(local, baseline, cloud_rows, append))
    assert len(cloud_rows) == 1


def test_calendar_sync_recovers_sheet_value_with_grouped_decimal_dots(tmp_path):
    local = tmp_path / "attendance_calendar.json"
    baseline = tmp_path / "attendance_calendar.synced.json"
    row = dict.fromkeys(HEADER, "")
    row.update({
        "event_id": "remote-event",
        "operation": "put",
        "record_type": "leave",
        "record_key": "remote-key",
        "member": "Trần Thị Thu Hằng",
        "start_date": "2026-12-04",
        "end_date": "2026-12-04",
        "session": "full",
        "deduction_percent": "4.347.826",
    })

    async def append(_rows):
        raise AssertionError("Remote-only event must not be written again")

    asyncio.run(sync_calendar(local, baseline, [[row[key] for key in HEADER]], append))
    assert load_calendar(local)["leave"][0]["deduction_percent"] == "4.347826"


def test_calendar_sync_reads_legacy_eleven_column_leave_rows(tmp_path):
    local = tmp_path / "attendance_calendar.json"
    baseline = tmp_path / "attendance_calendar.synced.json"
    legacy_header = HEADER[:-1]
    row = dict.fromkeys(legacy_header, "")
    row.update({
        "event_id": "legacy-event",
        "operation": "put",
        "record_type": "leave",
        "record_key": "legacy-key",
        "member": "Nguyễn Duy Thành",
        "start_date": "2026-10-29",
        "end_date": "2026-10-29",
        "session": "full",
    })

    async def append(_rows):
        raise AssertionError("Existing legacy event must not be written again")

    asyncio.run(sync_calendar(
        local, baseline,
        [[row[column] for column in legacy_header]], append,
    ))
    assert load_calendar(local)["leave"] == [{
        "member": "Nguyễn Duy Thành",
        "start_date": "2026-10-29",
        "end_date": "2026-10-29",
        "session": "full",
    }]


def test_calendar_sync_delete_removes_leave_when_sheet_decimal_changes_record_key(tmp_path):
    local = tmp_path / "attendance_calendar.json"
    baseline = tmp_path / "attendance_calendar.synced.json"
    stale_leave = {
        "member": "Phạm Thị Duyên",
        "start_date": "2026-12-09",
        "end_date": "2026-12-09",
        "session": "full",
        "deduction_percent": "4.347826",
    }
    save_calendar(local, {"overrides": [], "leave": [stale_leave]})
    save_calendar(baseline, {"overrides": [], "leave": [stale_leave]})
    put = dict.fromkeys(HEADER, "")
    put.update({
        "event_id": "put-event", "operation": "put", "record_type": "leave",
        "record_key": "old-key", "member": "Phạm Thị Duyên",
        "start_date": "2026-12-09", "end_date": "2026-12-09",
        "session": "full", "deduction_percent": "4.347826087",
    })
    delete = dict.fromkeys(HEADER, "")
    delete.update({
        "event_id": "delete-event", "operation": "delete", "record_type": "leave",
        # The key differs because Sheets normalized the decimal representation.
        "record_key": "different-key", "member": "Phạm Thị Duyên",
        "start_date": "2026-12-09", "end_date": "2026-12-09",
        "session": "full", "deduction_percent": "4,347826087",
    })

    async def append(_rows):
        raise AssertionError("The already-synced deletion should not create a new event")

    merged = asyncio.run(sync_calendar(
        local, baseline,
        [[row[column] for column in HEADER] for row in (put, delete)],
        append,
    ))
    assert merged["leave"] == []
    assert load_calendar(local)["leave"] == []
    assert load_calendar(baseline)["leave"] == []
