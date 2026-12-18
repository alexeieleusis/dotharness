"""review_requested wiring for the Quint pass: one call site, marker-derived "done", and byte-identical behaviour when
Quint is inactive (G4, G5, FR-8.2..8.4, FR-12.2, NF3, NF5). run_quint_pass itself is covered in test_quint_review.py."""

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dotharness.pr_review import state
from dotharness.pr_review.runners import quint_review, review_requested
from dotharness.pr_review.runners.common import QUINT_REVIEW_MARKER, FatalGitError
from dotharness.pr_review.runners.common.markers import QUINT_INCOMPLETE_MARKER
from dotharness.pr_review.runners.pr_context import PrContext
from dotharness.pr_review.runners.quint_env import QuintAvailability
from dotharness.pr_review.runners.quint_review import QuintPassResult
from tests.pr_review.runners.runner_support import REPO
from tests.pr_review.runners.test_review_requested import _cfg, _full_run_mocks, _pr, _setup_knowledge

_RR = "dotharness.pr_review.runners.review_requested"
_QR = "dotharness.pr_review.runners.quint_review"
_AVAILABLE = QuintAvailability(
    active=True, binary="/bin/quint", skills_dir=Path("/vendor/quint/skills"), java_available=True
)
_UNAVAILABLE = QuintAvailability(active=False, reason="quint binary not found")


def _ctx(host) -> PrContext:
    return PrContext(
        host=host,
        repo=REPO,
        change_request=None,
        vibe_heal_context="",
        pr_description="",
        base_branch="main",
        commit_sha="",
        files=[],
    )


class Quint:
    def __init__(self, *, marked, availability):
        self.marker = AsyncMock(side_effect=lambda host, repo, marker, number, user: number in marked)
        self.check = MagicMock(return_value=availability)
        self.build_backend = MagicMock()
        self.run_pass = AsyncMock()
        self.mocks = None


async def _cycle(tmp_path, *, enabled=True, marked=(), availability=_AVAILABLE, error=None, prs=None):
    _setup_knowledge(tmp_path)
    cfg = _cfg(tmp_path)
    cfg.convention_docs.enabled = False
    cfg.quint.enabled = enabled
    q = Quint(marked=set(marked), availability=availability)

    async def run_pass(quint, backend_for, *_args):
        if error:
            raise error
        backend_for("quint_triage")
        return QuintPassResult("reported", True)

    q.run_pass.side_effect = run_pass
    prs = prs or [_pr(1, url="u", head_reference="feat")]
    with (
        # Every older pass is done, so Quint is the only reason to process a PR.
        _full_run_mocks(prs=prs, skip_pr=True) as mocks,
        patch(f"{_RR}.has_pr_level_pass_comment", q.marker),
        patch(f"{_QR}.check_quint_availability", q.check),
        patch(f"{_QR}.build_backend", q.build_backend),
        patch.object(quint_review, "run_quint_pass", q.run_pass),
    ):
        await review_requested._run_locked(cfg, pr_url=None)
    q.mocks = mocks
    return q


async def test_disabled_reads_and_calls_nothing_for_quint(tmp_xdg, tmp_path):
    q = await _cycle(tmp_path, enabled=False)
    q.marker.assert_not_called()
    q.check.assert_not_called()
    q.build_backend.assert_not_called()
    q.run_pass.assert_not_called()
    q.mocks.fetch_checkout.assert_not_called()
    q.mocks.backend.return_value.run.assert_not_called()


