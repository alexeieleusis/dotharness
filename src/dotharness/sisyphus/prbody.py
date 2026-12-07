"""Extractors for the pull-request description (work item #109).

Pure functions over paths and strings; no code host CLI (for example ``gh``), no harness, no spec-prism-flow imports. Git output is passed
in as text by the caller. Each extractor returns a plain string: either the section text or a one-line note
saying why it is missing (degradation). Sanitising, size limits and composition live elsewhere.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from dotharness.code_host.limits import (
    DEFAULT_MAX_CHANGE_REQUEST_BODY_CHARS,
    DISCLAIMER_SUFFIX_LEN,
    append_disclaimer,
)
from dotharness.sisyphus.intake import parse_resolved_decisions, split_resolved_decision
from dotharness.sisyphus.modified import format_percent, parse_modified
from dotharness.sisyphus.plan import leaf_stems as _plan_leaf_stems
from dotharness.sisyphus.plan import plan_path, read_spf_config
from dotharness.sisyphus.refactor_handoff import parse_listed_edits

PLAN_NOT_MATCHED_NOTE = (
    "Note: the plan directory could not be matched to this work item; plan-derived sections omitted."
)

# ``git log`` arguments (after ``git``) producing the lines ``parse_commits`` reads.
COMMIT_LOG_FORMAT = "--format=%h%x09%s"


def commit_log_args(base: str) -> list[str]:
    """Arguments for ``git`` listing ``origin/<base>..HEAD``, oldest first, as ``sha<TAB>subject`` lines."""
    return ["log", "--reverse", COMMIT_LOG_FORMAT, f"origin/{base}..HEAD"]


# --------------------------------------------------------------- FR-3 locating


def _locate(spf: Path, repo: Path, key: str) -> Path | None:
    try:
        return plan_path(read_spf_config(spf), repo, key)
    except (OSError, ValueError):
        return None


def locate_plan_dir(spf: Path, repo: Path) -> Path | None:
    """``plan.workspace_dir`` from the spec-prism-flow TOML (relative values resolve against ``repo``), or ``None``."""
    return _locate(spf, repo, "workspace_dir")


def locate_phase_dir(spf: Path, repo: Path) -> Path | None:
    """``plan.phase_dir`` from the TOML (relative values resolve against ``repo``), or ``None``."""
    return _locate(spf, repo, "phase_dir")


def plan_dir_matches_brief(plan_dir: Path, brief_path: Path) -> bool:
    """True when ``<plan_dir>/init_manifest.json`` has a ``"brief"`` resolving to ``brief_path`` (D-1)."""
    try:
        manifest = json.loads((plan_dir / "init_manifest.json").read_text(encoding="utf-8"))
        recorded = manifest.get("brief") if isinstance(manifest, dict) else None
        if not isinstance(recorded, str) or not recorded:
            return False
        return Path(recorded).expanduser().resolve() == brief_path.expanduser().resolve()
    except (OSError, ValueError):
        return False


def leaf_stems(phase_dir: Path) -> list[str]:
    """The shared leaf list (``plan.leaf_stems``); raises ``ValueError`` when empty, callers turn that into a note."""
    stems = _plan_leaf_stems(phase_dir)
    if not stems:
        raise ValueError(f"no leaves found in {phase_dir}")  # noqa: TRY003
    return stems


def _strip_number(stem: str) -> str:
    return re.sub(r"^\d+-", "", stem)


def _number(stem: str) -> str | None:
    m = re.match(r"^(\d{2})-", stem)
    return m.group(1) if m else None


def select_handoffs(handoff_dir: Path, stems: Sequence[str]) -> dict[str, list[Path]]:
    """Map each leaf stem to its handoff files: ``NN-<stem>.md`` and ``NN-<stem>-followup.md``, ``NN`` two digits.

    ``<stem>`` may be any of: the full leaf stem (``05-c-docs-wording-leaf``), the stem without its own number
    prefix (``c-docs-wording-leaf``), and, when the stem ends in ``-leaf``, the same two forms without that suffix
    (``05-c-docs-wording``, ``c-docs-wording``).
    """
    out: dict[str, list[Path]] = {s: [] for s in stems}
    names = sorted(p for p in handoff_dir.iterdir() if p.is_file())
    for stem in stems:
        bare = _strip_number(stem)
        variants = {stem, bare}
        if bare.endswith("-leaf") and len(bare) > len("-leaf"):
            variants |= {stem.removesuffix("-leaf"), bare.removesuffix("-leaf")}
        for p in names:
            for v in variants:
                if re.fullmatch(rf"\d{{2}}-{re.escape(v)}(?:-followup)?\.md", p.name):
                    out[stem].append(p)
                    break
    return out


# ----------------------------------------------------------------- FR-4 summary


def _numbered_section(text: str, n: int) -> str | None:
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if re.match(rf"^## {n}\.", ln)), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return "\n".join(lines[start:end]).strip()


def summary_from_text(text: str) -> str:
    """Sections ``## 1.`` to ``## 4.`` of the requirements text; absent sections are skipped."""
    sections = [s for n in range(1, 5) if (s := _numbered_section(text, n))]
    if not sections:
        return "Note: Summary unavailable: no sections 1-4 found in requirements.md."
    return "\n\n".join(sections)


