"""Pure rules of the intake stage: open-decisions log parsing and the git-boundary violation message.

No subprocess and no I/O: each function turns text or snapshots into plain values.
"""

from __future__ import annotations

import re
from pathlib import Path

from dotharness.language import DEFAULT_LANGUAGE, LOCALIZED_HEADINGS, expected_heading
from dotharness.sisyphus.intake_contracts import OpenDecision

_OPEN_DECISIONS_ENGLISH = "Open decisions log"
_PREFIX = r"^(?:(#{1,6})\s*(?:\d+\.\s*)?|\*\*\s*)"
_ENGLISH_PHRASE = r"open[- ](?:decision|question)s?\b"
_HEADING = re.compile(_PREFIX + _ENGLISH_PHRASE, re.IGNORECASE)
_TRANSLATIONS = dict(LOCALIZED_HEADINGS[_OPEN_DECISIONS_ENGLISH])


def _heading_pattern(language: str | None) -> re.Pattern[str]:
    """Return the heading regex: plain English for ``en``, bilingual only for another code, both for ``None``."""
    if language == DEFAULT_LANGUAGE:
        return _HEADING
    if language is None:
        phrases = "|".join(re.escape(t) for t in _TRANSLATIONS.values())
        return re.compile(f"{_PREFIX}(?:(?:{phrases})\\s+-\\s+)?{_ENGLISH_PHRASE}", re.IGNORECASE)
    expected_heading(language, _OPEN_DECISIONS_ENGLISH)  # raises ValueError for an unsupported language
    return re.compile(f"{_PREFIX}{re.escape(_TRANSLATIONS[language])}\\s+-\\s+{_ENGLISH_PHRASE}", re.IGNORECASE)


_ANY_HEADING = re.compile(r"^(#{1,6})\s")
_ENTRY = re.compile(r"^\s*(?:(\d+)[.)]|[-*+]\s+D-(\d+)\s*[:.)]?)\s+(.*)$")
_RESOLVED_LEADING = re.compile(r"^\W*resolved\b", re.IGNORECASE)
_RESOLVED_STATUS = re.compile(r"\bstatus:\s*resolved\b", re.IGNORECASE)
_NONE = re.compile(r"^\W*(?:none|n/?a|nothing|no (?:open )?(?:decisions?|questions?))\b\W*$", re.IGNORECASE)
_MENTION = re.compile(
    "|".join(["open[- ]decisions?", *(re.escape(t.lower()) for t in _TRANSLATIONS.values())]),
    re.IGNORECASE,
)


def _is_resolved(text: str) -> bool:
    return bool(_RESOLVED_LEADING.search(text) or _RESOLVED_STATUS.search(text))


def _unparsed(reason: str) -> tuple[OpenDecision, ...]:
    return (OpenDecision(0, f"Open-decisions log could not be parsed ({reason}); resolve it by hand"),)


def _section_lines(text: str, heading_re: re.Pattern[str]) -> tuple[bool, list[str]]:
    """Return ``(found, lines)``: the first open-decisions section with an entry, else the first section.

    A section runs from its heading to the next heading of equal or higher rank.
    """
    sections: list[list[str]] = []
    section: list[str] | None = None
    level = 0
    for line in text.splitlines():
        heading = _ANY_HEADING.match(line)
        if section is not None and heading and len(heading.group(1)) <= level:
            section = None
        m = heading_re.match(line)
        if m and section is None:  # a nested "Open ..." line stays in the enclosing section
            level = len(m.group(1)) if m.group(1) else 7
            section = []
            sections.append(section)
        elif section is not None:
            section.append(line)
    if not sections:
        return False, []
    return True, next((s for s in sections if any(_ENTRY.match(x) for x in s)), sections[0])


def _scan_log(text: str, language: str | None) -> tuple[bool, list[list[str]], list[str]]:
    """Return ``(found, entries, body)`` for the open-decisions section of ``text``."""
    found, section = _section_lines(text, _heading_pattern(language))
    entries: list[list[str]] = []
    body: list[str] = []
    for line in section:
        stripped = line.strip()
        if stripped:
            body.append(stripped)
        entry = _ENTRY.match(line)
        if entry:
            entries.append([entry.group(1) or entry.group(2), entry.group(3).strip()])
        elif entries and stripped:
            entries[-1][1] += " " + stripped
    return found, entries, body


