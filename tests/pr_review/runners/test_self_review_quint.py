"""self_review wiring for the Quint pass: the call site, the quint_reviewed_prs marker, and byte-identical behaviour
when Quint is inactive (A4a-G1..G4, NF3, NF5). run_quint_pass itself is covered in test_quint_review.py."""

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dotharness.pr_review import state
from dotharness.pr_review.runners import quint_review, self_review
from dotharness.pr_review.runners.quint_env import QuintAvailability
from dotharness.pr_review.runners.quint_review import QuintPassResult
from tests.pr_review.runners.runner_support import make_change_request, make_scaffold
from tests.pr_review.runners.test_self_review import _cfg, _setup_knowledge

_SR = "dotharness.pr_review.runners.self_review"
_QR = "dotharness.pr_review.runners.quint_review"
_SLUG = "acme-frontend"
_AVAILABLE = QuintAvailability(
    active=True, binary="/bin/quint", skills_dir=Path("/vendor/quint/skills"), java_available=True
)
_UNAVAILABLE = QuintAvailability(active=False, reason="quint binary not found")


@pytest.fixture(autouse=True)
def _no_reviewer_lookup():
    with patch("dotharness.pr_review.runners.common.was_review_requested", return_value=False):
        yield


def _done_state(number, **extra):
    """Every non-Quint pass finished for PR ``number``, as a file written before the Quint key existed."""
    data = {
        "version": 1,
        "reviewed_prs": [number],
        "partial_reviews": {},
        "design_reviewed_prs": [number],
        "traceability_reviewed_prs": [number],
        "regret_reviewed_prs": [number],
        "conventions_reviewed_prs": [],
        **extra,
    }
    path = state._state_path(_SLUG, state.SELF_REVIEW_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


class Cycle:
    def __init__(self):
        self.run_pass = AsyncMock()
        self.check = MagicMock()
        self.build_backend = MagicMock()
        self.checkout = AsyncMock()
        self.backend = None


async def _cycle(tmp_path, number, *, enabled=True, availability=_AVAILABLE, result=None, error=None, prs=None):
    _setup_knowledge(tmp_path)
    cfg = _cfg(tmp_path)
    cfg.quint.enabled = enabled
    c = Cycle()
    c.check.return_value = availability
    outcome = result or QuintPassResult("reported", True)

    async def run_pass(quint, backend_for, *_args):
        if error:
            raise error
        backend_for("quint_triage")
        return outcome

    c.run_pass.side_effect = run_pass
    prs = prs or [number]
    with (
        patch(f"{_SR}.open_host", return_value=make_scaffold()),
        patch(f"{_SR}.host_current_user", return_value="alice"),
        patch(f"{_SR}._list_my_prs", return_value=[make_change_request(n, url="u", head_reference="b") for n in prs]),
        patch(f"{_SR}.check_review_summary_comment_status", return_value=True),
        patch(f"{_SR}.git_detach_and_record", return_value="sha"),
        patch(f"{_SR}.git_fetch_and_checkout", c.checkout),
        patch(f"{_SR}.git_restore"),
        patch(f"{_SR}.get_vibe_heal_context", return_value=None),
        patch(f"{_SR}.get_pr_description", return_value=None),
        patch(f"{_SR}.get_pr_base_branch", return_value="main"),
        patch(f"{_SR}.get_pr_head_sha", return_value="abc123"),
        patch(f"{_SR}.get_change_request", return_value=make_change_request(number)),
        patch(f"{_SR}.get_changed_files", return_value=["a.py"]),
        patch(f"{_SR}.Backend") as backend,
        patch(f"{_QR}.check_quint_availability", c.check),
        patch(f"{_QR}.build_backend", c.build_backend),
        patch.object(quint_review, "run_quint_pass", c.run_pass),
    ):
        await self_review._run_locked(cfg)
    c.backend = backend
    return c


async def test_quint_only_outstanding_pr_runs_pass_and_is_marked(tmp_xdg, tmp_path):
    _done_state(80)
    c = await _cycle(tmp_path, 80)
    c.run_pass.assert_awaited_once()
    args, _ = c.run_pass.call_args
    assert args[0].enabled is True
    assert args[2].pr_number == 80
    assert args[2].changed_files == ["a.py"]
    assert args[2].skills_dir == Path("/vendor/quint/skills")
    assert args[3].binary == "/bin/quint"
    assert args[2].java_available is True
    assert args[2].pr_title == "T"
    assert args[2].base_branch == "main"
    assert args[2].pr_context == "PR #80 quint review"
    assert state.get_quint_reviewed_prs(_SLUG) == {80}
    # The backend factory handed over resolves phases through build_backend, never the self_review backend.
    assert c.build_backend.call_args.args[1] == "quint_triage"


async def test_quint_pass_not_rerun_once_marked(tmp_xdg, tmp_path):
    _done_state(81, quint_reviewed_prs=[81])
    c = await _cycle(tmp_path, 81)
    c.run_pass.assert_not_called()
    c.check.assert_not_called()
    c.checkout.assert_not_called()


@pytest.mark.parametrize(
    "result", [QuintPassResult("failed", False, "boom"), QuintPassResult("unfinished", False, "slow")]
)
async def test_unmarked_result_leaves_pr_for_next_cycle(tmp_xdg, tmp_path, result):
    _done_state(82)
    c = await _cycle(tmp_path, 82, result=result)
    c.run_pass.assert_awaited_once()
    assert 82 not in state.get_quint_reviewed_prs(_SLUG)


async def test_exception_in_pass_is_logged_and_not_marked(tmp_xdg, tmp_path, caplog):
    _done_state(83)
    with caplog.at_level(logging.ERROR):
        await _cycle(tmp_path, 83, error=RuntimeError("boom"))
    assert 83 not in state.get_quint_reviewed_prs(_SLUG)
    assert "quint review error" in caplog.text


async def test_unavailable_skips_silently_without_state_change(tmp_xdg, tmp_path, caplog):
    path = _done_state(84)
    before = path.read_bytes()
    with caplog.at_level(logging.INFO):
        c = await _cycle(tmp_path, 84, availability=_UNAVAILABLE)
    c.run_pass.assert_not_called()
    c.build_backend.assert_not_called()
    c.checkout.assert_not_called()
    assert path.read_bytes() == before
    assert caplog.text.count("quint pilot:") == 1
    assert "skipped-unavailable" in caplog.text
    assert "quint binary not found" in caplog.text


async def test_availability_checked_once_per_cycle_for_many_prs(tmp_xdg, tmp_path):
    _done_state(85)
    c = await _cycle(tmp_path, 85, prs=[85, 86])
    c.check.assert_called_once()


async def test_nothing_outstanding_skips_availability_check(tmp_xdg, tmp_path):
    _done_state(87, quint_reviewed_prs=[87])
    c = await _cycle(tmp_path, 87)
    c.check.assert_not_called()


@pytest.mark.parametrize("enabled", [False, None])
async def test_inactive_is_byte_identical_and_touches_nothing_quint(tmp_xdg, tmp_path, enabled):
    # PR 89 is not in reviewed_prs but its summary comment exists, so the cycle writes other state
    # (reviewed_prs) through write_self_review_state: the file is rewritten whole.
    path = _done_state(89, reviewed_prs=[])
    expected = json.loads(path.read_text())
    expected["reviewed_prs"] = [89]
    if enabled is None:
        # No [quint] section at all: the untouched default config.
        c = await _cycle(tmp_path, 89, enabled=False)
    else:
        c = await _cycle(tmp_path, 89, enabled=enabled)
    assert path.read_bytes() == json.dumps(expected).encode()
    assert "quint_reviewed_prs" not in path.read_text()
    c.check.assert_not_called()
    c.build_backend.assert_not_called()
    c.run_pass.assert_not_called()
    c.backend.assert_called_once()  # only self_review's own backend, built as before
    c.checkout.assert_not_called()


async def test_active_cycle_writes_key_only_for_marked_pr(tmp_xdg, tmp_path):
    path = _done_state(90)
    await _cycle(tmp_path, 90, result=QuintPassResult("failed", False, "x"))
    assert "quint_reviewed_prs" not in path.read_text()
    await _cycle(tmp_path, 90)
    assert json.loads(path.read_text())["quint_reviewed_prs"] == [90]


async def test_first_failed_run_is_counted_and_not_marked(tmp_xdg, tmp_path):
    path = _done_state(91)
    c = await _cycle(tmp_path, 91, result=QuintPassResult("incomplete", False, "slow", attempted=True))
    assert c.run_pass.call_args.args[2].prior_attempts == 0
    assert json.loads(path.read_text())["quint_attempts"] == {"91": 1}
    assert 91 not in state.get_quint_reviewed_prs(_SLUG)


async def test_second_run_gets_the_count_and_the_final_result_marks(tmp_xdg, tmp_path):
    _done_state(92, quint_attempts={"92": 1})
    c = await _cycle(tmp_path, 92, result=QuintPassResult("failed", True, "x"))
    assert c.run_pass.call_args.args[2].prior_attempts == 1
    assert state.get_quint_reviewed_prs(_SLUG) == {92}
    assert state.get_quint_attempts(_SLUG, 92) == 1  # a marked run is not counted again


async def test_unmarked_uncounted_failure_writes_no_attempts(tmp_xdg, tmp_path):
    path = _done_state(93)
    await _cycle(tmp_path, 93, result=QuintPassResult("failed", False, "x"))
    assert "quint_attempts" not in path.read_text()


async def test_inactive_never_reads_or_writes_attempts(tmp_xdg, tmp_path):
    path = _done_state(94, reviewed_prs=[])
    with patch.object(state, "get_quint_attempts") as get, patch.object(state, "increment_quint_attempts") as inc:
        await _cycle(tmp_path, 94, enabled=False)
    get.assert_not_called()
    inc.assert_not_called()
    assert "quint_attempts" not in path.read_text()


async def _prior_with_comments(tmp_path, number, comments):
    patcher = patch.object(quint_review, "count_incomplete_comments", comments)
    with patcher:
        c = await _cycle(tmp_path, number, result=QuintPassResult("incomplete", False, "slow", attempted=True))
    return c.run_pass.call_args.args[2].prior_attempts


async def test_prior_attempts_is_max_of_state_and_comments(tmp_xdg, tmp_path):
    _done_state(95, quint_attempts={"95": 0})
    assert await _prior_with_comments(tmp_path, 95, AsyncMock(return_value=1)) == 1


async def test_prior_attempts_state_wins_when_larger(tmp_xdg, tmp_path):
    _done_state(96, quint_attempts={"96": 1})
    assert await _prior_with_comments(tmp_path, 96, AsyncMock(return_value=0)) == 1


@pytest.mark.parametrize("comments", [AsyncMock(return_value=None), AsyncMock(side_effect=RuntimeError("boom"))])
async def test_comment_fetch_failure_falls_back_to_state(tmp_xdg, tmp_path, caplog, comments):
    _done_state(97, quint_attempts={"97": 1})
    with caplog.at_level(logging.WARNING):
        assert await _prior_with_comments(tmp_path, 97, comments) == 1
    assert "could not count quint comments" in caplog.text


async def test_inactive_does_not_fetch_comments(tmp_xdg, tmp_path):
    _done_state(98, reviewed_prs=[])
    with patch.object(quint_review, "count_incomplete_comments", AsyncMock()) as count:
        await _cycle(tmp_path, 98, enabled=False)
    count.assert_not_called()
