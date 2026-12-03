from pathlib import Path

from ats_onebss.config import load_config


def test_legacy_runtime_config_adds_reassignment_column_without_replacing_settings(
    tmp_path,
):
    source = Path(__file__).parents[1] / "config.toml"
    content = source.read_text(encoding="utf-8")
    content = content.replace(
        '"project_name", "reassignment",',
        '"project_name",',
    )
    runtime_config = tmp_path / "config.toml"
    runtime_config.write_text(content, encoding="utf-8")

    config = load_config(runtime_config)

    assert config.sheet_columns[-3:] == (
        "project_name", "reassignment", "count_status",
    )
    assert config.sheet_name == "Tháng 8/2026"
    assert config.attendance_calendar_file == tmp_path / "attendance_calendar.json"
    assert config.read_batch_size == 5
    assert config.read_batch_threshold == 19
    assert config.allow_outside_working_hours is False


def test_legacy_north_config_uses_five_ticket_read_windows(tmp_path):
    source = Path(__file__).parents[1] / "config.toml"
    content = source.read_text(encoding="utf-8")
    content = content.replace("read_batch_size = 5\n", "")
    content = content.replace("read_batch_threshold = 19\n", "")
    runtime_config = tmp_path / "config.toml"
    runtime_config.write_text(content, encoding="utf-8")

    config = load_config(runtime_config)

    assert config.batch_size == 20
    assert config.read_batch_size == 5
    assert config.read_batch_threshold == 19
