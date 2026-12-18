"""Quint triage contracts and pure rules: the selection types, the path-glob gate, and the reply parser and validator.

The triage reply is untrusted; it is validated here before any later step uses it. Nothing in this module calls a
backend. ``quint_review`` runs the triage call and re-exports these names.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from dotharness.pr_review.runners.common import QUINT_REVIEW_MARKER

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


class TriageError(Exception):
    """The triage run failed or its reply failed validation. Carries a short reason, never backend output."""


@dataclass(frozen=True)
class SelectedFile:
    path: str
    changed: bool
    why: str
    behaviour: str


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


def _glob_to_regex(glob: str) -> re.Pattern[str]:
    """Translate a path glob: ``*`` and ``?`` stay inside a path segment, ``**`` crosses segments."""
    out: list[str] = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out))


def is_eligible(changed_files: Sequence[str], paths: Sequence[str]) -> bool:
    """FR-3.1: empty ``paths`` makes every PR eligible, otherwise a changed file must match a glob."""
    if not paths:
        return True
    patterns = [_glob_to_regex(p) for p in paths]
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
    kept = tuple(selected[: max(max_files, 0)])
    if not kept:
        # max_files <= 0 would otherwise yield a "model" verdict that selects nothing (violates Q-1).
        raise TriageError(_ERR_TRIAGE_MODEL_REPLY_SELECTS_NO_)
    return TriageModel(reason, kept)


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
    return SelectedFile(path, changed, why, behaviour)
