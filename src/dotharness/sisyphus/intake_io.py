"""Git-boundary adapter of the intake stage: snapshot ``git status`` and guard a body against repository changes."""

# ruff: noqa: TRY003
from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
from collections.abc import AsyncGenerator, Generator, Iterable
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from dotharness.sisyphus.intake_contracts import BoundaryViolation, IntakeGitFailed
from dotharness.sisyphus.intake_rules import _describe_difference


def _git(repo_dir: Path, *args: str, ok_codes: tuple[int, ...] = (0,)) -> bytes:
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo_dir), *args],  # noqa: S607
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise IntakeGitFailed(f"git {' '.join(args)} failed in {repo_dir}: {exc}") from exc
    if proc.returncode not in ok_codes:
        raise IntakeGitFailed(f"git {' '.join(args)} failed in {repo_dir}: exit status {proc.returncode}")
    return proc.stdout


def _content_signature(target: Path, *, ignored: bool) -> str | None:
    """Fingerprint a non-clean path without following symlinks or loading whole files into memory.

    Ignored entries (``.venv/``, caches) are only fingerprinted by size and mtime: hashing them could mean
    gigabytes of IO. Other regular files are hashed in chunks. Symlinks are fingerprinted by their target text.
    """
    try:
        if target.is_symlink():
            return "link:" + os.readlink(target)
        if not target.is_file():
            return None
        if ignored:
            info = target.stat()
            return f"stat:{info.st_size}:{info.st_mtime_ns}"
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                digest.update(chunk)
    except OSError:
        return None  # vanished or unreadable mid-snapshot; the status listing still records the path
    return digest.hexdigest()


def snapshot_git_status(
    repo_dir: Path | str, ignore: Iterable[Path | str] = ()
) -> tuple[bytes, dict[str, str], bytes, bytes]:
    """Snapshot ``git status`` (ignored files included), a content hash of every non-clean file, HEAD and the branch.

    Hashes make a second edit to an already-modified file visible; HEAD and the symbolic ref expose
    commits, resets and branch switches that leave the status unchanged. ``ignore`` lists paths
    (absolute, or relative to ``repo_dir``) to leave out, such as a brief that lives inside the repository.
    """
    repo = Path(repo_dir)
    root = repo.resolve()
    skip = {(p if Path(p).is_absolute() else root / p) for p in map(Path, ignore)}
    skip = {Path(p).resolve() for p in skip}
    raw = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored")
    kept: list[bytes] = []
    hashes: dict[str, str] = {}
    tokens = raw.split(b"\0")
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if len(entry) <= 3:
            continue
        name = entry[3:].decode("utf-8", "surrogateescape")
        # A rename/copy (``R  new\0old\0``) is followed by the origin path, which has no ``XY `` prefix.
        origin: bytes | None = None
        if (b"R" in entry[:2] or b"C" in entry[:2]) and index < len(tokens):
            origin = tokens[index]
            index += 1
        origin_name = origin.decode("utf-8", "surrogateescape") if origin else None
        if (root / name).resolve() in skip or (origin_name and (root / origin_name).resolve() in skip):
            continue
        kept.append(entry)
        if origin is not None:
            kept.append(origin)
        signature = _content_signature(repo / name, ignored=entry.startswith(b"!!"))
        if signature is not None:
            hashes[name] = signature
    head = _git(repo, "rev-parse", "--verify", "-q", "HEAD", ok_codes=(0, 1))  # exit 1: no commits yet
    branch = _git(repo, "symbolic-ref", "-q", "HEAD", ok_codes=(0, 1))  # exit 1: detached HEAD
    return b"\0".join(kept), hashes, head, branch


@contextmanager
def repo_unchanged(repo_dir: Path | str, ignore: Iterable[Path | str] = ()) -> Generator[None]:
    """Fail with :class:`BoundaryViolation` if the git state of ``repo_dir`` differs after the body, even when it raises.

    The message names the added, removed and changed paths (at most ``MAX_LISTED_PATHS``, then a count).
    """
    ignore = tuple(ignore)
    before = snapshot_git_status(repo_dir, ignore)
    try:
        yield
    except (asyncio.CancelledError, KeyboardInterrupt):
        raise  # never convert a cancellation into an ordinary exception
    except BaseException as exc:
        # A failing runner may still have modified the repository: report that instead of the bare error.
        after = snapshot_git_status(repo_dir, ignore)
        if after != before:
            raise BoundaryViolation(_describe_difference(repo_dir, before, after)) from exc
        raise
    after = snapshot_git_status(repo_dir, ignore)
    if after != before:
        raise BoundaryViolation(_describe_difference(repo_dir, before, after))


@asynccontextmanager
async def repo_unchanged_async(repo_dir: Path | str, ignore: Iterable[Path | str] = ()) -> AsyncGenerator[None]:
    """Like :func:`repo_unchanged`, but the git snapshots run in a thread so the event loop is not blocked."""
    ignore = tuple(ignore)
    before = await asyncio.to_thread(snapshot_git_status, repo_dir, ignore)
    try:
        yield
    except (asyncio.CancelledError, KeyboardInterrupt):
        raise  # never convert a cancellation into an ordinary exception
    except BaseException as exc:
        after = await asyncio.to_thread(snapshot_git_status, repo_dir, ignore)
        if after != before:
            raise BoundaryViolation(_describe_difference(repo_dir, before, after)) from exc
        raise
    after = await asyncio.to_thread(snapshot_git_status, repo_dir, ignore)
    if after != before:
        raise BoundaryViolation(_describe_difference(repo_dir, before, after))
