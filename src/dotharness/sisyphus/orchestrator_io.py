"""Private to the sisyphus orchestrator: file readers and writers for the plan config and the refactor input.

The spec-prism-flow config readers (``read_spf_config``, ``read_build_commands``, ``read_gate_entries``,
``dump_spf_config``) and the refactor input loader. Failures surface as ``OrchestratorError``.
"""

# ruff: noqa: TRY003
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from dotharness.fileio import TOMLDecodeError
from dotharness.sisyphus.gate_rules import GateConfigError, GateEntry, gate_entries
from dotharness.sisyphus.orchestrator_contracts import OrchestratorError
from dotharness.sisyphus.plan import read_spf_config as _read_spf_config
from dotharness.sisyphus.refactor_input_rules import refactor_input_problem
from dotharness.sisyphus.spf_toml import UnsupportedTomlValueError, dump_toml


def load_refactor_input(path: Path, *, strict: bool) -> list[Any]:
    """The single reader of the refactor input file; ``strict`` picks the failure policy.

    Strict: ``[]`` if the file is absent; a malformed top level, entry or missing ``REFACTOR_INPUT_KEYS`` key raises
    ``OrchestratorError``. Lenient (PR body): the parsed top-level list unchanged, entries unvalidated, and ``[]`` for
    any unusable file (``OSError``, ``ValueError`` incl. ``UnicodeDecodeError``/``JSONDecodeError``, ``RecursionError``
    from deeply nested JSON, or a non-list top level); never raises.
    """
    if not strict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return []
        return data if isinstance(data, list) else []
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise OrchestratorError(f"unreadable refactor input {path}: {exc}") from exc
    problem = refactor_input_problem(data)
    if problem is not None:
        raise OrchestratorError(f"unreadable refactor input {path}: {problem}")
    return data


def read_refactor_records(path: Path) -> list[Any]:
    """Lenient view of the refactor input file for the PR body; see ``load_refactor_input``."""
    return load_refactor_input(path, strict=False)


def dump_spf_config(data: dict[str, Any]) -> str:
    """Serialise a parsed config back to TOML: nested tables, arrays of tables, quoted keys and datetimes."""
    try:
        return dump_toml(data)
    except UnsupportedTomlValueError as exc:
        raise OrchestratorError(str(exc)) from exc


def read_spf_config(path: Path) -> dict[str, Any] | None:
    """Read ``.spec-prism-flow.toml`` via the shared loader; ``None`` when the file is absent."""
    try:
        return _read_spf_config(path)
    except (OSError, TOMLDecodeError) as exc:
        raise OrchestratorError(f"cannot read {path}: {exc}") from exc


def read_build_commands(path: Path) -> list[str] | None:
    """``build.commands`` from the file, or ``None`` when the file, the key or any command is absent."""
    data = read_spf_config(path)
    build = data.get("build") if data else None
    if build is not None and not isinstance(build, dict):
        raise OrchestratorError(f"{path}: build must be a table")
    cmds = build.get("commands") if build else None
    if cmds is None:
        return None
    if not isinstance(cmds, list) or not all(isinstance(c, str) and c.strip() for c in cmds):
        raise OrchestratorError(f"{path}: build.commands must be a list of non-empty strings")
    return list(cmds) or None


def read_gate_entries(path: Path) -> list[GateEntry] | None:
    """``[[build.gate]]`` entries, validated; ``None`` when the file, the table or the key is absent or empty."""
    data = read_spf_config(path)
    build = data.get("build") if data else None
    raw = build.get("gate") if isinstance(build, dict) else None
    try:
        return gate_entries(path, raw)
    except GateConfigError as exc:
        raise OrchestratorError(str(exc)) from exc