async def test_disabled_passes_done_has_no_quint_lookup(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.convention_docs.enabled = False
    assert cfg.quint.enabled is False
    with (
        patch(f"{_RR}.has_pr_level_pass_comment") as lookup,
        patch(f"{_RR}.has_pass_comment", return_value=True),
        patch(f"{_RR}._should_skip_pr", return_value=True),
    ):
        _, done = await review_requested._passes_done(_pr(1), cfg, MagicMock(), REPO, "bot")
    assert done.quint is True
    assert done.all_done
    lookup.assert_not_called()


def test_all_done_includes_quint_and_defaults_to_done():
    assert review_requested.PrLevelPassesDone(True, True, True).quint is True
    assert not review_requested.PrLevelPassesDone(True, True, True, True, False).all_done


async def test_unmarked_pr_runs_the_pass_once_with_adapter_kwargs(tmp_xdg, tmp_path):
    q = await _cycle(tmp_path)
    q.run_pass.assert_awaited_once()
    args, _ = q.run_pass.call_args
    assert args[0].enabled is True
    assert args[2].pr_number == 1
    assert args[2].changed_files == ["src/foo.py"]
    assert args[2].skills_dir == Path("/vendor/quint/skills")
    assert args[3].binary == "/bin/quint"
    assert args[2].java_available is True
    assert args[2].pr_title == "T"
    assert args[2].base_branch == "main"
    assert args[2].pr_context == "PR #1 quint review"
    assert q.marker.call_args.args[2] == QUINT_REVIEW_MARKER
    q.mocks.fetch_checkout.assert_called_once()
    # backend_for resolves a Quint phase through build_backend, not the review backend.
    assert q.build_backend.call_args.args[1] == "quint_triage"
    q.mocks.backend.return_value.run.assert_not_called()


async def test_marked_pr_is_done_with_no_availability_check_or_checkout(tmp_xdg, tmp_path):
    q = await _cycle(tmp_path, marked={1})
    q.run_pass.assert_not_called()
    q.check.assert_not_called()
    q.mocks.fetch_checkout.assert_not_called()


async def test_unavailable_skips_silently_without_checkout_or_backend(tmp_xdg, tmp_path, caplog):
    prs = [_pr(n, url=f"u{n}", head_reference=f"b{n}") for n in (1, 2)]
    with caplog.at_level(logging.INFO):
        q = await _cycle(tmp_path, availability=_UNAVAILABLE, prs=prs)
    q.check.assert_called_once()  # once per cycle, not per PR
    q.run_pass.assert_not_called()
    q.build_backend.assert_not_called()
    q.mocks.fetch_checkout.assert_not_called()
    assert "quint binary not found" in caplog.text


async def test_exception_is_logged_and_next_pr_still_runs(tmp_xdg, tmp_path, caplog):
    prs = [_pr(n, url=f"u{n}", head_reference=f"b{n}") for n in (1, 2)]
    with caplog.at_level(logging.ERROR):
        q = await _cycle(tmp_path, error=RuntimeError("boom"), prs=prs)
    assert q.run_pass.await_count == 2
    assert "quint review error" in caplog.text


async def test_fatal_git_error_propagates_from_the_call_site(tmp_path):
    cycle = review_requested._QuintCycle(_AVAILABLE, MagicMock(), {})
    with (
        patch(f"{_RR}._change_request", return_value=MagicMock(title="T")),
        patch.object(quint_review, "_run_pass_for_pr", AsyncMock(side_effect=FatalGitError("boom"))),
        pytest.raises(FatalGitError),
    ):
        await review_requested._run_quint_pass(
            1,
            _cfg(tmp_path),
            _ctx(_comments()),
            str(tmp_path),
            {},
            "bot",
            cycle,
        )


async def test_quint_failure_does_not_affect_earlier_passes(tmp_xdg, tmp_path):
    """The call site has its own boundary after the conventions pass: design still ran, the PR is restored."""
    _setup_knowledge(tmp_path)
    cfg = _cfg(tmp_path)
    cfg.convention_docs.enabled = False
    cfg.quint.enabled = True
    with (
        _full_run_mocks(skip_pr=True) as mocks,
        patch(f"{_RR}.has_pr_level_pass_comment", AsyncMock(return_value=False)),
        patch(f"{_QR}.check_quint_availability", return_value=_AVAILABLE),
        patch(f"{_QR}.build_backend"),
        patch(f"{_RR}._run_design_review", AsyncMock()) as design,
        patch.object(quint_review, "run_quint_pass", AsyncMock(side_effect=RuntimeError("x"))),
    ):
        await review_requested._run_locked(cfg, pr_url=None)
    design.assert_awaited_once()
    mocks.restore.assert_called_once()


def _comments(*bodies, author="bot"):
    host = MagicMock()
    host.discussion.comments = AsyncMock(
        return_value=[MagicMock(body=b, author=MagicMock(login=author)) for b in bodies]
    )
    return host


async def test_attempts_are_the_users_non_final_comments_and_nothing_is_stored(tmp_xdg):
    repo = REPO
    mixed = _comments("hello", f"x\n{QUINT_INCOMPLETE_MARKER}", f"done\n{QUINT_REVIEW_MARKER}")
    assert await quint_review.count_incomplete_comments(mixed, repo, 1, "bot") == 1
    assert await quint_review.count_incomplete_comments(_comments("a"), repo, 1, "bot") == 0
    other = _comments(f"x\n{QUINT_INCOMPLETE_MARKER}", author="someone-else")
    assert await quint_review.count_incomplete_comments(other, repo, 1, "bot") == 0


async def test_unreadable_comments_give_no_count():
    host = MagicMock()
    from dotharness.code_host import CodeHostError

    host.discussion.comments = AsyncMock(side_effect=CodeHostError("down"))
    assert await quint_review.count_incomplete_comments(host, REPO, 1, "bot") is None


async def test_call_passes_the_comment_count_as_prior_attempts(tmp_path):
    cycle = review_requested._QuintCycle(_AVAILABLE, MagicMock(), {})
    ctx = _ctx(_comments(f"x\n{QUINT_INCOMPLETE_MARKER}"))
    run = AsyncMock(return_value=QuintPassResult("reported", True))
    with (
        patch(f"{_RR}._change_request", return_value=MagicMock(title="T")),
        patch.object(quint_review, "_run_pass_for_pr", run),
    ):
        await review_requested._run_quint_pass(1, _cfg(tmp_path), ctx, str(tmp_path), {}, "bot", cycle)
    assert run.call_args.args[-1] == 1


async def test_inconclusive_count_falls_back_to_the_state_count(tmp_xdg, tmp_path):
    cycle = review_requested._QuintCycle(_AVAILABLE, MagicMock(), {})
    ctx = _ctx(MagicMock())
    cfg = _cfg(tmp_path)
    state.increment_quint_attempts(cfg.repo_slug, 1)
    seen = {}

    async def fake_run(*args):
        seen["prior"] = args[-1]
        return QuintPassResult("failed", False)

    with (
        patch(f"{_RR}._change_request", return_value=MagicMock(title="T")),
        patch.object(quint_review, "count_incomplete_comments", AsyncMock(return_value=None)),
        patch.object(quint_review, "_run_pass_for_pr", fake_run),
    ):
        await review_requested._run_quint_pass(1, cfg, ctx, str(tmp_path), {}, "bot", cycle)
    assert seen["prior"] == 1


async def test_attempt_is_counted_in_state_when_the_non_final_comment_fails_to_post(tmp_xdg, tmp_path):
    """G2: a lost non-final comment (5xx on the POST) must not reset the count on the next cycle."""
    cycle = review_requested._QuintCycle(_AVAILABLE, MagicMock(), {})
    ctx = _ctx(_comments("nothing relevant"))
    cfg = _cfg(tmp_path)
    seen = []

    async def fake_run(*args):
        seen.append(args[-1])
        return QuintPassResult("failed", False, attempted=True)

    for _ in range(2):
        with (
            patch(f"{_RR}._change_request", return_value=MagicMock(title="T")),
            patch.object(quint_review, "_run_pass_for_pr", fake_run),
        ):
            await review_requested._run_quint_pass(1, cfg, ctx, str(tmp_path), {}, "bot", cycle)
    assert seen == [0, 1]


async def test_non_final_comment_does_not_count_as_done(tmp_xdg, tmp_path):
    """The done lookup matches QUINT_REVIEW_MARKER by substring, which the non-final marker must not contain."""
    assert QUINT_REVIEW_MARKER not in f"x\n{QUINT_INCOMPLETE_MARKER}"
