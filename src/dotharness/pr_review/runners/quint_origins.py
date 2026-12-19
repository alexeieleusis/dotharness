"""Quint ``@source`` anchoring: read the annotation from a ``.qnt`` model, resolve its ``<ref>`` to a line of the file
at the PR head, and validate the resulting ``(path, line)``.

``<ref>`` is a symbol, a line number or ``start-end``; its grammar is defined once, in ``_REF_RE``. Symbol resolution
is ``ast`` for Python and one multilanguage regex (``_DEF_RE``) for everything else; support for another language
belongs there. ``resolve_ref_line`` and the range functions are pure functions over text. Nothing here depends on the
pass: ``resolve_origins`` reads four attributes of its argument (``OriginContext``).
"""

from __future__ import annotations

import ast
import logging
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from dotharness.pr_review.runners.common import run_cmd
from dotharness.pr_review.runners.common.git_diff import get_commentable_lines
from dotharness.pr_review.runners.quint_comments import _INVARIANT_RE, _OBSERVATION_RE
from dotharness.pr_review.runners.quint_triage import PathExists

logger = logging.getLogger(__name__)

_TIMEOUT_GIT = 60


class OriginContext(Protocol):
    """What ``resolve_origins`` needs from the pass arguments."""

    changed_files: Sequence[str]
    path_exists: PathExists
    clone_dir: str
    base_branch: str


_SOURCE_RE = re.compile(r"^\s*//\s*@source:\s*(?P<path>\S+):(?P<ref>[^\s:]+)\s*$")
_LINES_RE = re.compile(r"^(?P<start>\d+)(?:-\d+)?$", re.ASCII)
_REF_RE = re.compile(r"^(?:[A-Za-z_]\w*|\d+(?:-\d+)?)$", re.ASCII)  # symbol | line | start-end
_DEF_RE = re.compile(
    r"^\s*(?:(?:export|default|public|private|protected|static|async|abstract|final|pub)\s+)*"
    r"(?:function|def|class|fn|func|interface|struct|enum|trait|type)\s+(\w+)"
)


def read_source_map(model: Path, names: tuple[list[str], list[str]]) -> dict[str, str]:
    """Element name to ``path:<ref>`` for the ``val inv*`` and ``observation`` elements of ``model`` that carry a
    ``// @source: <path>:<ref>`` line in the contiguous comment block right above their definition. ``<ref>`` is a
    symbol, a line number or ``start-end``; any other form, and elements without a result, are left out."""
    wanted = set(names[0]) | set(names[1])
    try:
        lines = model.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for index, line in enumerate(lines):
        match = _INVARIANT_RE.match(line) or _OBSERVATION_RE.match(line)
        if not match or match.group(1) not in wanted or match.group(1) in out:
            continue
        source = _source_above(lines, index)
        if source:
            out[match.group(1)] = source
    return out


def _source_above(lines: list[str], index: int) -> str | None:
    """The ``path:<ref>`` of the nearest valid ``@source`` line in the comment block right above ``lines[index]``."""
    above = index - 1
    while above >= 0 and lines[above].strip().startswith("//"):
        found = _SOURCE_RE.match(lines[above])
        if found and _REF_RE.match(found.group("ref")):
            return f"{found.group('path')}:{found.group('ref')}"
        above -= 1
    return None


def _python_symbol_range(content: str, symbol: str) -> tuple[int, int] | None:
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return None
    found = [
        (n.lineno, n.end_lineno or n.lineno)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == symbol
    ]
    return found[0] if len(found) == 1 else None


def _regex_symbol_range(content: str, symbol: str) -> tuple[int, int] | None:
    # Split only on "\n" like git does; str.splitlines() also breaks on \x0c, \x85, \u2028, etc.
    lines = content.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    defs = [(i + 1, m.group(1)) for i, ln in enumerate(lines) if (m := _DEF_RE.match(ln))]
    starts = [n for n, name in defs if name == symbol]
    if len(starts) != 1:
        return None
    later = [n for n, _ in defs if n > starts[0]]
    return starts[0], (later[0] - 1 if later else len(lines))


def resolve_ref_line(path: str, ref: str, content: str, commentable: set[int]) -> int | None:
    """Candidate line for ``ref`` in ``content`` (the file at HEAD), or None to drop the annotation.

    A line number must itself be commentable; a range uses its start. A symbol anchors on the first commentable
    line inside its range (its definition line is often outside the hunks); an unknown or ambiguous symbol drops."""
    if not _REF_RE.match(ref):
        return None
    lines = _LINES_RE.match(ref)
    if lines:
        line = int(lines.group("start"))
        return line if line in commentable else None
    span = (_python_symbol_range if path.endswith(".py") else _regex_symbol_range)(content, ref)
    if span is None:
        return None
    return next((n for n in sorted(commentable) if span[0] <= n <= span[1]), None)


async def validate_origin(
    path: str,
    line: int,
    *,
    path_exists: PathExists,
    changed_files: Sequence[str],
    commentable: set[int],
) -> tuple[str, int] | None:
    """The validated ``(path, line)``, or None. The path must exist at HEAD and be in the PR, the line commentable.
    Never raises."""
    try:
        ok = path in changed_files and await path_exists(path) and line in commentable
    except Exception:
        logger.warning("quint origin validation failed for %s:%s", path, line, exc_info=True)
        return None
    return (path, line) if ok else None


async def _head_content(path: str, cwd: str, env: dict[str, str]) -> str | None:
    result = await run_cmd(["git", "show", f"HEAD:{path}"], cwd=cwd, env=env, timeout=_TIMEOUT_GIT, check=False)
    return result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else None


async def resolve_origins(
    source_map: Mapping[str, str], a: OriginContext, env: dict[str, str]
) -> dict[str, tuple[str, int]]:
    """Validated ``(path, line)`` per element of ``source_map``; elements that fail any step are omitted.
    Never raises, so a bad annotation never changes the pass result."""
    out: dict[str, tuple[str, int]] = {}
    cache: dict[str, tuple[str, set[int]] | None] = {}
    for name, source in source_map.items():
        try:
            path, _, ref = source.rpartition(":")
            if not path or path.startswith(("/", "-")) or ".." in path.split("/"):
                continue
            if path not in a.changed_files or not await a.path_exists(path):
                continue
            if path not in cache:
                content = await _head_content(path, a.clone_dir, env)
                lines = await get_commentable_lines(path, a.base_branch, a.clone_dir, env)
                cache[path] = None if content is None else (content, lines)
            entry = cache[path]
            if entry is None:
                continue
            line = resolve_ref_line(path, ref, *entry)
            if line is None:
                continue
            origin = await validate_origin(
                path, line, path_exists=a.path_exists, changed_files=a.changed_files, commentable=entry[1]
            )
            if origin is not None:
                out[name] = origin
        except Exception:
            logger.warning("quint origin for %s could not be resolved", name, exc_info=True)
    return out
