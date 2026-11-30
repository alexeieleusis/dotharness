"""Pure presentation helpers for ``pr_review schedule list``."""

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

HEADER = f"{'COMMAND':<22} {'SLUG':<22} {'SCHEDULER':<10} {'EVERY':<8} CONFIG"


def format_interval(interval_seconds: int) -> str:
    return f"{interval_seconds // 3600}h" if interval_seconds % 3600 == 0 else f"{interval_seconds // 60}m"


def cron_row(entry: Mapping[str, Any]) -> dict[str, str]:
    return {
        "command": entry["command"],
        "slug": entry["slug"],
        "scheduler": "cron",
        "interval": format_interval(entry["interval_seconds"]),
        "config": entry["config_path"],
    }


def launchd_row(plist: Path) -> dict[str, str]:
    label = plist.stem.replace("com.harness.", "")
    return {"command": label, "slug": "", "scheduler": "launchd", "interval": "?", "config": str(plist)}


def format_row(r: Mapping[str, str]) -> str:
    return f"{r['command']:<22} {r['slug']:<22} {r['scheduler']:<10} {r['interval']:<8} {r['config']}"


def render_table(rows: Iterable[Mapping[str, str]]) -> list[str]:
    return [HEADER, *(format_row(r) for r in rows)]
