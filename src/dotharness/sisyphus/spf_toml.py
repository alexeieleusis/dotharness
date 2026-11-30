"""Private to the sisyphus orchestrator: a pure serialiser of a parsed spec-prism-flow config back to TOML.

No I/O, no clock. Nothing but ``orchestrator`` imports this module.
"""

import json
import math
import re
from datetime import date, datetime
from datetime import time as dtime
from typing import Any


class UnsupportedTomlValueError(TypeError):
    """A value the writer cannot render as TOML; ``orchestrator`` re-raises it as its own error."""


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def _toml_key(key: str) -> str:
    return key if _BARE_KEY.fullmatch(key) else _toml_string(key)


def _toml_string(value: str) -> str:
    # ensure_ascii=False keeps non-BMP characters raw: JSON would emit UTF-16 surrogate pairs, which TOML rejects
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return repr(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        return {float("inf"): "inf", float("-inf"): "-inf"}.get(value, repr(value))
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (datetime, date, dtime)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items()) + "}"
    raise UnsupportedTomlValueError(  # noqa: TRY003
        f"cannot write a {type(value).__name__} value to the spec-prism-flow config"
    )


def _dump_table(data: dict[str, Any], path: tuple[str, ...], lines: list[str]) -> None:
    """Append ``data``'s scalars as ``key = value`` lines, then recurse into sub-tables and arrays of tables."""
    for key, value in data.items():
        if not _is_table(value) and not _is_table_array(value):
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    for key, value in data.items():
        sub = (*path, key)
        header = ".".join(_toml_key(k) for k in sub)
        if _is_table(value):
            lines += ["", f"[{header}]"]
            _dump_table(value, sub, lines)
        elif _is_table_array(value):
            for item in value:
                lines += ["", f"[[{header}]]"]
                _dump_table(item, sub, lines)


def _is_table(value: object) -> bool:
    return isinstance(value, dict)


def _is_table_array(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)


def dump_toml(data: dict[str, Any]) -> str:
    """Serialise a parsed config back to TOML: nested tables, arrays of tables, quoted keys and datetimes."""
    lines: list[str] = []
    _dump_table(data, (), lines)
    return "\n".join(lines).strip() + "\n"
