"""Per-leaf allowed lists of files the ``prework`` stage changed: git log reader, parser, expansion, prompt block.

Pure and read-only: one injected git call, no working-tree reads, no per-file git calls.

Public API for wiring: ``read_prework_changes`` (async, git) -> ``parse_prework_log`` (pure) ->
``expand_leaf_scopes`` (pure, with ``plan.read_leaf_scopes``) -> ``render_leaf_scope_block`` (pure).
"""

# ruff: noqa: TRY003

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from dotharness.sisyphus.prework_inputs import GitFn, glob_to_regex
from dotharness.sisyphus.stack import _TEST_DIR_NAMES, classify_paths

_COMMIT_MARK = "\x01"
_LOG_FORMAT = "--format=%x01%H"
BLOCK_HEADING = "Files prework changed that this leaf may also edit"


class PreworkScopeError(RuntimeError):
    """The prework branch history could not be read."""


@dataclass(frozen=True)
class FileChange:
    """One name-status entry. ``status`` is ``A``, ``M``, ``D``, ``T``, ``R`` or ``C``; ``old_path`` only for R/C."""

    status: str
    path: str
    old_path: str | None = None


@dataclass(frozen=True)
class CommitChanges:
    """The changes of one commit, in git order."""

    sha: str
    changes: tuple[FileChange, ...]


def parse_prework_log(text: str) -> tuple[CommitChanges, ...]:
    """Parse ``git log -z --name-status -M --format=%x01%H`` output into per-commit records (git order).

    Commits are delimited by ``\\x01``; inside a commit tokens are NUL separated: the status, then one path (two for
    ``R<score>``/``C<score>``: old then new). ``-z`` keeps non-ASCII names unquoted. Unknown statuses raise
    ``PreworkScopeError``.
    """
    commits: list[CommitChanges] = []
    for chunk in text.split(_COMMIT_MARK)[1:]:
        tokens = chunk.split("\0")
        sha = tokens[0].strip()
        rest = [t for t in (tok.strip("\n") for tok in tokens[1:]) if t]
        changes: list[FileChange] = []
        i = 0
        while i < len(rest):
            status = rest[i]
            kind = status[0]
            if kind in "RC":
                if i + 2 >= len(rest):
                    raise PreworkScopeError(f"truncated {status} entry in git log output")
                changes.append(FileChange(kind, rest[i + 2], rest[i + 1]))
                i += 3
            elif kind in "AMDT" and len(status) == 1 and i + 1 < len(rest):
                changes.append(FileChange(kind, rest[i + 1]))
                i += 2
            else:
                raise PreworkScopeError(f"unexpected token in git log output: {status!r}")
        commits.append(CommitChanges(sha, tuple(changes)))
    return tuple(commits)


async def read_prework_changes(git: GitFn, base: str, branch: str) -> tuple[CommitChanges, ...]:
    """One ``git log --name-status -M --reverse origin/<base>..<branch>`` call, parsed per commit (oldest first).

    A non-zero return code raises ``PreworkScopeError``.
    """
    rng = f"origin/{base}..{branch}"
    res = await git(["log", "-z", "--name-status", "-M", "--reverse", _LOG_FORMAT, rng])
    if res.returncode != 0:
        raise PreworkScopeError(f"git log {rng} failed: {str(res.stderr or res.stdout).strip()[-200:]}")
    return parse_prework_log(str(res.stdout))


def _prework_set(commits: Sequence[CommitChanges]) -> set[str]:
    """Paths live at the branch tip that prework added/modified/renamed-to (D removes, R drops the old path)."""
    live: set[str] = set()
    for commit in commits:
        for ch in commit.changes:
            if ch.status == "D":
                live.discard(ch.path)
            else:
                if ch.status == "R" and ch.old_path is not None:
                    live.discard(ch.old_path)
                live.add(ch.path)
    return live