def extract_summary(plan_dir: Path) -> str:
    """``summary_from_text`` over ``<plan_dir>/requirements.md``; a one-line note when it cannot be read."""
    try:
        text = (plan_dir / "requirements.md").read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        return f"Note: Summary unavailable: cannot read requirements.md ({type(exc).__name__})."
    return summary_from_text(text)


# ----------------------------------------------------------------- FR-5 phases


def parse_commits(log_text: str) -> list[tuple[str, str]]:
    """``(sha, subject)`` pairs from ``sha<TAB>subject`` lines, in input order."""
    commits = []
    for line in log_text.splitlines():
        sha, sep, subject = line.partition("\t")
        if sep and sha.strip():
            commits.append((sha.strip(), subject.strip()))
    return commits


def _match_leaf(subject: str, stems: Sequence[str]) -> str | None:
    """Stem match (longest first) wins over number match; the first leaf in order wins among number matches."""
    low = subject.lower()
    for stem in sorted(stems, key=lambda s: -len(_strip_number(s))):
        if _strip_number(stem).lower() in low or stem.lower() in low:
            return stem
    for stem in stems:
        num = _number(stem)
        if num and re.search(rf"(?<![\w#/]){num}(?!\w)", subject):
            return stem
    return None


def list_phases(phase_dir: Path, log_text: str | None) -> str:
    """One line per leaf with the SHA and subject of its commit(s), then unmatched commits."""
    try:
        stems = leaf_stems(phase_dir)
    except (OSError, ValueError) as exc:
        return f"Note: Phases unavailable: cannot read the leaf list ({type(exc).__name__})."
    if log_text is None:
        return "Note: Phases unavailable: git log failed."
    matched: dict[str, list[tuple[str, str]]] = {s: [] for s in stems}
    unmatched: list[tuple[str, str]] = []
    for sha, subject in parse_commits(log_text):
        leaf = _match_leaf(subject, stems)
        if leaf is None:
            unmatched.append((sha, subject))
        else:
            matched[leaf].append((sha, subject))
    lines = []
    for stem in stems:
        commits = matched[stem]
        if commits:
            lines.append(f"- {stem}: " + "; ".join(f"{sha} {subject}" for sha, subject in commits))
        else:
            lines.append(f"- {stem}")
    if unmatched:
        lines.append("")
        lines.append("Commits not matched to a phase:")
        lines.extend(f"- {sha} {subject}" for sha, subject in unmatched)
    return "\n".join(lines)


# -------------------------------------------------------------- FR-7 deviations