def parse_open_decisions(text: str, language: str = DEFAULT_LANGUAGE) -> tuple[OpenDecision, ...]:
    """Return the unresolved entries of the brief's open-decisions log, failing closed.

    The log is the section under a heading (or a bold line) named "Open decisions"; entries are
    numbered items or ``- D-n:`` bullets. An entry starting with "resolved" (after any markup) or
    containing "status: resolved" is not blocking. A section that is explicitly "None" yields no
    decisions. If the text mentions open decisions but no section parses, or a section has content
    but no entries, a single sentinel decision (number 0) is returned so C1 still blocks.

    ``language`` selects the accepted heading: ``en`` the plain English heading, any other code
    only ``<translation> - <English>``. A heading in the wrong form counts as a mention and blocks.
    """
    found, entries, body = _scan_log(text, language)
    if not found:
        return _unparsed("no recognisable section") if _MENTION.search(text) else ()
    if not entries and body and not all(_NONE.match(b) for b in body):
        return _unparsed("section has content but no entries")
    return tuple(OpenDecision(int(n), t) for n, t in entries if not _is_resolved(t))


_STATUS = re.compile(r"\bstatus:\s*resolved\b[\s\-.\u2013\u2014:]*", re.IGNORECASE)


def parse_resolved_decisions(text: str) -> tuple[OpenDecision, ...]:
    """Return the resolved entries (number and text) of the brief's open-decisions log.

    Uses the same section and entry detection as `parse_open_decisions`. No section, a section
    that is "None", or one without resolved entries yields an empty tuple. Plain and bilingual
    headings are both accepted, whatever the language.
    """
    found, entries, _ = _scan_log(text, None)
    if not found:
        return ()
    return tuple(OpenDecision(int(n), t) for n, t in entries if _is_resolved(t))


def split_resolved_decision(text: str) -> tuple[str, str]:
    """Split a resolved entry into ``(question, answer)``.

    The question is the text before the ``Status:`` marker, the answer the text after
    ``Status: resolved`` and any following ``-`` or ``.``. An entry that begins with "Resolved"
    has no separate question: it is returned whole as the answer, with an empty question.
    """
    if re.match(r"^\W*resolved\b", text, re.IGNORECASE):
        return "", text.strip()
    m = _STATUS.search(text)
    if not m:
        return text.strip(), ""
    return text[: m.start()].strip(), text[m.end() :].strip()


MAX_LISTED_PATHS = 10

_Snapshot = tuple[bytes, dict[str, str], bytes, bytes]


def _entry_paths(status: bytes) -> list[str]:
    """Paths of the NUL-separated status entries, verbatim as git reported them (after the 3-character prefix)."""
    return [e[3:].decode("utf-8", "surrogateescape") for e in status.split(b"\0") if len(e) > 3]


def _describe_difference(repo_dir: Path | str, before: _Snapshot, after: _Snapshot) -> str:
    """The violation message: the fixed first sentence, then the added/removed/changed paths and HEAD/branch markers."""
    message = f"intake changed the target repository {repo_dir}: git state differs before and after"
    before_entries = set(before[0].split(b"\0"))
    after_entries = set(after[0].split(b"\0"))
    added = _entry_paths(b"\0".join(sorted(after_entries - before_entries)))
    removed = _entry_paths(b"\0".join(sorted(before_entries - after_entries)))
    changed = sorted(p for p in before[1].keys() & after[1].keys() if before[1][p] != after[1][p])
    groups = [("added", added), ("removed", removed), ("changed", changed)]
    budget = MAX_LISTED_PATHS
    omitted = 0
    parts: list[str] = []
    for label, paths in groups:
        shown = paths[: max(budget, 0)]
        budget -= len(shown)
        omitted += len(paths) - len(shown)
        if shown:
            parts.append(f"{label}: {', '.join(shown)}")
    if omitted:
        parts.append(f"and {omitted} more")
    if before[2] != after[2]:
        parts.append("HEAD changed")
    if before[3] != after[3]:
        parts.append("branch changed")
    return f"{message}; {'; '.join(parts)}" if parts else message
