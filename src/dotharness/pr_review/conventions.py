"""Convention-doc discovery and reduction for PR review prompts.

Reads the convention docs as they exist on the base branch (git tree walking, symlink resolution, markdown link
parsing), fits them to a character cap and renders them for a prompt."""

import asyncio
import os
import re
import subprocess
from collections.abc import Sequence
from typing import Literal, NamedTuple
from urllib.parse import unquote

from dotharness.pr_review.runners.common import TIMEOUT_GIT, run_cmd

ConventionCategory = Literal["agents", "linked", "fallback", "extra"]

_FALLBACK_CONVENTION_FILES = ("CLAUDE.md", "CONTRIBUTING.md", "docs/CONTRIBUTING.md", "docs/contributing.md")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(\s*(<[^>]*>|[^)\s]+)[^)]*\)")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
_MAX_SYMLINK_HOPS = 20


class ConventionDoc(NamedTuple):
    """One convention document: repo-relative POSIX ``path``, base-branch ``text``, and its source ``category``."""

    path: str
    text: str
    category: ConventionCategory


async def _git_out(args: list[str], cwd: str, env: dict) -> str | None:
    """Stdout of a git call, or None on any failure (never raises)."""
    try:
        async with asyncio.timeout(TIMEOUT_GIT):
            result = await run_cmd(["git", *args], cwd=cwd, env=env, check=False)
    except (subprocess.TimeoutExpired, OSError, TimeoutError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace")


async def _resolve_base_ref(base_branch: str, cwd: str, env: dict) -> str | None:
    for ref in (f"origin/{base_branch}", base_branch):
        if await _git_out(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd, env) is not None:
            return ref
    return None


async def base_ref_resolves(cwd: str, base_branch: str) -> bool:
    """True when ``base_branch`` (or ``origin/<base_branch>``) resolves to a commit in the local clone."""
    return await _resolve_base_ref(base_branch, cwd, os.environ.copy()) is not None


async def _tree_entry(ref: str, path: str, cwd: str, env: dict) -> tuple[str, str, str] | None:
    """(mode, type, sha) of ``path`` in the tree of ``ref``, or None when absent."""
    out = await _git_out(["ls-tree", "-z", ref, "--", path], cwd, env)
    if not out:
        return None
    meta, _, _name = out.split("\0", 1)[0].partition("\t")
    parts = meta.split()
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def _path_components(path: str) -> list[str]:
    """Components of ``path`` without empty and ``.`` segments."""
    return [comp for comp in path.split("/") if comp not in ("", ".")]


async def _expand_symlink(sha: str, rest: list[str], hops: int, cwd: str, env: dict) -> list[str]:
    """Pending components after replacing a symlink (blob ``sha``) with its target, ``rest`` following it.

    Returns ``[]`` (nothing left to resolve) when the hop limit is exceeded or the target is empty or absolute."""
    target = await _git_out(["cat-file", "blob", sha], cwd, env) if hops <= _MAX_SYMLINK_HOPS else None
    if not target or target.startswith("/"):
        return []
    return [*_path_components(target.strip()), *rest]


async def _resolve_blob(ref: str, path: str, cwd: str, env: dict) -> tuple[str, str] | None:
    """Resolve ``path`` inside the tree of ``ref`` (following symlinks stored in that tree).

    Returns ``(normalised repo-relative path, blob sha)`` of a regular file, or None when the path is missing,
    not a file, or escapes the repo root at any point."""
    pending = _path_components(path)
    resolved: list[str] = []
    hops = 0
    while pending:
        comp = pending.pop(0)
        if comp == "..":
            if not resolved:
                return None
            resolved.pop()
            continue
        candidate = "/".join([*resolved, comp])
        entry = await _tree_entry(ref, candidate, cwd, env)
        if entry is None:
            return None
        mode, kind, sha = entry
        if mode == "120000":
            hops += 1
            pending = await _expand_symlink(sha, pending, hops, cwd, env)
            continue
        if kind == "tree":
            resolved.append(comp)
            continue
        return (candidate, sha) if kind == "blob" and not pending else None
    return None


def _markdown_link_paths(text: str) -> list[str]:
    """Relative link targets in ``text`` in order of first appearance; URLs, anchors and absolute paths dropped."""
    paths: list[str] = []
    for match in _MD_LINK_RE.finditer(text):
        target = match.group(1).strip("<>").split("#", 1)[0].split("?", 1)[0]
        if not target or target.startswith(("/", "//")) or _URL_SCHEME_RE.match(target):
            continue
        paths.append(unquote(target))
    return paths


async def _read_convention_doc(
    ref: str, path: str, category: ConventionCategory, cwd: str, env: dict, seen: set[str]
) -> ConventionDoc | None:
    """Read one not-yet-seen regular file from the tree of ``ref``; None when skipped. Records it in ``seen``."""
    blob = None if not path or path.startswith("/") else await _resolve_blob(ref, path, cwd, env)
    if blob is None or blob[0] in seen:
        return None
    text = await _git_out(["cat-file", "blob", blob[1]], cwd, env)
    if text is None:
        return None
    seen.add(blob[0])
    return ConventionDoc(blob[0], text, category)


async def discover_convention_docs(cwd: str, base_branch: str, extra_paths: Sequence[str] = ()) -> list[ConventionDoc]:
    """Convention docs as they exist on the base branch (never the working tree or PR head).

    Order: root ``AGENTS.md`` (``agents``), then links it contains one level deep (``linked``); without
    ``AGENTS.md`` the first existing fallback file (``fallback``); then ``extra_paths`` (``extra``). Paths that
    resolve outside the repo, missing files and git failures are skipped silently. Nothing found returns ``[]``."""
    env = os.environ.copy()
    ref = await _resolve_base_ref(base_branch, cwd, env)
    if ref is None:
        return []
    docs: list[ConventionDoc] = []
    seen: set[str] = set()

    async def read(path: str, category: ConventionCategory) -> ConventionDoc | None:
        doc = await _read_convention_doc(ref, path, category, cwd, env, seen)
        if doc is not None:
            docs.append(doc)
        return doc

    agents = await read("AGENTS.md", "agents")
    if agents is not None:
        for link in _markdown_link_paths(agents.text):
            await read(link, "linked")
    else:
        for name in _FALLBACK_CONVENTION_FILES:
            if await read(name, "fallback") is not None:
                break
    for extra in extra_paths:
        await read(extra.strip(), "extra")
    return docs


_MD_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+\S")
_MD_FENCE_RE = re.compile(r"^[ \t]{0,3}(```|~~~)")
_CONVENTION_DROP_ORDER: tuple[ConventionCategory, ...] = ("extra", "fallback", "linked")


def _heading_levels(lines: Sequence[str]) -> list[int | None]:
    """Heading level per line, None for body lines; lines inside code fences are never headings."""
    levels: list[int | None] = []
    fence: str | None = None
    for line in lines:
        fence_match = _MD_FENCE_RE.match(line)
        if fence_match:
            fence = None if fence == fence_match.group(1) else (fence or fence_match.group(1))
            levels.append(None)
            continue
        heading = None if fence else _MD_HEADING_RE.match(line)
        levels.append(len(heading.group(1)) if heading else None)
    return levels


def _section_spans(levels: Sequence[int | None]) -> list[tuple[int, int]]:
    """Section spans as (start, end), end exclusive; the preamble is span (0, first heading).

    A section's span is its own body only: heading to the next heading of any level, subsections excluded."""
    count = len(levels)
    heading_idx = [i for i, level in enumerate(levels) if level is not None]
    spans: list[tuple[int, int]] = []
    if heading_idx and heading_idx[0] > 0:
        spans.append((0, heading_idx[0]))
    elif not heading_idx:
        spans.append((0, count))
    ends = [*heading_idx[1:], count]
    spans.extend(zip(heading_idx, ends, strict=False))
    return spans


def _reduce_to_touched_sections(text: str, touched: Sequence[str]) -> str:
    """The heading lines of ``text`` (so every matched section keeps its ancestor headings) plus the own body of
    every section containing a non-empty ``touched`` string; subsections are kept only if they match themselves.
    Lines inside code fences are never headings. Only removes text."""
    lines = text.splitlines(keepends=True)
    levels = _heading_levels(lines)
    needles = [t for t in touched if t]
    keep = [level is not None for level in levels]
    for start, end in _section_spans(levels):
        if any(n in "".join(lines[start:end]) for n in needles):
            keep[start:end] = [True] * (end - start)
    return "".join(line for line, k in zip(lines, keep, strict=True) if k)


def _total_chars(docs: Sequence[ConventionDoc]) -> int:
    return sum(len(d.text) for d in docs)


def _drop_convention_docs(result: list[ConventionDoc], cap: int) -> None:
    """Drop non-``agents`` docs in place (``_CONVENTION_DROP_ORDER``, last first) until the total fits ``cap``."""
    for category in _CONVENTION_DROP_ORDER:
        for i in reversed(range(len(result))):
            if cap > 0 and _total_chars(result) <= cap:  # cap 0 drops every non-agents doc, even empty ones
                return
            if result[i].category == category:
                del result[i]


def _truncate_convention_docs(result: list[ConventionDoc], cap: int) -> None:
    """Hard-truncate docs in place, last first, until the total fits ``cap``."""
    for i in reversed(range(len(result))):
        excess = _total_chars(result) - cap
        if excess <= 0:
            break
        doc = result[i]
        result[i] = doc._replace(text=doc.text[: max(0, len(doc.text) - excess)])


def reduce_conventions(docs: Sequence[ConventionDoc], cap: int, touched: Sequence[str]) -> list[ConventionDoc]:
    """Fit ``docs`` into ``cap`` total characters; pure, input order kept, inputs never mutated.

    Under or at the cap the docs are returned unchanged. Otherwise: (1) each doc longer than ``cap`` is cut to its
    heading lines plus the sections matching ``touched``; (2) while still over, whole docs are dropped, ``extra``
    then ``fallback`` then ``linked``, last in input order first; (3) ``agents`` docs are never dropped, only
    hard-truncated (last first) once nothing else remains. Raises ``ValueError`` for a negative ``cap``."""
    if cap < 0:
        msg = f"cap must be >= 0, got {cap}"
        raise ValueError(msg)
    result = list(docs)
    if _total_chars(result) <= cap:
        return result
    if cap > 0:  # a zero cap leaves no room for any section: go straight to dropping
        result = [
            d._replace(text=_reduce_to_touched_sections(d.text, touched)) if len(d.text) > cap else d for d in result
        ]
    _drop_convention_docs(result, cap)
    _truncate_convention_docs(result, cap)
    return result


def render_convention_docs(docs: Sequence[ConventionDoc]) -> str:
    """Render docs as one ``### <path>`` section each, joined by blank lines (the shared prompt format)."""
    return "\n\n".join(f"### {doc.path}\n\n{doc.text}" for doc in docs)


async def load_convention_text(
    cwd: str, base_ref: str, extra_paths: Sequence[str], cap: int, touched: Sequence[str]
) -> str | None:
    """Discover the base ref's convention docs, fit them to ``cap`` and render them for a prompt.

    Returns ``None`` when nothing is left (no doc found, or every doc dropped), so each caller keeps its own
    policy for that case."""
    docs = reduce_conventions(await discover_convention_docs(cwd, base_ref, extra_paths), cap, touched)
    return render_convention_docs(docs) if docs else None