_DEVIATION_BULLET = re.compile(r"^- Deviations from the plan:[ \t]*(.*)$")


def _deviation_text(handoff: str) -> str | None:
    """Text after the bullet up to the next top-level ``- `` bullet; ``None`` when the bullet is absent."""
    lines = handoff.splitlines()
    for i, line in enumerate(lines):
        m = _DEVIATION_BULLET.match(line)
        if m:
            body = [m.group(1)]
            for nxt in lines[i + 1 :]:
                if nxt.startswith("- "):
                    break
                body.append(nxt)
            return "\n".join(body).strip()
    return None


_NONE = re.compile(r"none(?:$|[.;!:,]|\s*\()", re.IGNORECASE)


def _is_none(text: str) -> bool:
    """True when the bullet starts with the word ``None`` (then end of text or ``.;!:,(``), whatever follows."""
    return _NONE.match(text.strip()) is not None


def _handoff_deviation(stem: str, path: Path) -> tuple[str | None, str | None]:
    """``(entry, note)`` for one handoff file; at most one of them is set."""
    try:
        text = _deviation_text(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, f"Note: cannot read handoff {path.name}."
    if text is None:
        return None, f"Note: no deviations bullet found in handoff {path.name}."
    if text and not _is_none(text):
        return f"- {stem}: {text}", None
    return None, None


def _stem_deviation(stem: str, files: list[Path]) -> tuple[list[str], list[str]]:
    """``(entries, notes)`` for one leaf's handoff files."""
    if not files:
        return [], [f"Note: no handoff found for {stem}."]
    entries: list[str] = []
    notes: list[str] = []
    for path in files:
        entry, note = _handoff_deviation(stem, path)
        if entry:
            entries.append(entry)
        if note:
            notes.append(note)
    return entries, notes


def extract_deviations(handoff_dir: Path, stems: Sequence[str]) -> str:
    """Deviations from each leaf's handoff(s); notes for missing handoffs or bullets."""
    try:
        by_stem = select_handoffs(handoff_dir, stems)
    except OSError:
        return f"Note: Deviations unavailable: handoffs directory {handoff_dir.name} is absent or unreadable."
    if stems and not any(by_stem[s] for s in stems):
        return f"Note: no handoffs found for any of the {len(stems)} leaves; deviations could not be checked."
    all_entries: list[str] = []
    all_notes: list[str] = []
    for stem in stems:
        entries, notes = _stem_deviation(stem, by_stem[stem])
        all_entries.extend(entries)
        all_notes.extend(notes)
    if not all_entries and not all_notes:
        return "None reported."
    parts = list(all_entries)
    parts.extend(all_notes)
    return "\n".join(parts)


class RefactorHandoff(NamedTuple):
    set: str
    deviation: str | None
    notes: tuple[str, ...]


def _refactor_set_name(path: Path, prefix: str = "refactor") -> str:
    return path.name.removeprefix(f"{prefix}-").removesuffix(".md")


def extract_refactor_handoffs(paths: Sequence[Path], prefix: str = "refactor") -> list[RefactorHandoff]:
    """One result per refactor handoff, in input order; missing bullets and unreadable files become notes.

    ``prefix`` is the handoff file-name prefix (``prework`` for the pre-work stage's handoffs).
    """
    results: list[RefactorHandoff] = []
    for path in paths:
        name = _refactor_set_name(path, prefix)
        entry, note = _handoff_deviation(name, path)
        results.append(RefactorHandoff(name, entry, (note,) if note else ()))
    return results


def _modified_items(modified: object) -> list[str]:
    """``- <path>: <NN>%`` per well-formed ``modified`` item; ``[]`` for a missing or malformed value."""
    return [f"- {path}: {format_percent(ratio)}" for path, ratio in parse_modified(modified)]


def _refactor_record_lines(record: Mapping[str, Any]) -> list[str]:
    """Heading plus the Evidence and Fallback bullets of one selection record."""
    lines = [f"### {record['set']}", ""]
    modified = _modified_items(record.get("modified"))
    if modified:
        lines.extend(["- Modified files (share of file changed in this branch):", *modified])
    entries = [f"  - {item}" for item in record["evidence"]]
    lines.extend(["- Evidence:", *entries] if entries else ["- Evidence: none"])
    lines.append(f"- Fallback: {'yes' if record['fallback'] else 'no'}")
    return lines


def _refactor_handoff_lines(set_name: str, result: Mapping[str, object] | None) -> list[str]:
    """Handoff-derived lines for one group; pure, no embedding (the caller's ``embed`` runs later)."""
    if result is None:
        return [f"Note: no handoff found for set {set_name}."]
    notes: Any = result["notes"]
    text = result["deviation"]
    # None means either an explicit "none" or an unparsed field; a note marks the latter.
    missing = "unknown (see note)" if notes else "none"
    value = missing if text is None else str(text)
    bullet = f"- Deviations: {value}" if value else "- Deviations:"
    lines = bullet.split("\n")
    lines.extend(notes)
    return lines


def format_refactor_section(records: Sequence[Mapping[str, Any]], results: Mapping[str, Any]) -> str:
    """Return the PR body Refactor section text: one group per record, in input order."""
    groups = [
        "\n".join([
            *_refactor_record_lines(record),
            *_refactor_handoff_lines(record["set"], results.get(record["set"])),
        ])
        for record in records
    ]
    return "\n\n".join(groups)


# ---------------------------------------------------------------- FR-6 decisions


def format_decisions(brief_text: str) -> str:
    """Resolved decisions from the brief, one bullet each; ``""`` when there are none (omit the section)."""
    lines = []
    for d in parse_resolved_decisions(brief_text):
        question, answer = split_resolved_decision(d.text)
        if not question:
            lines.append(f"- {d.number}. {answer}")
        elif answer:
            lines.append(f"- {d.number}. {question} Resolution: {answer}")
        else:
            lines.append(f"- {d.number}. {question}")
    return "\n".join(lines)


def extract_decisions(brief_path: Path) -> str:
    """``format_decisions`` over the brief file; a one-line note when the brief cannot be read."""
    try:
        text = brief_path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        return f"Note: Decisions unavailable: cannot read the brief ({type(exc).__name__})."
    return format_decisions(text)


# ------------------------------------------------- sanitise, redact, compose

MAX_BODY_CHARS = DEFAULT_MAX_CHANGE_REQUEST_BODY_CHARS
ZWSP = "​"
FULL_FILE_NOTE = (
    "Note: the full requirements are in `requirements.md` in the plan directory "
    "(`<plan-dir>/requirements.md`) on the machine that ran Sisyphus."
)
TRUNCATED_NOTE = (
    "Note: this description was truncated; the full requirements are in `requirements.md` in the plan "
    "directory (`<plan-dir>/requirements.md`) on the machine that ran Sisyphus."
)

_MENTION = re.compile(r"@(?=[A-Za-z0-9])")
_ISSUE_REF = re.compile(r"#(?=\d)")
_DETAILS_CLOSE = re.compile(r"</(?=details)", re.IGNORECASE)


def sanitise(text: str) -> str:
    """Neutralise mentions, ``#N`` references and ``</details>`` in embedded text (FR-10, FR-8)."""
    text = _MENTION.sub("@" + ZWSP, text)
    text = _ISSUE_REF.sub("#" + ZWSP, text)
    return _DETAILS_CLOSE.sub("&lt;/", text)


def redact_paths(text: str, workspace: Path, plan_dir: Path | None, home: Path | None = None) -> str:
    """Replace workspace, plan dir and home-directory paths with placeholders, longest first (FR-11)."""
    pairs: list[tuple[str, str]] = []

    def add(path: Path, placeholder: str) -> None:
        forms = {str(path)}
        with contextlib.suppress(OSError):
            forms.add(str(path.resolve()))
        pairs.extend((form, placeholder) for form in forms if form.rstrip("/"))

    add(workspace, "<workspace>")
    if plan_dir is not None:
        add(plan_dir, "<plan-dir>")
    add(home if home is not None else Path.home(), "~")
    for form in ("${HOME}", "$HOME"):
        pairs.append((form, "~"))
    for form, placeholder in sorted(pairs, key=lambda p: len(p[0]), reverse=True):
        text = re.sub(re.escape(form.rstrip("/")) + r"(?![\w-])", lambda _m, p=placeholder: p, text)
    return text


def embed(text: str, workspace: Path, plan_dir: Path | None, home: Path | None = None) -> str:
    """Redact paths, then sanitise: the treatment every embedded text receives."""
    return sanitise(redact_paths(text, workspace, plan_dir, home))


def requirements_block(requirements: str) -> str:
    """The ``<details>`` block holding the (already embedded) requirements text (FR-8)."""
    return f"<details><summary>Full requirements</summary>\n\n{requirements.strip()}\n\n</details>"


def read_requirements(plan_dir: Path | None) -> str | None:
    """Text of ``<plan_dir>/requirements.md`` or ``None`` when missing or unreadable."""
    if plan_dir is None:
        return None
    try:
        return (plan_dir / "requirements.md").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _truncate(text: str, limit: int) -> str:
    cut = text[: max(limit, 0)]
    if cut.count("```") % 2:
        cut = cut[: max(limit - 4, 0)]
        if cut.count("```") % 2:
            cut += "\n```"
    return cut


def work_item_header(item: str) -> str:
    """Return the PR-body header for a work item; the single owner of the ``Closes`` closing-keyword line."""
    return f"Closes {item}"


_TRUNCATED_TAIL = "\n\n" + TRUNCATED_NOTE
_HEADER_SEP = "\n\n"


def _reserve(disclaimer: bool) -> int:
    """Code points the disclaimer adds to a body: ``DISCLAIMER_SUFFIX_LEN`` when enabled, else 0."""
    return DISCLAIMER_SUFFIX_LEN if disclaimer else 0


def _finish(body: str, disclaimer: bool) -> str:
    """The very last step of composition: the disclaimer (idempotent) when enabled, else the body as is."""
    return append_disclaimer(body) if disclaimer else body


def min_viable_chars(item: str, disclaimer: bool = True) -> int:
    """Smallest ``max_chars`` that fits the header, the truncation note and the disclaimer without clipping any."""
    return len(work_item_header(item)) + len(_HEADER_SEP) + len(_TRUNCATED_TAIL) + _reserve(disclaimer)


def compose_body(
    item: str,
    *,
    summary: str = "",
    phases: str = "",
    decisions: str = "",
    deviations: str = "",
    refactor: str = "",
    requirements: str | None = None,
    prework_link: str = "",
    workspace: Path,
    plan_dir: Path | None = None,
    home: Path | None = None,
    max_chars: int = MAX_BODY_CHARS,
    disclaimer: bool = True,
) -> str:
    """Assemble the pull-request body from already-extracted section strings (FR-1, G2, FR-9, FR-12).

    ``prework_link`` is the one line naming the pre-work PR this one stacks on (``""`` for none); it follows the
    header and is not embedded (it holds a link).

    Never raises for missing content: empty sections are omitted, ``requirements=None`` becomes a one-line note.
    ``len(result) <= max_chars`` holds whenever ``len(header) <= max_chars``; the header is never truncated,
    so a smaller ``max_chars`` yields the header alone.

    With ``disclaimer`` the disclaimer is the very end of the body and its length is reserved from ``max_chars``.
    """
    header = work_item_header(item)
    reserve = _reserve(disclaimer)
    limit = max_chars - reserve

    def emb(text: str) -> str:
        return embed(text, workspace, plan_dir, home).strip()

    parts: list[str] = [prework_link.strip()] if prework_link.strip() else []
    for title, text in (
        ("Summary", summary),
        ("Phases", phases),
        ("Decisions", decisions),
        ("Deviations", deviations),
        ("Refactor", refactor),
    ):
        if text.strip():
            parts.append(f"## {title}\n\n{emb(text)}")

    details: str | None = None
    if requirements is None:
        parts.append("Note: `requirements.md` is missing or unreadable; full requirements omitted.")
    elif requirements.strip():
        details = requirements_block(emb(requirements))

    def assemble(extra: list[str]) -> str:
        return "\n\n".join([header, *parts, *extra])

    body = assemble([details] if details else [])
    if len(body) <= limit:
        return _finish(body, disclaimer)
    if details:
        body = assemble([FULL_FILE_NOTE])
        if len(body) <= limit:
            return _finish(body, disclaimer)
    rest = "\n\n".join(parts)
    budget = max_chars - min_viable_chars(item, disclaimer)
    body = f"{header}{_HEADER_SEP}{_truncate(rest, budget)}{_TRUNCATED_TAIL}"
    return _finish(body[: max(limit, len(header))], disclaimer)


# ------------------------------------------------------------------ assembly


def _refactor_handoff_path(handoff_dir: Path | None, set_name: str, prefix: str = "refactor") -> Path | None:
    """``<dir>/<prefix>-<set>.md`` when it names a single file in ``handoff_dir`` and is a file, else ``None``."""
    bad_seps = {"/", "\\", os.sep, *([os.altsep] if os.altsep else [])}
    if handoff_dir is None or not set_name or set_name in {".", ".."} or "\0" in set_name:
        return None
    if any(sep in set_name for sep in bad_seps):
        return None
    path = handoff_dir / f"{prefix}-{set_name}.md"
    try:
        return path if path.is_file() else None
    except (OSError, ValueError):
        return None


def _refactor_text(records: Sequence[Mapping[str, object]], handoff_dir: Path | None) -> str:
    """Refactor section text for the usable records; ``""`` when there are none."""
    usable = [r for r in records if _is_well_formed_record(r)]
    notes = [
        f"Note: malformed selection record for {r['set']}."
        for r in records
        if isinstance(r, Mapping) and isinstance(r.get("set"), str) and not _is_well_formed_record(r)
    ]
    if not usable:
        return "\n".join(notes)
    found = (_refactor_handoff_path(handoff_dir, str(r["set"])) for r in usable)
    results = extract_refactor_handoffs([p for p in found if p is not None])
    section = format_refactor_section(usable, {h.set: h._asdict() for h in results})
    return "\n\n".join([section, *notes])


def _is_well_formed_record(record: object) -> bool:
    """True when ``record`` has a str ``set``, list-of-str ``files`` and ``evidence``, and a bool ``fallback``."""
    if not isinstance(record, Mapping) or not isinstance(record.get("set"), str):
        return False
    for key in ("files", "evidence"):
        items = record.get(key)
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            return False
    return isinstance(record.get("fallback"), bool)


async def build_body(
    item: str,
    *,
    brief_path: Path,
    plan_dir: Path,
    phase_dir: Path,
    base_branch: str,
    workspace: Path,
    run_git: Callable[[Sequence[str]], Awaitable[str | None]],
    refactor_records: Sequence[Mapping[str, object]] = (),
    refactor_handoff_dir: Path | None = None,
    prework_link: str = "",
    max_chars: int = MAX_BODY_CHARS,
    disclaimer: bool = True,
) -> str:
    """Locate the artifacts, check plan ownership, degrade per section and compose the body (FR-12, D-6).

    ``run_git`` runs ``git`` with the given arguments and returns stdout, or ``None`` when the command fails.
    Extractors return notes for missing input; this function adds notes only for the cases it detects itself
    (plan not matched, leaf list unavailable). The caller owns the outer guard against unexpected errors.
    """
    decisions = extract_decisions(brief_path)
    summary = phases = deviations = ""
    requirements = None
    if plan_dir_matches_brief(plan_dir, brief_path):
        requirements = read_requirements(plan_dir)
        summary = (
            summary_from_text(requirements)
            if requirements is not None
            else "Note: Summary unavailable: cannot read requirements.md."
        )
        try:
            stems = leaf_stems(phase_dir)
        except (OSError, ValueError) as exc:
            phases = deviations = f"Note: leaf list unavailable ({type(exc).__name__})."
        else:
            phases = list_phases(phase_dir, await run_git(commit_log_args(base_branch)))
            deviations = extract_deviations(plan_dir / "handoffs", stems)
    else:
        summary = PLAN_NOT_MATCHED_NOTE
    refactor = _refactor_text(refactor_records, refactor_handoff_dir)
    return compose_body(
        item,
        summary=summary,
        phases=phases,
        decisions=decisions,
        deviations=deviations,
        refactor=refactor,
        requirements=requirements,
        prework_link=prework_link,
        workspace=workspace,
        plan_dir=plan_dir,
        max_chars=max_chars,
        disclaimer=disclaimer,
    )


# ------------------------------------------------------------ pre-work PR body

PREWORK_TRUNCATED_NOTE = "Note: this description was truncated."
_PREWORK_TAIL = "\n\n" + PREWORK_TRUNCATED_NOTE


def prework_statement(item: str) -> str:
    """First line of the pre-work PR body. It names the item but carries no closing keyword."""
    return f"Code-health preparation for {item}: no feature change. The feature PR follows."


def prework_link_line(ref: str) -> str:
    """The one line of the feature PR body that links the pre-work PR (``ref`` is its URL or ``#<number>``)."""
    return f"Stacked on the pre-work PR: {ref}"


def prework_title(feature_title: str) -> str:
    """``Prework: <feature title>``, capped like every title."""
    return _cap_title(f"Prework: {feature_title}")


def _commit_lines(label: str, commits: Sequence[tuple[str, str]]) -> list[str]:
    return [f"- {label} ({len(commits)}):", *(f"  - {sha} {subject}" for sha, subject in commits)]


def _prework_group_text(records: Sequence[Mapping[str, object]], handoff_dir: Path | None) -> str:
    """One group per usable pre-work record: files, deviations and listed edits; ``""`` when there are none."""
    groups: list[str] = []
    for record in records:
        if not _is_well_formed_record(record):
            continue
        set_name = str(record["set"])
        path = _refactor_handoff_path(handoff_dir, set_name, "prework")
        results = extract_refactor_handoffs([path] if path is not None else [], "prework")
        result = results[0]._asdict() if results else None
        listed: list[str] = []
        if path is not None:
            with contextlib.suppress(OSError, ValueError):
                listed = sorted(parse_listed_edits(path.read_text(encoding="utf-8", errors="replace")))
        files: Any = record["files"]
        groups.append(
            "\n".join([
                f"### {set_name}",
                "",
                f"- Files: {', '.join(files) if files else 'none'}",
                *_refactor_handoff_lines(set_name, result),
                f"- Edits to existing files outside the group: {', '.join(listed) if listed else 'none'}",
            ])
        )
    return "\n\n".join(groups)


def compose_prework_body(
    item: str,
    *,
    files: Sequence[str] = (),
    health_commits: Sequence[tuple[str, str]] = (),
    pattern_commits: Sequence[tuple[str, str]] = (),
    records: Sequence[Mapping[str, object]] = (),
    handoff_dir: Path | None = None,
    workspace: Path,
    plan_dir: Path | None = None,
    home: Path | None = None,
    max_chars: int = MAX_BODY_CHARS,
    disclaimer: bool = True,
) -> str:
    """Pre-work PR body: the statement first, then files processed, commits per tool and the pattern groups.

    Embedded text gets the same redaction and sanitising as the feature PR body, and ``len(result) <= max_chars``
    holds whenever the statement fits (the statement is never truncated). Never raises for missing content.
    With ``disclaimer`` the disclaimer is the very end of the body and its length is reserved from ``max_chars``.
    """
    reserve = _reserve(disclaimer)

    def emb(text: str) -> str:
        return embed(text, workspace, plan_dir, home).strip()

    statement = emb(prework_statement(item))
    parts: list[str] = []
    if files:
        parts.append("## Files processed\n\n" + emb("\n".join(f"- {path}" for path in files)))
    commit_lines = [
        *(_commit_lines("vibe_heal", health_commits) if health_commits else []),
        *(_commit_lines("Pattern agent", pattern_commits) if pattern_commits else []),
    ]
    if commit_lines:
        parts.append("## Commits per tool\n\n" + emb("\n".join(commit_lines)))
    groups = _prework_group_text(records, handoff_dir)
    if groups:
        parts.append("## Pattern groups\n\n" + emb(groups))
    body = "\n\n".join([statement, *parts])
    if len(body) <= max_chars - reserve:
        return _finish(body, disclaimer)
    rest = "\n\n".join(parts)
    budget = max_chars - len(statement) - len(_HEADER_SEP) - len(_PREWORK_TAIL) - reserve
    body = f"{statement}{_HEADER_SEP}{_truncate(rest, budget)}{_PREWORK_TAIL}"
    return _finish(body[: max(max_chars - reserve, len(statement))], disclaimer)


# ---------------------------------------------------------------- pull-request title

MAX_TITLE_CHARS = 256
_TITLE_ELLIPSIS = "..."
_TITLE_LABEL = re.compile(r"(?:Requirements|Brief):\s*", re.IGNORECASE)
_FENCE = re.compile(r"^\s*(?:```|~~~)")


def fallback_title(item: str) -> str:
    """``Sisyphus: <item>``, capped like every title (FR-9, FR-11)."""
    return _cap_title(f"Sisyphus: {item}")


def _cap_title(text: str) -> str:
    if len(text) <= MAX_TITLE_CHARS:
        return text
    return text[: MAX_TITLE_CHARS - len(_TITLE_ELLIPSIS)] + _TITLE_ELLIPSIS


def _first_h1(text: str) -> str | None:
    """Text of the first ``# `` line outside fenced code blocks, or ``None`` (FR-4)."""
    in_fence = False
    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence and line.startswith("# "):
            return line[2:]
    return None


def _title_text(markdown: str | None) -> str | None:
    """First H1 without its ``Requirements:`` / ``Brief:`` label, or ``None`` when absent or empty (FR-5, FR-6)."""
    if markdown is None:
        return None
    heading = _first_h1(markdown)
    if heading is None:
        return None
    cleaned = _TITLE_LABEL.sub("", heading.strip(), count=1).strip()
    return cleaned or None


def clean_title(text: str, workspace: Path, plan_dir: Path | None, home: Path | None = None) -> str:
    """Redact paths, collapse whitespace to single spaces, neutralise mentions (not ``#N``), cap the length."""
    text = " ".join(redact_paths(text, workspace, plan_dir, home).split())
    return _cap_title(_MENTION.sub("@" + ZWSP, text))


def derive_title(brief_path: Path, plan_dir: Path | None, workspace: Path, home: Path | None = None) -> str | None:
    """Descriptive PR title from the requirements H1 (owned plan) else the brief H1; ``None`` when neither yields one.

    The caller uses ``fallback_title`` on ``None`` (FR-1 to FR-3).
    """
    title = None
    if plan_dir is not None and plan_dir_matches_brief(plan_dir, brief_path):
        title = _title_text(read_requirements(plan_dir))
    if title is None:
        try:
            title = _title_text(brief_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            title = None
    if title is None:
        return None
    return clean_title(title, workspace, plan_dir, home) or None
