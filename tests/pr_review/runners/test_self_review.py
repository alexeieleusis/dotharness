import contextlib
import subprocess
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from dotharness.code_host import Capability, CodeHostError, CodeHostTimeoutError, UnsupportedCapabilityError, User
from dotharness.code_host.testing import InMemoryCodeHost
from dotharness.pr_review import state
from dotharness.pr_review.runners import self_review
from dotharness.pr_review.runners.common import REGRET_REVIEW_MARKER, LinkedTicket
from dotharness.pr_review.runners.regret_review import IntroducingHunk, RegretCandidate
from tests.pr_review.runners.runner_support import REPO, make_change_request, make_scaffold


@pytest.fixture(autouse=True)
def _default_not_previously_requested():
    """self_review.py now wraps every PR it processes in common.preserve_reviewer_request
    (assigned-but-not-authored PRs can have the user as a requested reviewer, even
    though GitHub disallows that for a PR's own author), which calls
    was_review_requested — a real `gh pr view` call — on every _run_locked/
    _process_single_pr invocation. Default it to False so tests that don't care about
    reviewer preservation don't hit the network; the tests that do care override this
    within their own `with patch(...)` block."""
    with patch("dotharness.pr_review.runners.common.reviewers.was_review_requested", return_value=False):
        yield


def _cfg(tmp_path):
    from dotharness.pr_review.config import HarnessConfig, HarnessSection, RepoConfig, VibehealConfig

    cfg = HarnessConfig(
        harness=HarnessSection(
            "opencode", "echo tok", knowledge_dir=tmp_path / "k", path_prepend=[], env={}, backend_timeout_seconds=10
        ),
        repo=RepoConfig("acme/frontend", tmp_path),
        vibe_heal=VibehealConfig(),
    )
    # The convention pass is on by default; only the tests for it opt in, so the older tests keep their meaning.
    cfg.convention_docs.enabled = False
    return cfg


def _setup_knowledge(tmp_path, content="instructions"):
    kdir = tmp_path / "k" / "pr-review"
    kdir.mkdir(parents=True, exist_ok=True)
    (kdir / "review-file.md").write_text(content)
    (kdir / "review-summary.md").write_text(content)
    (kdir / "review-design.md").write_text(content)
    (kdir / "review-traceability.md").write_text(content)
    (kdir / "review-regret.md").write_text(content)
    (kdir / "review-test-layers.md").write_text(content)
    (kdir / "review-conventions.md").write_text(content)


async def test_skips_already_reviewed_pr(tmp_xdg, tmp_path):
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [5])
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # design_reviewed_prs is empty, so the design pass still runs even though
        # files/summary are already reviewed — has_design_review_comment must actually
        # be reached (and the context-gathering mocks below let it get there) for this
        # test to prove the backend is skipped for the right reason.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(5, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    assert 5 in state.get_design_reviewed_prs("acme-frontend")


async def test_backup_check_marks_reviewed_without_running(tmp_xdg, tmp_path):
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [])
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # design_reviewed_prs is empty, so the design pass still runs even though
        # files/summary are already reviewed — has_design_review_comment must actually
        # be reached (and the context-gathering mocks below let it get there) for this
        # test to prove the backend is skipped for the right reason.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(3, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.check_review_summary_comment_status", return_value=True),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    assert 3 in state.read_self_review_state("acme-frontend")["reviewed_prs"]
    assert 3 in state.get_design_reviewed_prs("acme-frontend")


async def test_updates_state_on_success(tmp_xdg, tmp_path):
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch(
            "dotharness.pr_review.runners.self_review.check_review_summary_comment_status", side_effect=[False, True]
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    assert 7 in state.read_self_review_state("acme-frontend")["reviewed_prs"]


async def test_does_not_update_state_when_summary_comment_missing(tmp_xdg, tmp_path):
    """Backend exits 0 for every call, but no summary comment is found on GitHub afterward —
    the PR must not be marked reviewed so the summary gets retried on the next run."""
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(15, url="u", head_reference="b")],
        ),
        # first call: _should_skip_pr's up-front check (not already reviewed);
        # second call: _run_summary's post-backend verification (comment missing)
        patch(
            "dotharness.pr_review.runners.self_review.check_review_summary_comment_status", side_effect=[False, False]
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    assert 15 not in state.read_self_review_state("acme-frontend")["reviewed_prs"]
    assert state.get_partial_reviewed_files("acme-frontend", 15) == ["src/foo.py"]


async def test_does_not_update_state_on_failure(tmp_xdg, tmp_path):
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(9, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.check_review_summary_comment_status", return_value=False),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=1)
        await self_review._run_locked(cfg)
    assert 9 not in state.read_self_review_state("acme-frontend")["reviewed_prs"]


async def test_backend_called_once_per_file_plus_summary(tmp_xdg, tmp_path):
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "a.py").write_text("a = 1\n")
    (tmp_path / "src" / "b.py").write_text("b = 2\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(11, url="u", head_reference="feat")],
        ),
        patch(
            "dotharness.pr_review.runners.self_review.check_review_summary_comment_status", side_effect=[False, True]
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/a.py", "src/b.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review.run(cfg)
    # 2 files + 1 summary = 3 backend calls
    assert mock_be.return_value.run.call_count == 3
    assert 11 in state.read_self_review_state("acme-frontend")["reviewed_prs"]


async def test_does_not_update_state_when_file_call_fails(tmp_xdg, tmp_path):
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "a.py").write_text("a = 1\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(13, url="u", head_reference="feat")],
        ),
        patch("dotharness.pr_review.runners.self_review.check_review_summary_comment_status", return_value=False),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/a.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=1)
        await self_review.run(cfg)
    assert 13 not in state.read_self_review_state("acme-frontend")["reviewed_prs"]


async def test_vibe_heal_context_included_in_prompts(tmp_xdg, tmp_path):
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.check_review_summary_comment_status", return_value=False),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.get_vibe_heal_context", return_value="sonar findings"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    # backend.run(prompt, cwd=wdir) — prompt is first positional arg
    prompts = [c.args[0] for c in mock_be.return_value.run.call_args_list]
    assert all("## Static Analysis" in p for p in prompts)
    assert all("sonar findings" in p for p in prompts)


async def test_vibe_heal_context_absent_when_empty(tmp_xdg, tmp_path):
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.check_review_summary_comment_status", return_value=False),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.get_vibe_heal_context", return_value=""),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    prompts = [c.args[0] for c in mock_be.return_value.run.call_args_list]
    assert all("## Static Analysis" not in p for p in prompts)


