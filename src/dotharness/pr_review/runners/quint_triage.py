"""Quint triage contracts and pure rules: the selection types, the path-glob gate, and the reply parser and validator.

The triage reply is untrusted; it is validated here before any later step uses it. Nothing in this module calls a
backend. ``quint_review`` runs the triage call and re-exports these names.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from dotharness.pr_review.runners.common import QUINT_REVIEW_MARKER
from dotharness.sisyphus.prework_inputs import glob_to_regex

VERDICT_MODEL = "model"
VERDICT_SKIP = "skip"
SKIP_PREFIX = "not modelled: "
PathExists = Callable[[str], Awaitable[bool]]

_ERR_TRIAGE_REPLY_IS_NOT_A_JSON_OBJ = "triage reply is not a JSON object"
_ERR_TRIAGE_VERDICT_IS_NOT_MODEL_OR = "triage verdict is not 'model' or 'skip'"
_ERR_TRIAGE_REPLY_HAS_NO_REASON = "triage reply has no reason"
_ERR_TRIAGE_MODEL_REPLY_SELECTS_NO_ = "triage 'model' reply selects no files"
_ERR_TRIAGE_FILE_ENTRY_IS_NOT_AN_OB = "triage file entry is not an object"
_ERR_TRIAGE_FILE_ENTRY_HAS_NO_PATH = "triage file entry has no path"
_ERR_TRIAGE_FILE_ENTRY_LACKS_CHANGE = "triage file entry lacks changed, why or behaviour"
_ERR_TRIAGE_SELECTED_A_PATH_THAT_DO = "triage selected a path that does not exist at the PR head"
_ERR_TRIAGE_CHANGED_DISAGREES_WITH_ = "triage 'changed' disagrees with the PR diff"
_ERR_TRIAGE_DEPENDS_ON_NOT_PATHS = "triage depends_on is not a list of paths"


class TriageError(Exception):
    """The triage run failed or its reply failed validation. Carries a short reason, never backend output."""


@dataclass(frozen=True)
class SelectedFile:
    path: str
    changed: bool
    why: str
    behaviour: str
    depends_on: tuple[str, ...] = ()  # paths of other selected files this file builds on (R-3.1)


@dataclass(frozen=True)
class TriageSkip:
    """The PR is not modelled. ``eligible`` is False when no call was made (glob gate), True for an agent skip."""

    reason: str
    eligible: bool = True


@dataclass(frozen=True)
class TriageModel:
    reason: str
    files: tuple[SelectedFile, ...]


TriageResult = TriageSkip | TriageModel


def skip_comment_body(reason: str) -> str:
    """The single comment a ``skip`` posts (FR-3.6), carrying the shared marker."""
    return f"{SKIP_PREFIX}{reason}\n\n{QUINT_REVIEW_MARKER}"


def is_eligible(changed_files: Sequence[str], paths: Sequence[str]) -> bool:
    """FR-3.1: empty ``paths`` makes every PR eligible, otherwise a changed file must match a glob."""
    if not paths:
        return True
    patterns = [glob_to_regex(p) for p in paths]
    return any(pat.fullmatch(f) for f in changed_files for pat in patterns)


def parse_reply(text: str) -> Mapping[str, Any]:
    """The first JSON object in ``text`` (a fenced block is tolerated). Raises TriageError when there is none."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise TriageError(_ERR_TRIAGE_REPLY_IS_NOT_A_JSON_OBJ)


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


_MAX_REASON_CHARS = 200
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_MARKDOWN_CHARS_RE = re.compile(r"[`*_~<>\[\]()#|!@\\]")


def sanitize_reason(reason: str) -> str:
    """Make a triage reason safe to post: one line, no links, mentions or markdown, length-capped.

    The reason is derived from untrusted PR content and is published verbatim, so it is reduced to plain text.
    """
    text = _URL_RE.sub("", reason)
    text = _MARKDOWN_CHARS_RE.sub("", text)
    text = " ".join(text.split())
    return text[:_MAX_REASON_CHARS].rstrip()


