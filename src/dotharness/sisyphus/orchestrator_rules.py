"""Private to the sisyphus orchestrator: pure naming rules and text builders that ``orchestrator`` composes.

No I/O, no clock. Each function turns plain values into a value or a line of text. Nothing but ``orchestrator``
imports this module; it re-exports the public names so they stay importable from there.
"""

import hashlib
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from dotharness.sisyphus.modified import format_percent
from dotharness.sisyphus.runrecord import fold_item

BRANCH_PREFIX = "sisyphus/"
PACKAGE_MARKERS = ("Makefile", "pyproject.toml", "package.json", "Cargo.toml", "go.mod")


def branch_name(item: str) -> str:
    """Deterministic Sisyphus branch for ``item``: ``sisyphus/<slug>-<8 hex of sha256>``.

    The hash is taken over the ASCII-folded item, so case variants share one branch. Branches of existing mixed-case
    items change hash (accepted; no migration).
    """
    slug = re.sub(r"[^a-z0-9]+", "-", item.lower()).strip("-")[:40].strip("-") or "item"
    return f"{BRANCH_PREFIX}{slug}-{hashlib.sha256(fold_item(item).encode()).hexdigest()[:8]}"


def plan_dir_name(item: str) -> str:
    """Per-item plan directory name: ``plan-<n>`` for ``#<n>``, else ``plan-<slug>-<8 hex of sha256>``.

    The slug is truncated, so non-numeric references carry a hash of the full reference to keep distinct items apart.
    The hash is taken over the ASCII-folded item, so case variants share one plan dir. Plan dirs of existing mixed-case
    items change hash (accepted; no migration).
    """
    match = re.fullmatch(r"#?(\d+)", item.strip())
    if match:
        return f"plan-{match.group(1)}"
    slug = re.sub(r"[^a-z0-9]+", "-", item.lower()).strip("-")[:40].strip("-") or "item"
    return f"plan-{slug}-{hashlib.sha256(fold_item(item).encode()).hexdigest()[:8]}"


def package_dirs(repo_dir: Path, changed_files: Sequence[str]) -> list[Path]:
    """Nearest ancestor directory (below or at ``repo_dir``) of each changed file holding a package marker.

    Files with no such ancestor map to ``repo_dir``. Sorted and de-duplicated.
    """
    found: set[Path] = set()
    for name in changed_files:
        d = (repo_dir / name).parent
        while True:
            if any((d / m).exists() for m in PACKAGE_MARKERS):
                break
            if d == repo_dir or repo_dir not in d.parents:
                d = repo_dir
                break
            d = d.parent
        found.add(d)
    return sorted(found)


def build_orchestration_prompt(template: str, values: dict[str, str]) -> str:
    """Substitute ``<key>`` for each entry of ``values``; unknown angle-bracket text is left alone."""
    for key, value in values.items():
        template = template.replace(f"<{key}>", value)
    return template


def _tail(text: str, n: int = 400) -> str:
    text = text.strip()
    return text[-n:]


def modified_files_text(modified: Sequence[tuple[str, float]]) -> str:
    """``path (NN%)`` per line for the group's modified entries, or ``none``."""
    return "\n".join(f"{path} ({format_percent(ratio)})" for path, ratio in modified) or "none"


def measured_modified(files: Sequence[str], ratios: Mapping[str, float] | None) -> list[tuple[str, float]]:
    """``(path, ratio)`` for the files found in ``ratios``, sorted by path, ratio rounded to two places."""
    measured = ratios or {}
    return [(p, round(measured[p], 2)) for p in sorted(files) if p in measured]


def vibe_heal_args(command: Sequence[str], env_file: Path | None, ai_tool: str | None = None) -> list[str]:
    """``vibe_heal <command...>`` plus ``--env-file`` when the detection found one.

    ``ai_tool`` appends ``--ai-tool <ai_tool>`` last, exactly when it is not None; it overrides ``AI_TOOL`` in the env file.

    Without ``--env-file`` the subprocess only sees ``.env.vibeheal`` or ``.env`` in the repository root and
    misses a variant such as ``.env.vibeheal.self``. Every vibe_heal call site builds its argv here.
    """
    args = ["vibe_heal", *command]
    if env_file is not None:
        args += ["--env-file", str(env_file)]
    if ai_tool is not None:
        args += ["--ai-tool", ai_tool]
    return args


def vibe_heal_failure_text(command: str, returncode: int, output: str, target: str | None = None) -> str:
    """``vibe_heal <command> [failed for <target>] (exit N): <tail>``; the one wording for a non-zero exit."""
    where = f" for {target}" if target else ""
    return f"vibe_heal {command} failed{where} (exit {returncode}): {_tail(output)}"


def health_marker_text(start_head: str, end_head: str) -> str:
    """Marker body for a completed ``cleanup-pr``: the HEAD it started from and the HEAD it left."""
    return f"{start_head}\n{end_head}\n"


def health_marker_resume_base(marker_text: str, head: str) -> str | None:
    """The gate base recorded in the marker when it is still current (its end HEAD is ``head``), else None.

    A marker whose end HEAD differs from the current HEAD is stale: commits landed after ``cleanup-pr`` finished,
    so it must run again.
    """
    lines = marker_text.splitlines()
    if len(lines) >= 2 and lines[1].strip() == head:
        return lines[0].strip()
    return None