def _matcher(scope: Sequence[str]) -> Callable[[str], bool]:
    literals = set(scope)
    patterns = [glob_to_regex(e) for e in scope if "*" in e]
    return lambda p: p in literals or any(rx.fullmatch(p) for rx in patterns)


def _derived(commits: Sequence[CommitChanges], in_scope: Callable[[str], bool]) -> set[str]:
    """Paths derived from a Scope path: rename targets (chained) and ``A`` paths of a commit that also modifies,
    renames or deletes a Scope path (split, D-1; a move git reports as ``D`` + ``A`` below the similarity threshold)."""
    owned: set[str] = set()

    def mine(p: str) -> bool:
        return p in owned or in_scope(p)

    for commit in commits:
        touches = any(
            ch.status in ("M", "R", "D") and (mine(ch.path) or (ch.old_path is not None and mine(ch.old_path)))
            for ch in commit.changes
        )
        for ch in commit.changes:
            if (ch.status == "R" and ch.old_path is not None and mine(ch.old_path)) or (ch.status == "A" and touches):
                owned.add(ch.path)
    return owned


def _test_dirs_for(source_dir: PurePosixPath) -> set[PurePosixPath]:
    """Directories whose tests belong to a source in ``source_dir``: itself, its ``tests``/``__tests__`` children and
    its ``tests``/``__tests__`` siblings (names recognised by ``stack.py``)."""
    dirs = {source_dir}
    for name in _TEST_DIR_NAMES:
        dirs.add(source_dir / name)
        if source_dir != PurePosixPath("."):
            dirs.add(source_dir.parent / name)
    return dirs


def _leaf_allowed(
    commits: Sequence[CommitChanges], scope: Sequence[str], sources: set[str], tests: set[str]
) -> tuple[str, ...]:
    """Sorted prework-changed paths one leaf may also edit, given its Scope and the classified live paths."""
    in_scope = _matcher(scope)
    owned = _derived(commits, in_scope)
    base_sources = {p for p in sources if in_scope(p) or p in owned}
    allowed = base_sources | {p for p in tests if in_scope(p) or p in owned}
    dirs: set[PurePosixPath] = set()
    for p in base_sources:
        dirs |= _test_dirs_for(PurePosixPath(p).parent)
    allowed |= {p for p in tests if PurePosixPath(p).parent in dirs}
    return tuple(sorted(allowed))


def expand_leaf_scopes(
    commits: Sequence[CommitChanges], leaf_scopes: Mapping[str, Sequence[str]]
) -> dict[str, tuple[str, ...]]:
    """Per leaf stem, the sorted, de-duplicated prework-changed paths the leaf may also edit.

    A path qualifies by Scope match (literal or ``glob_to_regex`` full match), by derivation from a Scope path
    (rename, or ``A`` in a commit that also modifies/renames/deletes a Scope path), or as a test file beside (or in a
    ``tests``/``__tests__`` sibling of) a qualifying non-test path. Deleted paths never appear; a path may go to several
    leaves. Every leaf stem is a key (``()`` when empty). ``ValueError`` for an absolute or ``..`` path; paths with a
    non-source suffix are dropped.
    """
    classify_paths([p for c in commits for ch in c.changes for p in (ch.path, ch.old_path or ch.path)])
    classified = classify_paths(sorted(_prework_set(commits)))
    sources, tests = set(classified.sources), set(classified.tests)
    return {stem: _leaf_allowed(commits, scope, sources, tests) for stem, scope in leaf_scopes.items()}


def render_leaf_scope_block(allowed: Mapping[str, Sequence[str]]) -> str:
    """One prompt block with a section per leaf that has a non-empty list; ``""`` when every list is empty."""
    sections = []
    for stem, paths in allowed.items():
        if not paths:
            continue
        lines = [
            f"## {BLOCK_HEADING}: {stem}",
            "Edit these files only where the leaf's requirements need it. An edit outside the declared "
            "Scope, outside the test files, and outside this list remains a stop.",
            *(f"- {p}" for p in paths),
        ]
        sections.append("\n".join(lines))
    return "\n\n".join(sections)