async def test_git_restore_called_on_context_gathering_exception(tmp_xdg, tmp_path):
    """When a context-gathering call raises, git_restore still runs in finally."""
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(20, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.check_review_summary_comment_status", return_value=False),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore") as mock_restore,
        patch(
            "dotharness.pr_review.runners.self_review.get_pr_base_branch", side_effect=RuntimeError("network failure")
        ),
        patch("dotharness.pr_review.runners.self_review.Backend"),
    ):
        await self_review._run_locked(cfg)
    mock_restore.assert_called_once_with("sha", "b", str(tmp_path), mock_restore.call_args[0][3])
    assert 20 not in state.read_self_review_state("acme-frontend")["reviewed_prs"]


async def test_timeout_expired_does_not_mark_reviewed(tmp_xdg, tmp_path):
    """When backend.run raises TimeoutExpired, the PR is not marked reviewed and no crash propagates."""
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(21, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.check_review_summary_comment_status", return_value=False),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.side_effect = subprocess.TimeoutExpired("cmd", 10)
        await self_review._run_locked(cfg)
    assert 21 not in state.read_self_review_state("acme-frontend")["reviewed_prs"]


async def test_inconclusive_comment_check_skips_cycle_without_marking_reviewed(tmp_xdg, tmp_path):
    """When the GitHub API check itself fails (rate limit, transient 5xx), the up-front
    check can't confirm anything either way — the PR must be left alone this cycle rather
    than processed (risking a duplicate post) or marked reviewed (risking a false positive)."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [])
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # design_reviewed_prs is empty, so the design pass still runs even though
        # files/summary status is inconclusive — has_design_review_comment must
        # actually be reached (and the context-gathering mocks below let it get there)
        # for this test to prove the backend is skipped for the right reason.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(30, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.check_review_summary_comment_status", return_value=None),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    assert 30 not in state.read_self_review_state("acme-frontend")["reviewed_prs"]
    assert 30 in state.get_design_reviewed_prs("acme-frontend")


async def test_prunes_stale_entries_for_closed_prs(tmp_xdg, tmp_path):
    """A PR that's no longer in the open-PR list gets its reviewed_prs/partial_reviews
    entries dropped, even though it's not reprocessed this cycle."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [5, 40])
    state.set_partial_reviewed_files("acme-frontend", 40, ["stale.py"])
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # design_reviewed_prs is empty, so the design pass still runs for the
        # surviving PR even though files/summary are already reviewed —
        # has_design_review_comment must actually be reached (and the
        # context-gathering mocks below let it get there) for this test to prove
        # the backend is skipped for the right reason.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(5, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    result = state.read_self_review_state("acme-frontend")
    assert result["reviewed_prs"] == [5]
    assert result["partial_reviews"] == {}
    assert 5 in state.get_design_reviewed_prs("acme-frontend")


async def test_failed_pr_fetch_skips_cycle_without_touching_state(tmp_xdg, tmp_path):
    """When _list_my_prs can't confirm the open-PR set (gh failure or malformed JSON), the
    cycle must skip entirely rather than pruning against a possibly-wrong empty set."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [5])
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review._list_my_prs", return_value=None),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    assert state.read_self_review_state("acme-frontend")["reviewed_prs"] == [5]


async def test_list_my_prs_returns_none_on_request_failure():
    host = InMemoryCodeHost(repository="acme/frontend", user="alice")
    host.fail_next("ChangeRequests.list", CodeHostError("boom"))
    assert (await self_review._list_my_prs(host.code_host(), REPO, "alice")) is None


async def test_list_my_prs_returns_none_on_timeout():
    host = InMemoryCodeHost(repository="acme/frontend", user="alice")
    host.fail_next("ChangeRequests.list", CodeHostTimeoutError("slow", write=False))
    assert (await self_review._list_my_prs(host.code_host(), REPO, "alice")) is None


async def test_list_my_prs_reads_authored_open_prs_from_the_host():
    host = InMemoryCodeHost(repository="acme/frontend", user="alice")
    host.add_change_request(REPO, head_reference="a", number=2, author="alice")
    host.add_change_request(REPO, head_reference="b", number=1, author="alice")
    host.add_change_request(REPO, head_reference="c", number=3, author="bob")
    prs = await self_review._list_my_prs(host.code_host(), REPO, "alice")
    assert prs is not None
    assert [(p.number, p.head_reference) for p in prs] == [(1, "b"), (2, "a")]


async def test_list_my_prs_returns_empty_list_when_no_open_prs():
    host = InMemoryCodeHost(repository="acme/frontend", user="alice")
    assert (await self_review._list_my_prs(host.code_host(), REPO, "alice")) == []


async def test_list_my_prs_returns_none_without_login():
    host = InMemoryCodeHost(repository="acme/frontend", user="alice")
    assert (await self_review._list_my_prs(host.code_host(), REPO, "")) is None
    assert not [c for c in host.calls if c.operation == "ChangeRequests.list"]


async def test_list_my_prs_stops_on_unsupported_capability():
    host = InMemoryCodeHost(
        repository="acme/frontend", user="alice", capabilities=frozenset(Capability) - {Capability.CHANGE_REQUESTS}
    )
    with pytest.raises(UnsupportedCapabilityError):
        await self_review._list_my_prs(host.code_host(), REPO, "alice")


async def test_list_my_prs_includes_assigned_prs_not_authored():
    """A PR opened by a bot on the user's behalf (not authored by them) but assigned to
    them must still show up — self_review is about PRs the user is responsible for, not
    strictly ones they authored."""
    authored = make_change_request(1)
    assigned = make_change_request(2, author=User("bot"))

    async def fake_list(repo, **filters):
        if filters.get("author") == "alice":
            return [authored]
        if filters.get("assignee") == "alice":
            return [assigned]
        raise AssertionError(filters)

    host = MagicMock()
    host.change_requests.list = fake_list
    prs = await self_review._list_my_prs(host, REPO, "alice")
    assert prs is not None
    assert [p.number for p in prs] == [1, 2]
    assert prs[1].author == User("bot")


async def test_list_my_prs_deduplicates_pr_authored_and_assigned():
    both = make_change_request(1)
    host = MagicMock()
    host.change_requests.list = AsyncMock(return_value=[both])
    prs = await self_review._list_my_prs(host, REPO, "alice")
    assert prs == [both]
    assert host.change_requests.list.await_count == 2


async def test_list_my_prs_returns_none_when_assignee_query_fails():
    """The author query can succeed while the assignee query fails (or vice versa) — that
    partial result must not be treated as the authoritative open-PR set."""

    async def fake_list(repo, **filters):
        if "author" in filters:
            return [make_change_request(1)]
        raise CodeHostError("boom")

    host = MagicMock()
    host.change_requests.list = fake_list
    assert (await self_review._list_my_prs(host, REPO, "alice")) is None


async def test_design_review_runs_independently_of_already_reviewed_files(tmp_xdg, tmp_path):
    """A PR whose files/summary already succeeded (reviewed_prs) still gets a design
    pass if design_reviewed_prs doesn't have it yet — fate is decoupled (dotharness#3)."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [7])
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.check_design_review_comment_status", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    # Only the design pass runs (files/summary already done) — one backend call.
    assert mock_be.return_value.run.call_count == 1
    assert mock_be.return_value.run.call_args.kwargs["context"] == "PR #7 design review"
    assert 7 in state.get_design_reviewed_prs("acme-frontend")


async def test_design_review_failure_does_not_block_files_summary_state(tmp_xdg, tmp_path):
    """A design-pass failure must not prevent reviewed_prs from being updated, and must
    not itself be recorded as done — the two are tracked independently."""
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(8, url="u", head_reference="b")],
        ),
        patch(
            "dotharness.pr_review.runners.self_review.check_review_summary_comment_status", side_effect=[False, True]
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        # File review + summary succeed (returncode 0); the design-review call — the
        # third and last backend invocation — fails.
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.side_effect = [
            MagicMock(returncode=0),
            MagicMock(returncode=0),
            MagicMock(returncode=1),
        ]
        await self_review._run_locked(cfg)
    assert 8 in state.read_self_review_state("acme-frontend")["reviewed_prs"]
    assert 8 not in state.get_design_reviewed_prs("acme-frontend")


async def test_design_review_already_done_is_skipped_without_any_backend_call(tmp_xdg, tmp_path):
    """Once design_reviewed_prs has the PR, and files/summary are also already done,
    nothing runs at all this cycle — not even a checkout."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [9])
    state.add_design_reviewed_pr("acme-frontend", 9)
    state.add_traceability_reviewed_pr("acme-frontend", 9)
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(9, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout") as mock_checkout,
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    mock_checkout.assert_not_called()


async def test_design_review_marker_found_marks_done_without_invoking_backend(tmp_xdg, tmp_path):
    """Defense-in-depth: if a design-review comment is already on GitHub (e.g. a prior
    state write didn't persist), the pass is recorded as done without re-invoking."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [10])
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(10, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    assert 10 in state.get_design_reviewed_prs("acme-frontend")


async def test_design_review_not_marked_done_when_comment_confirmed_missing(tmp_xdg, tmp_path):
    """The backend exiting 0 is not proof it posted — if the post-run GitHub check
    confirms no design-review comment exists, the pass must not be recorded as done,
    so a future run retries instead of silently skipping it forever."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [11])
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(11, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.check_design_review_comment_status", return_value=False),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    assert 11 not in state.get_design_reviewed_prs("acme-frontend")


async def test_design_review_not_marked_done_when_comment_check_inconclusive(tmp_xdg, tmp_path):
    """If the post-run GitHub check itself fails (e.g. transient API error), that's
    inconclusive, not a confirmed absence — the pass must still not be marked done."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [12])
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(12, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.check_design_review_comment_status", return_value=None),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    assert 12 not in state.get_design_reviewed_prs("acme-frontend")


async def test_does_not_update_state_when_summary_check_inconclusive(tmp_xdg, tmp_path):
    """If the post-backend verification GET fails transiently, that's inconclusive, not a
    confirmed missing comment — the PR must still not be marked reviewed on this run."""
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        # Design pass is decoupled and out of scope for these correctness/state tests —
        # treat it as already-done so it never invokes the backend or hits `gh` for real.
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(31, url="u", head_reference="b")],
        ),
        # first call: up-front check (not already reviewed); second call: post-backend
        # verification, which is inconclusive rather than a confirmed absence
        patch(
            "dotharness.pr_review.runners.self_review.check_review_summary_comment_status", side_effect=[False, None]
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    assert 31 not in state.read_self_review_state("acme-frontend")["reviewed_prs"]


async def test_traceability_review_runs_independently_of_already_reviewed_files(tmp_xdg, tmp_path):
    """A PR whose files/summary/design already succeeded still gets a traceability pass
    if traceability_reviewed_prs doesn't have it yet — fate is decoupled (dotharness#4)."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [7])
    state.add_design_reviewed_pr("acme-frontend", 7)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    ticket = LinkedTicket(3, "acme/frontend", "Do the thing", "body", "closing_keyword")
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.resolve_linked_tickets", return_value=[ticket]),
        patch("dotharness.pr_review.runners.self_review.check_traceability_review_comment_status", return_value=True),
        patch("dotharness.pr_review.runners.self_review.build_early_comment_context", return_value=""),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    # Only the traceability pass runs (files/summary/design already done) — one backend call.
    assert mock_be.return_value.run.call_count == 1
    assert mock_be.return_value.run.call_args.kwargs["context"] == "PR #7 traceability review"
    prompt = mock_be.return_value.run.call_args.args[0]
    assert "## Linked Ticket(s)" in prompt
    assert "Do the thing" in prompt
    assert 7 in state.get_traceability_reviewed_prs("acme-frontend")


async def test_traceability_review_no_linked_ticket_posts_comment_without_backend(tmp_xdg, tmp_path):
    """When resolve_linked_tickets finds nothing via either mechanism, the "no linked
    ticket" comment is posted directly and the pass is marked done — no backend call,
    since there's nothing for a model to judge (§7.1/§7.3)."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [7])
    state.add_design_reviewed_pr("acme-frontend", 7)
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.resolve_linked_tickets", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.post_no_linked_ticket_comment", return_value=True) as mock_post,
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    mock_post.assert_called_once()
    assert mock_post.call_args.args[2] == 7
    assert 7 in state.get_traceability_reviewed_prs("acme-frontend")


async def test_traceability_review_inconclusive_ticket_lookup_skips_without_posting(tmp_xdg, tmp_path):
    """When resolve_linked_tickets returns None (a closing-keyword ref existed but failed
    to resolve due to an API failure, not a confirmed absence), the PR must be skipped —
    no backend call, no terminal "no linked ticket" comment, and left off
    traceability_reviewed_prs so the next run retries."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [7])
    state.add_design_reviewed_pr("acme-frontend", 7)
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.resolve_linked_tickets", return_value=None),
        patch("dotharness.pr_review.runners.self_review.post_no_linked_ticket_comment") as mock_post,
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    mock_post.assert_not_called()
    assert 7 not in state.get_traceability_reviewed_prs("acme-frontend")


async def test_traceability_review_no_linked_ticket_comment_post_failure_leaves_unmarked(tmp_xdg, tmp_path):
    """If posting the "no linked ticket" comment itself fails, the PR is left off
    traceability_reviewed_prs so the next run retries rather than silently losing the
    outcome."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [7])
    state.add_design_reviewed_pr("acme-frontend", 7)
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.resolve_linked_tickets", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.post_no_linked_ticket_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    assert 7 not in state.get_traceability_reviewed_prs("acme-frontend")


async def test_traceability_review_failure_does_not_block_files_summary_state(tmp_xdg, tmp_path):
    """A traceability-pass failure must not prevent reviewed_prs from being updated, and
    must not itself be recorded as done — the two are tracked independently."""
    state.write_self_review_state("acme-frontend", [])
    state.add_design_reviewed_pr("acme-frontend", 8)
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    ticket = {"number": 3, "repo": "acme/frontend", "title": "t", "body": "b", "source": "closing_keyword"}
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(8, url="u", head_reference="b")],
        ),
        patch(
            "dotharness.pr_review.runners.self_review.check_review_summary_comment_status", side_effect=[False, True]
        ),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.resolve_linked_tickets", return_value=[ticket]),
        patch("dotharness.pr_review.runners.self_review.build_early_comment_context", return_value=""),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        # File review + summary succeed (returncode 0); the traceability-review call —
        # the third and last backend invocation — fails.
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.side_effect = [
            MagicMock(returncode=0),
            MagicMock(returncode=0),
            MagicMock(returncode=1),
        ]
        await self_review._run_locked(cfg)
    assert 8 in state.read_self_review_state("acme-frontend")["reviewed_prs"]
    assert 8 not in state.get_traceability_reviewed_prs("acme-frontend")


