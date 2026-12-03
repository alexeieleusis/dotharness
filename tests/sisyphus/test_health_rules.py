from pathlib import Path

from dotharness.sisyphus.orchestrator_rules import (
    health_marker_resume_base,
    health_marker_text,
    vibe_heal_args,
    vibe_heal_failure_text,
)


def test_vibe_heal_args_without_env_file():
    assert vibe_heal_args(["fix", "a.py"], None) == ["vibe_heal", "fix", "a.py"]


def test_vibe_heal_args_appends_env_file():
    args = vibe_heal_args(["cleanup-pr", "--base-branch", "origin/main"], Path("/r/.env.vibeheal.self"))
    assert args == ["vibe_heal", "cleanup-pr", "--base-branch", "origin/main", "--env-file", "/r/.env.vibeheal.self"]


def test_vibe_heal_failure_text_tails_output():
    assert vibe_heal_failure_text("fix", 3, "  boom \n", "a.py") == "vibe_heal fix failed for a.py (exit 3): boom"


def test_marker_resume_base_when_current():
    assert health_marker_resume_base(health_marker_text("aaa", "bbb"), "bbb") == "aaa"


def test_marker_resume_base_stale_or_malformed():
    assert health_marker_resume_base(health_marker_text("aaa", "bbb"), "ccc") is None
    assert health_marker_resume_base("done\n", "bbb") is None
    assert health_marker_resume_base("", "bbb") is None
