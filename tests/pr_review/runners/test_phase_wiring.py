"""Per-phase backend and model wiring in the runners, the pre-flight availability check and the start-of-run log."""

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dotharness.code_host.testing import InMemoryCodeHost
from dotharness.pr_review.config import (
    AddressCommentsConfig,
    ConfigError,
    FocusedReviewConfig,
    HarnessConfig,
    HarnessSection,
    RepoConfig,
)
from dotharness.pr_review.runners import address_comments, ci_fix, focused_review, review_requested, self_review
from dotharness.pr_review.runners.local_review import address as local_address
from dotharness.pr_review.runners.local_review.types import LocalReviewError
from dotharness.pr_review.runners.phase_backend import start_phase
from tests.pr_review.runners.runner_support import REPO, make_scaffold

_PHASES = {
    "review": {"backend": "claude", "model": "m-review"},
    "focused_review": {"backend": "pi", "model": "m-focused"},
    "self_review": {"backend": "claude", "model": "m-self"},
    "address_comments": {"backend": "pi", "model": "m-address"},
    "ci_fix": {"backend": "claude", "model": "m-ci"},
    "local_review": {"backend": "pi", "model": "m-local"},
}
_WHICH = "dotharness.pr_review.runners.phase_backend.which"


class _Stop(Exception):
    """Raised by the patched ``Backend`` so a runner stops right after constructing it."""


def _cfg(tmp_path: Path, phases=None, backend="opencode") -> HarnessConfig:
    knowledge = tmp_path / "k" / "pr-review"
    knowledge.mkdir(parents=True, exist_ok=True)
    for name in ("focused-review.md", "address-comment.md"):
        (knowledge / name).write_text("instructions")
    return HarnessConfig(
        harness=HarnessSection(
            backend,
            "echo tok",
            knowledge_dir=tmp_path / "k",
            path_prepend=[],
            env={},
            backend_timeout_seconds=10,
            phases=phases or {},
        ),
        repo=RepoConfig("acme/frontend", tmp_path),
        focused_review=FocusedReviewConfig(enabled=True),
        address_comments=AddressCommentsConfig(enabled=True),
    )


def _scaffold():
    return make_scaffold(InMemoryCodeHost(repository="acme/frontend", user="alice"))


def _stopping_backend():
    return MagicMock(side_effect=_Stop)


# -- the three runners that build the Backend inline in their run function ---------------------------------------------


async def test_focused_review_builds_backend_for_its_phase(tmp_path):
    cfg = _cfg(tmp_path, _PHASES)
    with (
        patch.object(focused_review, "open_host", return_value=_scaffold()),
        patch.object(focused_review, "host_current_user", return_value="bot"),
        patch.object(focused_review, "Backend", _stopping_backend()) as be,
        pytest.raises(_Stop),
    ):
        await focused_review._run_locked(cfg)
    assert be.call_args.args[0] == "pi"
    assert be.call_args.kwargs["model"] == "m-focused"


async def test_review_requested_builds_one_backend_for_the_review_phase(tmp_path):
    cfg = _cfg(tmp_path, _PHASES)
    with (
        patch.object(review_requested, "open_host", return_value=_scaffold()),
        patch.object(review_requested, "host_current_user", return_value="bot"),
        patch.object(review_requested, "_select_prs", return_value=[]),
        patch.object(review_requested, "Backend", _stopping_backend()) as be,
        pytest.raises(_Stop),
    ):
        await review_requested._run_locked(cfg, None)
    assert be.call_args.args[0] == "claude"
    assert be.call_args.kwargs["model"] == "m-review"


async def test_address_comments_builds_backend_for_its_phase(tmp_path):
    cfg = _cfg(tmp_path, _PHASES)
    with (
        patch.object(address_comments, "open_host", return_value=_scaffold()),
        patch.object(address_comments, "repo_identity_check", return_value=AsyncMock()),
        patch.object(address_comments, "host_current_user", return_value="bot"),
        patch.object(address_comments, "_list_prs_to_check", return_value=[]),
        patch.object(address_comments, "Backend", _stopping_backend()) as be,
        pytest.raises(_Stop),
    ):
        await address_comments._run_locked(cfg)
    assert be.call_args.args[0] == "pi"
    assert be.call_args.kwargs["model"] == "m-address"


# -- the three runners with a backend factory ---------------------------------------------------------------------------


async def test_self_review_build_backend_uses_its_phase(tmp_path):
    scaffold = _scaffold()
    with patch.object(self_review, "Backend") as be:
        await self_review._build_backend(_cfg(tmp_path, _PHASES), scaffold.host, REPO, dict(scaffold.env))
    assert be.call_args.args[0] == "claude"
    assert be.call_args.kwargs["model"] == "m-self"


async def test_ci_fix_new_backend_uses_the_shared_phase(tmp_path):
    scaffold = _scaffold()
    resolution = start_phase(_cfg(tmp_path, _PHASES), "ci_fix")
    with patch.object(ci_fix, "Backend") as be:
        await ci_fix._new_backend(_cfg(tmp_path, _PHASES), scaffold.host, REPO, resolution)
    assert be.call_args.args[0] == "claude"
    assert be.call_args.kwargs["model"] == "m-ci"