async def validate_reply(
    reply: Mapping[str, Any], changed_files: Sequence[str], path_exists: PathExists, *, max_files: int
) -> TriageResult:
    """FR-3.5 over the parsed reply. Raises TriageError on the first failed rule.

    Q-1: a ``model`` reply with no files is invalid. Q-2: a reply without a non-empty ``reason`` is invalid (the skip
    comment needs it). Q-4: every entry is validated, then the first ``max_files`` are kept.

    ``depends_on`` (R-3.1, R-3.5) is an advisory hint: it must be a list of paths, but unknown or self edges are
    dropped and cycles are broken (:func:`_sanitise_dependencies`) rather than failing the reply. This runs over every
    path in the reply, before the ``max_files`` truncation (OD-15, provisional).
    The kept files are those on a call chain from a changed file (R-3.6, :func:`select_call_chain`).
    """
    verdict = reply.get("verdict")
    if verdict not in (VERDICT_MODEL, VERDICT_SKIP):
        raise TriageError(_ERR_TRIAGE_VERDICT_IS_NOT_MODEL_OR)
    reason = reply.get("reason")
    if not _nonempty_str(reason):
        raise TriageError(_ERR_TRIAGE_REPLY_HAS_NO_REASON)
    reason = sanitize_reason(str(reason))
    if not reason:
        raise TriageError(_ERR_TRIAGE_REPLY_HAS_NO_REASON)
    if verdict == VERDICT_SKIP:
        return TriageSkip(reason)
    entries = reply.get("files")
    if not isinstance(entries, list) or not entries:
        raise TriageError(_ERR_TRIAGE_MODEL_REPLY_SELECTS_NO_)
    changed_set = set(changed_files)
    selected: list[SelectedFile] = []
    for entry in entries:
        selected.append(await _validate_entry(entry, changed_set, path_exists))
    selected = _sanitise_dependencies(selected)
    kept = tuple(_truncate(select_call_chain(selected), max(max_files, 0)))
    if not kept:
        # max_files <= 0 would otherwise yield a "model" verdict that selects nothing (violates Q-1).
        raise TriageError(_ERR_TRIAGE_MODEL_REPLY_SELECTS_NO_)
    return TriageModel(reason, kept)


def _normalise_path(path: str) -> str:
    path = path.strip()
    while path.startswith("./"):
        path = path[2:].lstrip("/")
    return path


def _sanitise_dependencies(files: Sequence[SelectedFile]) -> list[SelectedFile]:
    """``depends_on`` is an advisory hint, so repair it instead of rejecting the reply: normalise path spelling
    (``./b.py`` -> ``b.py``), drop edges to self or to paths that are not selected files, and drop back edges so the
    graph is acyclic (depth-first in triage order; an edge to a file on the current path is the back edge)."""
    known = {f.path for f in files}
    edges = {
        f.path: tuple(dict.fromkeys(d for d in map(_normalise_path, f.depends_on) if d in known and d != f.path))
        for f in files
    }
    done: set[str] = set()
    on_path: set[str] = set()

    def visit(path: str) -> None:
        on_path.add(path)
        edges[path] = tuple(d for d in edges[path] if d not in on_path)
        for dep in edges[path]:
            if dep not in done:
                visit(dep)
        on_path.discard(path)
        done.add(path)

    for f in files:
        if f.path not in done:
            visit(f.path)
    return [replace(f, depends_on=edges[f.path]) for f in files]


def dependency_ranks(files: Sequence[SelectedFile]) -> dict[str, int]:
    """Rank per path: 0 without dependencies, else 1 + the highest rank among its dependencies. Edges to paths not in
    ``files`` are ignored. Paths on a cycle (or depending on one) are absent from the result."""
    paths = {f.path for f in files}
    deps = {f.path: {d for d in f.depends_on if d in paths and d != f.path} for f in files}
    ranks: dict[str, int] = {}
    while True:
        ready = {
            p: 1 + max((ranks[d] for d in ds), default=-1)
            for p, ds in deps.items()
            if p not in ranks and ds <= ranks.keys()
        }
        if not ready:
            return ranks
        ranks.update(ready)


