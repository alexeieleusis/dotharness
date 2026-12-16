import logging

logger = logging.getLogger(__name__)


class FatalGitError(Exception):
    pass


class IdentifiedGitFailure(FatalGitError):
    """A per-PR git failure after which the cleanup succeeded and the tree probes clean.

    Still a ``FatalGitError`` (so ``_process_pr`` keeps propagating it); the PR loop skips the
    PR and continues instead of stopping the cycle.
    """


def record_git_failure(pr_number: int, exc: FatalGitError, failures: list[str]) -> bool:
    """Log and record a per-PR git failure; return True when the PR loop may continue to the next PR.

    The loop continues only for an :class:`IdentifiedGitFailure` (cleanup left a clean tree).
    """
    logger.error("PR #%d skipped: git failure: %s", pr_number, failure_summary(exc), exc_info=True)
    failures.append(f"#{pr_number}: {exc}")
    return isinstance(exc, IdentifiedGitFailure)


def skipped_prs_message(runner: str, failed: list[int]) -> str:
    """The error text a runner raises when PRs were skipped for git failures."""
    return f"{runner} skipped PRs for git failures: " + ", ".join(f"#{n}" for n in failed)


def failure_summary(exc: BaseException) -> str:
    """First line of git's stderr when anything in the cause chain carries one, else the exception text."""
    link: BaseException | None = exc
    for _ in range(10):
        if link is None:
            break
        stderr = getattr(link, "stderr", None)
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        if stderr and stderr.strip():
            return stderr.strip().splitlines()[0]
        link = link.__cause__ or link.__context__
    lines = str(exc).strip().splitlines()
    return lines[0] if lines else repr(exc)