def test_local_review_make_backend_uses_its_phase(tmp_path):
    with patch.object(local_address, "Backend") as be:
        local_address._make_backend(_cfg(tmp_path, _PHASES), max_retries=0, identity_check=None)
    assert be.call_args.args[0] == "pi"
    assert be.call_args.kwargs["model"] == "m-local"
    assert be.call_args.kwargs["max_retries"] == 0


async def test_without_phases_every_site_keeps_the_tool_backend_and_no_model(tmp_path):
    cfg = _cfg(tmp_path)
    scaffold = _scaffold()
    resolution = start_phase(cfg, "ci_fix")
    with patch.object(ci_fix, "Backend") as be:
        await ci_fix._new_backend(cfg, scaffold.host, REPO, resolution)
    assert (be.call_args.args[0], be.call_args.kwargs["model"]) == ("opencode", None)
    with patch.object(local_address, "Backend") as be:
        local_address._make_backend(cfg, identity_check=None)
    assert (be.call_args.args[0], be.call_args.kwargs["model"]) == ("opencode", None)


# -- start-of-run log ---------------------------------------------------------------------------------------------------


def test_start_phase_logs_the_resolution_once_at_info(tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        resolution = start_phase(_cfg(tmp_path, _PHASES), "ci_fix")
    assert resolution.model == "m-ci"
    messages = [r.getMessage() for r in caplog.records if r.name.endswith("phase_backend")]
    assert messages == ["phase ci_fix -> backend claude [model m-ci]"]
    assert all(r.levelno == logging.INFO for r in caplog.records)


async def test_runner_logs_its_phase_at_start(tmp_path, caplog):
    with (
        patch.object(focused_review, "open_host", return_value=_scaffold()),
        patch.object(focused_review, "host_current_user", return_value="bot"),
        patch.object(focused_review, "Backend", _stopping_backend()),
        caplog.at_level(logging.INFO),
        pytest.raises(_Stop),
    ):
        await focused_review._run_locked(_cfg(tmp_path, _PHASES))
    assert [r.getMessage() for r in caplog.records].count("phase focused_review -> backend pi [model m-focused]") == 1


# -- pre-flight ---------------------------------------------------------------------------------------------------------


def _unexpected_open_host():
    return patch(
        "dotharness.pr_review.runners.common.host_scaffold.open_host", side_effect=AssertionError("ran past pre-flight")
    )


_RUNNERS = [
    ("focused_review", focused_review, lambda c: focused_review._run_locked(c)),
    ("review", review_requested, lambda c: review_requested._run_locked(c, None)),
    ("self_review", self_review, lambda c: self_review._run_locked(c)),
    ("address_comments", address_comments, lambda c: address_comments._run_locked(c)),
    ("ci_fix", ci_fix, lambda c: ci_fix._run_locked(c, False, None)),
]


@pytest.mark.parametrize(("phase", "module", "call"), _RUNNERS, ids=[r[0] for r in _RUNNERS])
async def test_missing_binary_fails_before_any_work(tmp_path, phase, module, call):
    cfg = _cfg(tmp_path, {phase: {"backend": "claude"}}, backend="opencode")
    with (
        patch(_WHICH, side_effect=lambda exe, path=None: None if exe == "claude" else "/bin/stub"),
        patch.object(module, "open_host", side_effect=AssertionError("ran past pre-flight")),
        pytest.raises(ConfigError) as err,
    ):
        await call(cfg)
    message = str(err.value)
    assert phase in message
    assert "claude" in message
    assert "not found on PATH" in message


def test_local_review_missing_binary_raises_local_review_error(tmp_path):
    cfg = _cfg(tmp_path, {"local_review": {"backend": "pi"}})
    with (
        patch(_WHICH, side_effect=lambda exe, path=None: None if exe == "pi" else "/bin/stub"),
        patch.object(local_address, "Backend") as be,
        pytest.raises(LocalReviewError, match=r"local_review.*pi.*not found on PATH"),
    ):
        local_address._make_backend(cfg, identity_check=None)
    be.assert_not_called()


def test_missing_binary_does_not_fall_back_to_the_tool_backend(tmp_path):
    """Only the phase's backend is checked: an available tool backend does not rescue a missing phase backend."""
    seen = []

    def which(exe, path=None):
        seen.append(exe)
        return None if exe == "claude" else "/bin/stub"

    with patch(_WHICH, side_effect=which), pytest.raises(ConfigError):
        start_phase(_cfg(tmp_path, {"ci_fix": {"backend": "claude"}}), "ci_fix")
    assert seen == ["claude"]


def test_preflight_searches_path_prepend_first(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.harness.path_prepend = ["/opt/agents/bin"]
    with patch(_WHICH, return_value="/bin/stub") as which:
        start_phase(cfg, "review")
    assert which.call_args.kwargs["path"].startswith("/opt/agents/bin:")


def test_error_and_log_carry_no_environment_or_command(tmp_path, caplog):
    cfg = _cfg(tmp_path, {"review": {"backend": "claude"}})
    cfg.harness.env = {"SECRET_TOKEN": "s3cr3t"}
    with patch(_WHICH, return_value=None), pytest.raises(ConfigError) as err, caplog.at_level(logging.DEBUG):
        start_phase(cfg, "review")
    assert "s3cr3t" not in str(err.value)
    assert "s3cr3t" not in caplog.text
