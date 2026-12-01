"""Git churn loader: ``git log --numstat`` text parser and the loader that runs it."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from dotharness.git_utils import GitError, git_toplevel
from dotharness.subprocess_runner import run

MARKER = "==COMMIT=="
_SEP = "\x1f"
_HEADER_PREFIX = MARKER + _SEP
PRETTY_FORMAT = f"--pretty=format:{MARKER}%x1f%H%x1f%ae%x1f%s"
_GIT_TIMEOUT_SECONDS = 120.0


@dataclass(frozen=True)
class FileChange:
    """One path touched by a commit; ``added``/``deleted`` are ``None`` for binary files."""

    path: str
    added: int | None
    deleted: int | None


@dataclass(frozen=True)
class Commit:
    """A commit with the paths it changed, in git's output order."""

    hash: str
    author_email: str
    subject: str
    changes: tuple[FileChange, ...]

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(c.path for c in self.changes)


def _parse_count(text: str) -> int | None:
    return int(text) if text.isdigit() else None


def parse_numstat_log(text: str) -> list[Commit]:
    """Parse output of ``git log --numstat`` with ``PRETTY_FORMAT`` into commits.

    A header line is ``MARKER`` + unit separator + hash, email, subject (the subject is everything
    after the third separator, so it may be empty or contain the marker). Numstat lines are
    ``added<TAB>deleted<TAB>path``; ``-`` counts mark binary files. Other lines are ignored.
    """
    commits: list[Commit] = []
    header: tuple[str, str, str] | None = None
    changes: list[FileChange] = []

    def flush() -> None:
        if header is not None:
            commits.append(Commit(header[0], header[1], header[2], tuple(changes)))

    for line in text.split("\n"):
        if line.startswith(_HEADER_PREFIX):
            flush()
            changes = []
            fields = line[len(_HEADER_PREFIX) :].split(_SEP, 2)
            fields += [""] * (3 - len(fields))
            header = (fields[0], fields[1], fields[2])
            continue
        if header is None or not line:
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        if not (added == "-" or added.isdigit()) or not (deleted == "-" or deleted.isdigit()):
            continue
        changes.append(FileChange(path, _parse_count(added), _parse_count(deleted)))
    flush()
    return commits


async def load_commits(root: str, since: str, *, cwd: Path | None = None) -> list[Commit]:
    """Run one ``git log`` for ``root`` (relative to ``cwd``) and return commits with cwd-relative paths.

    Git reports paths relative to the repo toplevel; they are rewritten relative to ``cwd`` so they
    line up with globbed paths. Paths outside ``cwd`` are dropped. Raises ``GitError`` on failure.
    """
    base = (cwd or Path.cwd()).resolve()
    toplevel = (await git_toplevel(base)).resolve()
    result = await run(
        [
            "git",
            "-C",
            str(base),
            "-c",
            "core.quotepath=off",
            "log",
            "--no-merges",
            "--no-renames",
            f"--since={since}",
            PRETTY_FORMAT,
            "--numstat",
            "--",
            root,
        ],
        timeout=_GIT_TIMEOUT_SECONDS,
    )
    if result.not_found or result.timed_out or result.returncode != 0:
        raise GitError(f"git log failed: {result.stderr.strip()}")  # noqa: TRY003
    return _rebase_commits(parse_numstat_log(result.stdout), base.relative_to(toplevel).as_posix())


def _rebase_commits(commits: list[Commit], prefix: str) -> list[Commit]:
    """Rewrite toplevel-relative paths relative to ``prefix``, dropping paths outside it.

    A ``"."`` prefix (cwd is the toplevel) returns ``commits`` unchanged.
    """
    if prefix == ".":
        return commits
    rebase = _rebase(prefix)
    return [
        Commit(c.hash, c.author_email, c.subject, tuple(ch for ch in map(rebase, c.changes) if ch)) for c in commits
    ]


def _rebase(prefix: str) -> Callable[[FileChange], FileChange | None]:
    base = PurePosixPath(prefix)

    def rebase(change: FileChange) -> FileChange | None:
        try:
            rel = PurePosixPath(change.path).relative_to(base)
        except ValueError:
            return None
        return FileChange(rel.as_posix(), change.added, change.deleted)

    return rebase