def dependency_order(files: Sequence[SelectedFile]) -> list[SelectedFile]:
    """Topological order for spec generation (R-3.2): by rank, ties by the order of ``files`` (triage order).

    Files without dependencies go first. Edges to paths not in ``files`` are ignored. A cyclic file (which
    ``validate_reply`` never returns) is appended last in list order so no file is lost.
    """
    ranks = dependency_ranks(files)
    ordered = sorted((f for f in files if f.path in ranks), key=lambda f: ranks[f.path])  # sorted() is stable
    return ordered + [f for f in files if f.path not in ranks]


def _truncate(files: Sequence[SelectedFile], limit: int) -> list[SelectedFile]:
    """Keep at most ``limit`` files in triage order. Changed files are taken first, each followed by its
    dependencies nearest-first while room remains, so a changed file is never cut for a file that is not changed.
    Any room left is filled in triage order."""
    if len(files) <= limit:
        return list(files)
    by_path = {f.path: f for f in files}
    kept: dict[str, None] = {}
    for f in (f for f in files if f.changed):
        queue = [f.path]
        while queue and len(kept) < limit:
            cur = queue.pop(0)
            if cur not in kept and cur in by_path:
                kept[cur] = None
                queue.extend(by_path[cur].depends_on)
    for f in files:
        if len(kept) < limit:
            kept.setdefault(f.path)
    return [f for f in files if f.path in kept]


def select_call_chain(files: Sequence[SelectedFile]) -> list[SelectedFile]:
    """R-3.6 (provisional reading): keep a file only when it is linked to a changed file through ``depends_on``,
    following edges in either direction (callees and direct callers). Triage order is kept. With no changed file there
    is no anchor and every file is kept. Reads only the triage reply (R-4.1)."""
    anchors = {f.path for f in files if f.changed}
    if not anchors:
        return list(files)
    neighbours: dict[str, set[str]] = {f.path: set() for f in files}
    for f in files:
        for dep in f.depends_on:
            if dep in neighbours:
                neighbours[f.path].add(dep)
                neighbours[dep].add(f.path)
    seen, todo = set(anchors), list(anchors)
    while todo:
        for n in neighbours[todo.pop()] - seen:
            seen.add(n)
            todo.append(n)
    return [f for f in files if f.path in seen]


async def _validate_entry(entry: object, changed_set: set[str], path_exists: PathExists) -> SelectedFile:
    if not isinstance(entry, dict):
        raise TriageError(_ERR_TRIAGE_FILE_ENTRY_IS_NOT_AN_OB)
    path = entry.get("path")
    changed = entry.get("changed")
    why = entry.get("why")
    behaviour = entry.get("behaviour")
    if not isinstance(path, str) or not path.strip():
        raise TriageError(_ERR_TRIAGE_FILE_ENTRY_HAS_NO_PATH)
    if (
        not isinstance(changed, bool)
        or not isinstance(why, str)
        or not isinstance(behaviour, str)
        or not why.strip()
        or not behaviour.strip()
    ):
        raise TriageError(_ERR_TRIAGE_FILE_ENTRY_LACKS_CHANGE)
    if not await path_exists(path):
        raise TriageError(_ERR_TRIAGE_SELECTED_A_PATH_THAT_DO)
    if changed != (path in changed_set):
        raise TriageError(_ERR_TRIAGE_CHANGED_DISAGREES_WITH_)
    return SelectedFile(path, changed, why, behaviour, _parse_depends_on(entry.get("depends_on")))


def _parse_depends_on(value: object) -> tuple[str, ...]:
    """Absent (or null) means no dependencies. Otherwise a list of non-empty path strings; duplicates are dropped."""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise TriageError(_ERR_TRIAGE_DEPENDS_ON_NOT_PATHS)
    return tuple(dict.fromkeys(value))
