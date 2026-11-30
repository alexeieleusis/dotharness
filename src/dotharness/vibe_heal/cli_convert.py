"""Pure helpers for the ``convert-report`` command (no I/O, no console output)."""

from pathlib import Path
from typing import Any


def validate_oxlint_report(data: Any, input_file: str) -> str | None:
    """Check the parsed oxlint report shape.

    Returns:
        The error message to display, or None when the report is valid.
    """
    if not isinstance(data, dict):
        return f"Error: Expected a JSON object, got {type(data).__name__}"

    if "diagnostics" not in data:
        return f"Error: Missing 'diagnostics' key in {input_file}"

    if not isinstance(data["diagnostics"], list):
        return f"Error: 'diagnostics' must be a list, got {type(data['diagnostics']).__name__}"

    return None


def default_output_path(input_path: Path, output_file: str | None) -> Path:
    """Return the explicit output path, or ``<stem>.eslint.json`` next to the input."""
    return Path(output_file) if output_file is not None else input_path.with_name(input_path.stem + ".eslint.json")