async def test_traceability_review_marker_found_marks_done_without_invoking_backend(tmp_xdg, tmp_path):
    """Defense-in-depth: if a traceability-review comment is already on GitHub (e.g. a
    prior state write didn't persist), the pass is recorded as done without re-invoking."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [10])
    state.add_design_reviewed_pr("acme-frontend", 10)
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(10, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    assert 10 in state.get_traceability_reviewed_prs("acme-frontend")


async def test_traceability_review_not_marked_done_when_comment_confirmed_missing(tmp_xdg, tmp_path):
    """The backend exiting 0 is not proof it posted — if the post-run GitHub check
    confirms no traceability-review comment exists, the pass must not be recorded as
    done, so a future run retries instead of silently skipping it forever."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [11])
    state.add_design_reviewed_pr("acme-frontend", 11)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    ticket = {"number": 3, "repo": "acme/frontend", "title": "t", "body": "b", "source": "closing_keyword"}
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(11, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.resolve_linked_tickets", return_value=[ticket]),
        patch("dotharness.pr_review.runners.self_review.build_early_comment_context", return_value=""),
        patch("dotharness.pr_review.runners.self_review.check_traceability_review_comment_status", return_value=False),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    assert 11 not in state.get_traceability_reviewed_prs("acme-frontend")


async def test_traceability_review_not_marked_done_when_comment_check_inconclusive(tmp_xdg, tmp_path):
    """If the post-run GitHub check itself fails (e.g. transient API error), that's
    inconclusive, not a confirmed absence — the pass must still not be marked done."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [12])
    state.add_design_reviewed_pr("acme-frontend", 12)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    ticket = {"number": 3, "repo": "acme/frontend", "title": "t", "body": "b", "source": "closing_keyword"}
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(12, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.resolve_linked_tickets", return_value=[ticket]),
        patch("dotharness.pr_review.runners.self_review.build_early_comment_context", return_value=""),
        patch("dotharness.pr_review.runners.self_review.check_traceability_review_comment_status", return_value=None),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    assert 12 not in state.get_traceability_reviewed_prs("acme-frontend")


async def test_traceability_review_already_done_is_skipped_without_any_backend_call(tmp_xdg, tmp_path):
    """Once traceability_reviewed_prs has the PR, and files/summary/design are also
    already done, nothing runs at all this cycle — not even a checkout."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [9])
    state.add_design_reviewed_pr("acme-frontend", 9)
    state.add_traceability_reviewed_pr("acme-frontend", 9)
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(9, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout") as mock_checkout,
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    mock_checkout.assert_not_called()


def _regret_hunk():
    return IntroducingHunk(
        path="src/foo.py",
        old_start=3,
        old_end=5,
        new_start=3,
        new_end=4,
        introducing_sha="cafe0001",
        introducing_pr_number=42,
    )


def _regret_candidate(hunk):
    return RegretCandidate(
        comment_id=123,
        comment_body="This will break when the input is empty",
        comment_author="bob",
        comment_diff_hunk="",
        comment_url="https://github.com/acme/frontend/pull/42#discussion_r123",
        hunk=hunk,
    )


async def test_regret_review_not_run_when_disabled(tmp_xdg, tmp_path):
    """[regret_review].enabled is false by default — the pass is never entered at all,
    even for a PR that is in none of the state lists yet (the enabled gate is unique to
    this pass; design/traceability have none)."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [])
    state.add_design_reviewed_pr("acme-frontend", 50)
    state.add_traceability_reviewed_pr("acme-frontend", 50)
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(50, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.check_review_summary_comment_status", return_value=True),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout") as mock_checkout,
        patch("dotharness.pr_review.runners.self_review._run_regret_review") as mock_regret,
    ):
        await self_review._run_locked(cfg)
    mock_regret.assert_not_called()
    mock_checkout.assert_not_called()


async def test_regret_review_not_run_when_already_regret_reviewed(tmp_xdg, tmp_path):
    """Once regret_reviewed_prs has the PR (pass enabled), and files/summary/design/
    traceability are also already done, nothing runs at all this cycle — not even a
    checkout."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [51])
    state.add_design_reviewed_pr("acme-frontend", 51)
    state.add_traceability_reviewed_pr("acme-frontend", 51)
    state.add_regret_reviewed_pr("acme-frontend", 51)
    cfg = _cfg(tmp_path)
    cfg.regret_review.enabled = True
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(51, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout") as mock_checkout,
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    mock_checkout.assert_not_called()


async def test_regret_review_marker_found_marks_done_without_invoking_backend(tmp_xdg, tmp_path):
    """Idempotency: if a regret comment is already on GitHub (e.g. a prior state write
    didn't persist), the pass is recorded as done without re-invoking — zero calls to
    the candidate pipeline and no backend call."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [52])
    cfg = _cfg(tmp_path)
    cfg.regret_review.enabled = True
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(52, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_regret_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.find_introducing_prs") as mock_find_prs,
        patch("dotharness.pr_review.runners.self_review.find_regret_candidates") as mock_find_candidates,
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_vibe_heal_context", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_description", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
    ):
        await self_review._run_locked(cfg)
    mock_find_prs.assert_not_called()
    mock_find_candidates.assert_not_called()
    mock_be.return_value.run.assert_not_called()
    assert 52 in state.get_regret_reviewed_prs("acme-frontend")


async def test_regret_review_posts_comment_and_marks_done_on_findings(tmp_xdg, tmp_path):
    """The full pipeline: candidate search → backend verdict lines → findings parsed
    from the reply → regret comment posted by the harness (the backend posts nothing) →
    marker confirmed → marked done."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [53])
    cfg = _cfg(tmp_path)
    cfg.regret_review.enabled = True
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(53, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_regret_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.find_introducing_prs", return_value=[_regret_hunk()]),
        patch(
            "dotharness.pr_review.runners.self_review.find_regret_candidates",
            return_value=[_regret_candidate(_regret_hunk())],
        ),
        patch("dotharness.pr_review.runners.self_review.check_regret_review_comment_status", return_value=True),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_vibe_heal_context", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_description", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
        patch("dotharness.pr_review.runners.self_review.post_regret_comment", return_value=True) as mock_post,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(
            returncode=0, stdout=b"CANDIDATE 1: YES - it predicted the empty-input failure\n"
        )
        await self_review._run_locked(cfg)
    assert mock_be.return_value.run.call_count == 1
    assert mock_be.return_value.run.call_args.kwargs["context"] == "PR #53 regret review"
    assert 53 in state.get_regret_reviewed_prs("acme-frontend")
    assert mock_post.call_count == 1
    body = mock_post.call_args.args[3]
    assert "# Previously flagged review comments" in body
    assert "src/foo.py:3" in body
    assert "#42" in body
    assert "https://github.com/acme/frontend/pull/42#discussion_r123" in body
    assert "This will break when the input is empty" in body
    assert REGRET_REVIEW_MARKER in body


async def test_regret_review_no_candidates_no_backend_call_and_unmarked(tmp_xdg, tmp_path):
    """Blame resolved an introducing PR but no comment matched the blamed hunk — there
    is structurally nothing to judge: no backend call, no comment posted, and the PR is
    NOT marked regret-reviewed, so a later PR update gets a fresh candidate search."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [54])
    cfg = _cfg(tmp_path)
    cfg.regret_review.enabled = True
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(54, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_regret_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.find_introducing_prs", return_value=[_regret_hunk()]),
        patch("dotharness.pr_review.runners.self_review.find_regret_candidates", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_vibe_heal_context", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_description", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
        patch("dotharness.pr_review.runners.self_review.post_regret_comment") as mock_post,
    ):
        await self_review._run_locked(cfg)
    mock_be.return_value.run.assert_not_called()
    mock_post.assert_not_called()
    assert 54 not in state.get_regret_reviewed_prs("acme-frontend")


async def test_regret_review_no_findings_marks_done_without_posting(tmp_xdg, tmp_path):
    """The backend judged every candidate NO — nothing is posted, but the run still
    counts as complete: there is nothing to post, and the PR is marked done like any
    other success, so the same candidates aren't re-judged on every future run."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [55])
    cfg = _cfg(tmp_path)
    cfg.regret_review.enabled = True
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(55, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_regret_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.find_introducing_prs", return_value=[_regret_hunk()]),
        patch(
            "dotharness.pr_review.runners.self_review.find_regret_candidates",
            return_value=[_regret_candidate(_regret_hunk())],
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_vibe_heal_context", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_description", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
        patch("dotharness.pr_review.runners.self_review.post_regret_comment") as mock_post,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(
            returncode=0, stdout=b"CANDIDATE 1: NO - it was about a different edge case\n"
        )
        await self_review._run_locked(cfg)
    assert mock_be.return_value.run.call_count == 1
    mock_post.assert_not_called()
    assert 55 in state.get_regret_reviewed_prs("acme-frontend")


async def test_regret_review_post_failure_leaves_unmarked(tmp_xdg, tmp_path):
    """A backend verdict that parses into findings is not enough: if posting the regret
    comment fails, the PR must not be marked regret-reviewed, so the next run retries."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [56])
    cfg = _cfg(tmp_path)
    cfg.regret_review.enabled = True
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(56, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_regret_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.find_introducing_prs", return_value=[_regret_hunk()]),
        patch(
            "dotharness.pr_review.runners.self_review.find_regret_candidates",
            return_value=[_regret_candidate(_regret_hunk())],
        ),
        patch("dotharness.pr_review.runners.self_review.check_regret_review_comment_status") as mock_check,
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_vibe_heal_context", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_description", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
        patch("dotharness.pr_review.runners.self_review.post_regret_comment", return_value=False),
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(
            returncode=0, stdout=b"CANDIDATE 1: YES - it predicted the empty-input failure\n"
        )
        await self_review._run_locked(cfg)
    mock_check.assert_not_called()
    assert 56 not in state.get_regret_reviewed_prs("acme-frontend")


async def test_regret_review_incomplete_reply_leaves_unmarked(tmp_xdg, tmp_path):
    """A backend reply that is not a complete judgment — here, prose with no
    CANDIDATE verdict lines at all — is inconclusive, not a confirmed miss. Before the
    fix this parsed to [] and was treated as a confirmed "no regret", so the PR was
    persisted as regret-reviewed and never re-judged. Now has_comment_fn returns None,
    run_pr_level_pass treats that as inconclusive, nothing is posted, and the PR stays
    unmarked so the next cycle re-judges it."""
    _setup_knowledge(tmp_path)
    state.write_self_review_state("acme-frontend", [57])
    cfg = _cfg(tmp_path)
    cfg.regret_review.enabled = True
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(57, url="u", head_reference="b")],
        ),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_regret_review_comment", return_value=False),
        patch("dotharness.pr_review.runners.self_review.find_introducing_prs", return_value=[_regret_hunk()]),
        patch(
            "dotharness.pr_review.runners.self_review.find_regret_candidates",
            return_value=[_regret_candidate(_regret_hunk())],
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_vibe_heal_context", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_description", return_value=None),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=[]),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
        patch("dotharness.pr_review.runners.self_review.post_regret_comment") as mock_post,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(
            returncode=0,
            stdout=b"I looked over the diff and I don't see any regressions here.",
        )
        await self_review._run_locked(cfg)
    assert mock_be.return_value.run.call_count == 1
    mock_post.assert_not_called()
    assert 57 not in state.get_regret_reviewed_prs("acme-frontend")


async def test_re_requests_review_when_previously_requested_on_assigned_pr(tmp_xdg, tmp_path):
    """A PR assigned to (but not authored by) the user can have them as a requested
    reviewer too — GitHub only forbids that for the PR's own author. Even on a fully
    successful run, _process_single_pr must re-add the user as a requested reviewer if
    they held that status going in, mirroring every other runner's
    preserve_reviewer_request guard."""
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch(
            "dotharness.pr_review.runners.self_review.check_review_summary_comment_status", side_effect=[False, True]
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
        patch("dotharness.pr_review.runners.common.reviewers.was_review_requested", return_value=True),
        patch("dotharness.pr_review.runners.common.reviewers.add_reviewer") as mock_add_reviewer,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    mock_add_reviewer.assert_called_once_with(ANY, REPO, 7, "alice")


async def test_does_not_re_request_review_if_not_previously_requested(tmp_xdg, tmp_path):
    """The re-add must not fire for a PR where the user was never a requested reviewer
    to begin with (e.g. an authored PR, where GitHub disallows that in the first
    place) — the autouse fixture above already defaults was_review_requested to False."""
    state.write_self_review_state("acme-frontend", [])
    _setup_knowledge(tmp_path)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "foo.py").write_text("def foo():\n    pass\n")
    cfg = _cfg(tmp_path)
    with (
        patch("dotharness.pr_review.runners.self_review.open_host", return_value=make_scaffold()),
        patch("dotharness.pr_review.runners.self_review.host_current_user", return_value="alice"),
        patch("dotharness.pr_review.runners.self_review.has_design_review_comment", return_value=True),
        patch("dotharness.pr_review.runners.self_review.has_traceability_review_comment", return_value=True),
        patch(
            "dotharness.pr_review.runners.self_review._list_my_prs",
            return_value=[make_change_request(7, url="u", head_reference="b")],
        ),
        patch(
            "dotharness.pr_review.runners.self_review.check_review_summary_comment_status", side_effect=[False, True]
        ),
        patch("dotharness.pr_review.runners.self_review.git_detach_and_record", return_value="sha"),
        patch("dotharness.pr_review.runners.self_review.git_fetch_and_checkout"),
        patch("dotharness.pr_review.runners.self_review.git_restore"),
        patch("dotharness.pr_review.runners.self_review.get_pr_base_branch", return_value="main"),
        patch("dotharness.pr_review.runners.self_review.get_pr_head_sha", return_value="abc123"),
        patch("dotharness.pr_review.runners.self_review.get_change_request", return_value=make_change_request()),
        patch("dotharness.pr_review.runners.self_review.get_changed_files", return_value=["src/foo.py"]),
        patch("dotharness.pr_review.runners.self_review.get_file_diff", return_value="@@diff"),
        patch("dotharness.pr_review.runners.self_review.Backend") as mock_be,
        patch("dotharness.pr_review.runners.common.reviewers.add_reviewer") as mock_add_reviewer,
    ):
        mock_be.return_value.run = AsyncMock()
        mock_be.return_value.run.return_value = MagicMock(returncode=0)
        await self_review._run_locked(cfg)
    mock_add_reviewer.assert_not_called()


async def test_gather_pr_context_checkout_failure_cleans_working_dir_without_sha():
    from dotharness.pr_review.runners.common import FatalGitError

    mod = "dotharness.pr_review.runners.self_review"
    with (
        patch(f"{mod}.git_fetch_and_checkout", side_effect=FatalGitError("boom")),
        patch(f"{mod}.git_clean_working_dir") as clean,
        pytest.raises(FatalGitError),
    ):
        await self_review._gather_pr_context(
            make_change_request(1, head_reference="b"), 1, None, MagicMock(), REPO, "w", {}
        )
    clean.assert_called_once_with("w", {})


@contextlib.contextmanager
def _design_run(tmp_path, number, files, *, enabled=True, test_layer_reply=b"", test_layer_rc=0, timeout=False):
    """Drive _run_locked so only the design pass (and, when enabled, the test-layer pass inside it) runs."""
    state.write_self_review_state("acme-frontend", [number])
    state.add_traceability_reviewed_pr("acme-frontend", number)
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    cfg = _cfg(tmp_path)
    cfg.test_layer_review.enabled = enabled
    base = "dotharness.pr_review.runners.self_review."

    async def run(prompt, cwd=None, opencode_dir=None, context=""):
        if context.endswith("test layer review"):
            if timeout:
                raise subprocess.TimeoutExpired("cmd", 1)
            return MagicMock(returncode=test_layer_rc, stdout=test_layer_reply)
        return MagicMock(returncode=0, stdout=b"")

    with (
        patch(base + "open_host", return_value=make_scaffold()),
        patch(base + "host_current_user", return_value="alice"),
        patch(base + "_list_my_prs", return_value=[make_change_request(number, url="u", head_reference="b")]),
        patch(base + "has_design_review_comment", return_value=False),
        patch(base + "check_design_review_comment_status", return_value=True),
        patch(base + "has_traceability_review_comment", return_value=True),
        patch(base + "git_detach_and_record", return_value="sha"),
        patch(base + "git_fetch_and_checkout"),
        patch(base + "git_restore"),
        patch(base + "get_pr_base_branch", return_value="main"),
        patch(base + "get_pr_head_sha", return_value="abc123"),
        patch(base + "get_change_request", return_value=make_change_request()),
        patch(base + "get_changed_files", return_value=files),
        patch(base + "get_file_diff", return_value="@@diff"),
        patch(base + "Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock(side_effect=run)
        calls = mock_be.return_value.run.call_args_list
        yield SimpleNamespace(
            cfg=cfg,
            contexts=lambda: [c.kwargs["context"] for c in calls],
            prompt=lambda ctx: next(c.args[0] for c in calls if c.kwargs["context"] == ctx),
        )


_TL_FILES = ["src/foo.py", "tests/test_foo.py"]


async def test_test_layer_runs_before_design_and_reply_is_injected(tmp_xdg, tmp_path):
    _setup_knowledge(tmp_path, content="INSTRUCTIONS")
    with _design_run(tmp_path, 70, _TL_FILES, test_layer_reply=b"tests/test_foo.py::test_a is redundant\n") as run:
        await self_review._run_locked(run.cfg)
    assert run.contexts() == ["PR #70 test layer review", "PR #70 design review"]
    assert run.prompt("PR #70 test layer review").startswith("INSTRUCTIONS")
    design_prompt = run.prompt("PR #70 design review")
    assert "## Test Layers" in design_prompt
    assert "tests/test_foo.py::test_a is redundant" in design_prompt
    assert "verbatim" in design_prompt
    assert 70 in state.get_design_reviewed_prs("acme-frontend")


@pytest.mark.parametrize("reply", [b"", b"NONE"])
async def test_test_layer_no_findings_tells_design_to_omit(tmp_xdg, tmp_path, reply):
    _setup_knowledge(tmp_path)
    with _design_run(tmp_path, 71, _TL_FILES, test_layer_reply=reply) as run:
        await self_review._run_locked(run.cfg)
    assert "Omit the `## Test Layers` subsection" in run.prompt("PR #71 design review")


async def test_test_layer_disabled_makes_no_backend_call(tmp_xdg, tmp_path):
    _setup_knowledge(tmp_path)
    with _design_run(tmp_path, 72, _TL_FILES, enabled=False) as run:
        await self_review._run_locked(run.cfg)
    assert run.contexts() == ["PR #72 design review"]
    assert "Test Layers" not in run.prompt("PR #72 design review")


@pytest.mark.parametrize("files", [["tests/test_foo.py"], ["src/foo.py", "src/bar.py"], []])
async def test_test_layer_no_backend_call_when_only_one_file_kind(tmp_xdg, tmp_path, files):
    _setup_knowledge(tmp_path)
    with _design_run(tmp_path, 73, files) as run:
        await self_review._run_locked(run.cfg)
    assert run.contexts() == ["PR #73 design review"]
    assert "Omit the `## Test Layers` subsection" in run.prompt("PR #73 design review")


@pytest.mark.parametrize("kwargs", [{"test_layer_rc": 1, "test_layer_reply": b"junk"}, {"timeout": True}])
async def test_test_layer_failure_does_not_block_design(tmp_xdg, tmp_path, kwargs):
    _setup_knowledge(tmp_path)
    with _design_run(tmp_path, 74, _TL_FILES, **kwargs) as run:
        await self_review._run_locked(run.cfg)
    assert run.contexts() == ["PR #74 test layer review", "PR #74 design review"]
    design_prompt = run.prompt("PR #74 design review")
    assert "junk" not in design_prompt
    assert "could NOT run" in design_prompt
    assert "Omit the `## Test Layers` subsection" not in design_prompt
    assert 74 in state.get_design_reviewed_prs("acme-frontend")


async def test_test_layer_has_no_state_of_its_own(tmp_xdg, tmp_path):
    _setup_knowledge(tmp_path)
    with _design_run(tmp_path, 75, _TL_FILES) as run:
        await self_review._run_locked(run.cfg)
    assert "test_layer_reviewed_prs" not in state.read_self_review_state("acme-frontend")


async def test_test_layer_not_run_when_design_already_done(tmp_xdg, tmp_path):
    _setup_knowledge(tmp_path)
    with _design_run(tmp_path, 76, _TL_FILES) as run:
        state.add_design_reviewed_pr("acme-frontend", 76)
        await self_review._run_locked(run.cfg)
    assert run.contexts() == []


# --- convention pass ----------------------------------------------------------------------------------------

_SR = "dotharness.pr_review.runners.self_review"
_CM = "dotharness.pr_review.conventions"


_LAST_CHECKOUT: dict = {}


async def _conventions_cycle(
    tmp_path,
    number,
    *,
    docs,
    enabled=True,
    marker_before=False,
    marker_after=True,
    backend_rc=0,
    design_done=True,
    design_rc=0,
    discover_error=None,
    prestate=True,
):
    """One `_run_locked` cycle for PR `number` where only the convention pass (and, when `design_done` is
    False, the design pass) is outstanding. Returns the backend mock's `run` and the discovery mock."""
    _setup_knowledge(tmp_path)
    if prestate:
        state.write_self_review_state("acme-frontend", [number])
        state.add_traceability_reviewed_pr("acme-frontend", number)
        state.add_regret_reviewed_pr("acme-frontend", number)
    cfg = _cfg(tmp_path)
    cfg.convention_docs.enabled = enabled
    discover = AsyncMock(side_effect=discover_error) if discover_error else AsyncMock(return_value=docs)

    async def backend_run(prompt, **kwargs):
        rc = design_rc if kwargs["context"].endswith("design review") else backend_rc
        return MagicMock(returncode=rc, stdout=b"")

    with (
        patch(f"{_SR}.open_host", return_value=make_scaffold()),
        patch(f"{_SR}.host_current_user", return_value="alice"),
        patch(f"{_SR}._list_my_prs", return_value=[make_change_request(number, url="u", head_reference="b")]),
        patch(f"{_SR}.has_design_review_comment", return_value=design_done),
        patch(f"{_SR}.check_design_review_comment_status", return_value=True),
        patch(f"{_SR}.has_conventions_review_comment", return_value=marker_before),
        patch(f"{_SR}.check_conventions_review_comment_status", return_value=marker_after),
        patch(f"{_SR}.get_conventions_review_flagged_locations", return_value=[]),
        patch(f"{_CM}.discover_convention_docs", discover),
        patch(f"{_SR}.discover_convention_docs", discover),
        patch(f"{_SR}.git_detach_and_record", return_value="sha"),
        patch(f"{_SR}.git_fetch_and_checkout") as checkout,
        patch(f"{_SR}.git_restore"),
        patch(f"{_SR}.get_vibe_heal_context", return_value=None),
        patch(f"{_SR}.get_pr_description", return_value=None),
        patch(f"{_SR}.get_pr_base_branch", return_value="main"),
        patch(f"{_SR}.get_pr_head_sha", return_value="abc123"),
        patch(f"{_SR}.get_change_request", return_value=make_change_request(number)),
        patch(f"{_SR}.get_changed_files", return_value=[]),
        patch(f"{_SR}.Backend") as mock_be,
    ):
        mock_be.return_value.run = AsyncMock(side_effect=backend_run)
        await self_review._run_locked(cfg)
    _LAST_CHECKOUT["mock"] = checkout
    return mock_be.return_value.run, discover


def _doc(text="# Rules\nUse tabs.\n"):
    from dotharness.pr_review.conventions import ConventionDoc

    return [ConventionDoc("AGENTS.md", text, "agents")]


async def test_conventions_pass_runs_once_with_doc_and_records_done(tmp_xdg, tmp_path):
    run, discover = await _conventions_cycle(tmp_path, 60, docs=_doc())
    assert run.call_count == 1
    assert run.call_args.kwargs["context"] == "PR #60 conventions review"
    prompt = run.call_args.args[0]
    assert "## Repository Conventions" in prompt
    assert "### AGENTS.md" in prompt
    assert "Use tabs." in prompt
    assert discover.call_args.args[:2] == (str(tmp_path), "main")
    assert 60 in state.get_conventions_reviewed_prs("acme-frontend")


async def test_conventions_pass_not_rerun_once_recorded(tmp_xdg, tmp_path):
    state.add_conventions_reviewed_pr("acme-frontend", 61)
    run, discover = await _conventions_cycle(tmp_path, 61, docs=_doc())
    run.assert_not_called()
    discover.assert_not_called()


async def test_conventions_pass_no_doc_makes_no_backend_call_and_is_not_recorded(tmp_xdg, tmp_path, caplog):
    import logging

    state.add_design_reviewed_pr("acme-frontend", 62)
    with caplog.at_level(logging.DEBUG):
        run, _ = await _conventions_cycle(tmp_path, 62, docs=[])
    run.assert_not_called()
    assert 62 not in state.get_conventions_reviewed_prs("acme-frontend")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    # The no-doc probe happens before the PR is considered outstanding: no fetch/checkout at all.
    _LAST_CHECKOUT["mock"].assert_not_called()


async def test_conventions_pass_disabled_makes_no_run_and_reads_no_instructions(tmp_xdg, tmp_path):
    _setup_knowledge(tmp_path)
    (tmp_path / "k" / "pr-review" / "review-conventions.md").unlink()
    run, discover = await _conventions_cycle(tmp_path, 63, docs=_doc(), enabled=False)
    run.assert_not_called()
    discover.assert_not_called()
    assert 63 not in state.get_conventions_reviewed_prs("acme-frontend")


@pytest.mark.parametrize(("backend_rc", "marker_after"), [(1, True), (0, False), (0, None)])
async def test_conventions_pass_failed_or_markerless_run_is_not_recorded(tmp_xdg, tmp_path, backend_rc, marker_after):
    run, _ = await _conventions_cycle(tmp_path, 64, docs=_doc(), backend_rc=backend_rc, marker_after=marker_after)
    assert run.call_count == 1
    assert 64 not in state.get_conventions_reviewed_prs("acme-frontend")


async def test_conventions_pass_existing_marker_records_done_without_backend_call(tmp_xdg, tmp_path):
    run, discover = await _conventions_cycle(tmp_path, 65, docs=_doc(), marker_before=True)
    run.assert_not_called()
    discover.assert_not_called()
    assert 65 in state.get_conventions_reviewed_prs("acme-frontend")


async def test_conventions_pass_exception_is_logged_and_other_passes_still_ran(tmp_xdg, tmp_path, caplog):
    run, _ = await _conventions_cycle(
        tmp_path, 66, docs=_doc(), design_done=False, discover_error=RuntimeError("boom"), prestate=True
    )
    # Design (earlier pass) ran and was recorded; the convention failure was contained and unrecorded.
    assert [c.kwargs["context"] for c in run.call_args_list] == ["PR #66 design review"]
    assert 66 in state.get_design_reviewed_prs("acme-frontend")
    assert 66 not in state.get_conventions_reviewed_prs("acme-frontend")
    assert "PR #66: conventions review error" in caplog.text
    assert 66 in state.read_self_review_state("acme-frontend")["reviewed_prs"]


async def test_design_backend_failure_does_not_stop_conventions_pass(tmp_xdg, tmp_path):
    run, _ = await _conventions_cycle(tmp_path, 67, docs=_doc(), design_done=False, design_rc=1)
    assert [c.kwargs["context"] for c in run.call_args_list] == ["PR #67 design review", "PR #67 conventions review"]
    assert 67 not in state.get_design_reviewed_prs("acme-frontend")
    assert 67 in state.get_conventions_reviewed_prs("acme-frontend")


async def test_conventions_failure_does_not_reset_other_passes_state(tmp_xdg, tmp_path):
    state.add_design_reviewed_pr("acme-frontend", 68)
    await _conventions_cycle(tmp_path, 68, docs=_doc(), backend_rc=1)
    assert 68 in state.get_design_reviewed_prs("acme-frontend")
    assert 68 in state.get_traceability_reviewed_prs("acme-frontend")
    assert 68 in state.get_regret_reviewed_prs("acme-frontend")
    assert 68 in state.read_self_review_state("acme-frontend")["reviewed_prs"]


@pytest.mark.parametrize("which", ["files", "design", "traceability", "regret", "conventions"])
async def test_skip_pr_check_requires_all_five_flags_false(tmp_xdg, tmp_path, which):
    """A PR is skipped entirely (no checkout) only when every pass is done; any one outstanding flag processes it."""
    _setup_knowledge(tmp_path)
    number = 70
    cfg = _cfg(tmp_path)
    cfg.convention_docs.enabled = True
    cfg.regret_review.enabled = True
    if which != "files":
        state.write_self_review_state("acme-frontend", [number])
    if which != "design":
        state.add_design_reviewed_pr("acme-frontend", number)
    if which != "traceability":
        state.add_traceability_reviewed_pr("acme-frontend", number)
    if which != "regret":
        state.add_regret_reviewed_pr("acme-frontend", number)
    if which != "conventions":
        state.add_conventions_reviewed_pr("acme-frontend", number)
    with (
        patch(f"{_SR}.open_host", return_value=make_scaffold()),
        patch(f"{_SR}.host_current_user", return_value="alice"),
        patch(f"{_SR}._list_my_prs", return_value=[make_change_request(number, url="u", head_reference="b")]),
        patch(f"{_SR}.check_review_summary_comment_status", return_value=False),
        patch(f"{_SR}.git_detach_and_record", return_value="sha"),
        patch(f"{_SR}.has_conventions_review_comment", return_value=False),
        patch(f"{_SR}.get_pr_base_branch", return_value="main"),
        patch(f"{_CM}.discover_convention_docs", return_value=_doc()),
        patch(f"{_SR}.discover_convention_docs", return_value=_doc()),
        patch(f"{_SR}._process_single_pr") as mock_process,
        patch(f"{_SR}.Backend"),
    ):
        await self_review._run_locked(cfg)
    assert mock_process.call_count == 1
    flags = mock_process.call_args.args[4]
    assert {
        "files": flags.files_summary,
        "design": flags.design,
        "traceability": flags.traceability,
        "regret": flags.regret,
        "conventions": flags.conventions,
    }[which]


async def test_skip_pr_check_all_five_done_skips_without_processing(tmp_xdg, tmp_path):
    _setup_knowledge(tmp_path)
    cfg = _cfg(tmp_path)
    cfg.convention_docs.enabled = True
    cfg.regret_review.enabled = True
    state.write_self_review_state("acme-frontend", [71])
    for add in (
        state.add_design_reviewed_pr,
        state.add_traceability_reviewed_pr,
        state.add_regret_reviewed_pr,
        state.add_conventions_reviewed_pr,
    ):
        add("acme-frontend", 71)
    with (
        patch(f"{_SR}.open_host", return_value=make_scaffold()),
        patch(f"{_SR}.host_current_user", return_value="alice"),
        patch(f"{_SR}._list_my_prs", return_value=[make_change_request(71, url="u", head_reference="b")]),
        patch(f"{_SR}.git_detach_and_record", return_value="sha"),
        patch(f"{_SR}._process_single_pr") as mock_process,
        patch(f"{_SR}.Backend"),
    ):
        await self_review._run_locked(cfg)
    mock_process.assert_not_called()
