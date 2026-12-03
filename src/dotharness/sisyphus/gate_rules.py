"""Private to the sisyphus orchestrator: pure validation of the ``[[build.gate]]`` config.

No I/O, no clock. Turns the parsed TOML value into ``GateEntry`` objects, or raises ``GateConfigError`` with the message
the orchestrator reports. Nothing but ``orchestrator`` imports this module; it re-exports the public names.
"""

from dataclasses import dataclass
from pathlib import Path


class GateConfigError(ValueError):
    """A malformed ``[[build.gate]]`` table; ``orchestrator`` re-raises it as ``OrchestratorError``."""


@dataclass(frozen=True)
class GateEntry:
    """One ``[[build.gate]]`` table: a command and, optionally, the repo-relative package dirs it applies to."""

    run: str
    packages: tuple[str, ...] | None = None


GATE_KEYS = frozenset({"run", "packages"})


def gate_entry(path: Path, index: int, raw: object) -> GateEntry:
    """Validate one raw table; ``path`` and ``index`` only feed the error messages."""
    where = f"{path}: build.gate[{index}]"
    if not isinstance(raw, dict):
        raise GateConfigError(f"{where} must be a table")  # noqa: TRY003
    unknown = sorted(set(raw) - GATE_KEYS)
    if unknown:
        raise GateConfigError(f"{where} has unknown keys: {', '.join(map(str, unknown))}")  # noqa: TRY003
    run = raw.get("run")
    if not isinstance(run, str) or not run.strip():
        raise GateConfigError(f"{where}.run must be a non-empty string")  # noqa: TRY003
    packages = raw.get("packages")
    if packages is None:
        return GateEntry(run)
    if not isinstance(packages, list) or not packages or not all(isinstance(p, str) and p.strip() for p in packages):
        raise GateConfigError(f"{where}.packages must be a non-empty list of non-empty strings")  # noqa: TRY003
    for pkg in packages:
        pure = Path(pkg)
        if pure.is_absolute() or ".." in pure.parts:
            raise GateConfigError(f"{where}.packages: {pkg!r} must be repo-relative with no '..' segment")  # noqa: TRY003
    return GateEntry(run, tuple(packages))


def gate_entries(path: Path, raw: object) -> list[GateEntry] | None:
    """Validated entries of ``build.gate``; ``None`` when the key is absent or the array is empty."""
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(e, dict) for e in raw):
        raise GateConfigError(f"{path}: build.gate must be an array of tables")  # noqa: TRY003
    return [gate_entry(path, i, e) for i, e in enumerate(raw)] or None


@dataclass(frozen=True)
class GateFailure:
    """The first failing gate command: what ran, where, its exit code and the output tail."""

    command: str
    directory: Path
    returncode: int
    tail: str


def gate_evidence(failure: GateFailure | None, failed_earlier: object, gated: bool) -> str:
    """One evidence line for the digest: this run's failure, an earlier run's failure, or passed / not run."""
    if failure is not None:
        return f"gate failed: {failure.command} in {failure.directory} (exit {failure.returncode})"
    if failed_earlier:
        return "gate failed in an earlier run"
    return "gate passed" if gated else "gate not run"
