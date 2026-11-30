from pathlib import Path

from dotharness.pr_review import schedule_view as sv


def test_format_interval():
    assert sv.format_interval(7200) == "2h"
    assert sv.format_interval(900) == "15m"


def test_rows_and_table():
    cron = sv.cron_row({"command": "merge", "slug": "o-r", "interval_seconds": 3600, "config_path": "/c.toml"})
    assert cron == {"command": "merge", "slug": "o-r", "scheduler": "cron", "interval": "1h", "config": "/c.toml"}
    ld = sv.launchd_row(Path("/x/com.harness.foo.plist"))
    assert ld["command"] == "foo" and ld["interval"] == "?" and ld["slug"] == ""
    lines = sv.render_table([cron])
    assert lines[0].startswith("COMMAND") and lines[1].startswith("merge")
