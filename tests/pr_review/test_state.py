import json
from datetime import UTC, datetime

import pytest

from dotharness.pr_review import state

_T = datetime(2026, 1, 1, tzinfo=UTC)


def test_read_vibe_heal_defaults(tmp_xdg):
    result = state.read_vibe_heal_state("acme-frontend")
    assert result == {"version": 1, "reviewed_shas": {}, "last_main_sha": ""}


def test_write_then_read_vibe_heal(tmp_xdg):
    state.write_vibe_heal_state("acme-frontend", last_main_sha="abc123")
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["last_main_sha"] == "abc123"
    assert result["version"] == 1


def test_read_self_review_defaults(tmp_xdg):
    result = state.read_self_review_state("acme-frontend")
    assert result == {
        "version": 1,
        "reviewed_prs": [],
        "partial_reviews": {},
        "design_reviewed_prs": [],
        "traceability_reviewed_prs": [],
        "regret_reviewed_prs": [],
        "conventions_reviewed_prs": [],
    }


def test_write_then_read_self_review(tmp_xdg):
    state.write_self_review_state("acme-frontend", [1, 2, 3])
    result = state.read_self_review_state("acme-frontend")
    assert result["reviewed_prs"] == [1, 2, 3]


def test_atomic_write_no_tmp_left(tmp_xdg):
    state.write_vibe_heal_state("acme-frontend", last_main_sha="deadbeef")
    leftovers = list((tmp_xdg / "state" / "acme-frontend").glob("*.tmp"))
    assert leftovers == []


def test_delete_state_review_prs(tmp_xdg):
    state.record_reviewed_sha("acme-frontend", 10, "sha1", 1000.0)
    state.delete_state("acme-frontend", "review-prs")
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["reviewed_shas"] == {}  # reset to default


def test_delete_state_unknown_command_raises(tmp_xdg):
    with pytest.raises(ValueError, match="No state file"):
        state.delete_state("acme-frontend", "address-comments")


def test_write_last_main_sha_preserves_reviewed_shas(tmp_xdg):
    state.record_reviewed_sha("acme-frontend", 7, "sha7", 1000.0)
    state.write_vibe_heal_state("acme-frontend", last_main_sha="abc123")
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["reviewed_shas"] == {"7": {"sha": "sha7", "reviewed_at": 1000.0}}
    assert result["last_main_sha"] == "abc123"


def test_record_reviewed_sha_preserves_last_main_sha(tmp_xdg):
    state.write_vibe_heal_state("acme-frontend", last_main_sha="abc123")
    state.record_reviewed_sha("acme-frontend", 7, "sha7", 1000.0)
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["reviewed_shas"] == {"7": {"sha": "sha7", "reviewed_at": 1000.0}}
    assert result["last_main_sha"] == "abc123"


def test_get_reviewed_sha_returns_none_when_absent(tmp_xdg):
    assert state.get_reviewed_sha("acme-frontend", 99) is None


def test_get_reviewed_sha_returns_recorded_value(tmp_xdg):
    state.record_reviewed_sha("acme-frontend", 7, "sha7", 1000.0)
    assert state.get_reviewed_sha("acme-frontend", 7) == "sha7"


def test_record_reviewed_sha_overwrites_existing_entry(tmp_xdg):
    state.record_reviewed_sha("acme-frontend", 7, "sha7", 1000.0)
    state.record_reviewed_sha("acme-frontend", 7, "sha7-new", 2000.0)
    assert state.get_reviewed_sha("acme-frontend", 7) == "sha7-new"


def test_record_reviewed_sha_stores_reviewed_at(tmp_xdg):
    state.record_reviewed_sha("acme-frontend", 7, "sha7", 1234.5)
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["reviewed_shas"]["7"]["reviewed_at"] == 1234.5


def test_record_reviewed_sha_overwrites_reviewed_at(tmp_xdg):
    state.record_reviewed_sha("acme-frontend", 7, "sha7", 1000.0)
    state.record_reviewed_sha("acme-frontend", 7, "sha7-new", 2000.0)
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["reviewed_shas"]["7"]["reviewed_at"] == 2000.0


def test_prune_reviewed_shas_drops_closed_prs(tmp_xdg):
    state.record_reviewed_sha("acme-frontend", 7, "sha7", 1000.0)
    state.record_reviewed_sha("acme-frontend", 9, "sha9", 1000.0)
    state.prune_reviewed_shas("acme-frontend", {9})
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["reviewed_shas"] == {"9": {"sha": "sha9", "reviewed_at": 1000.0}}


def test_prune_reviewed_shas_no_op_when_nothing_changes(tmp_xdg):
    state.record_reviewed_sha("acme-frontend", 7, "sha7", 1000.0)
    state.prune_reviewed_shas("acme-frontend", {7})
    leftovers = list((tmp_xdg / "state" / "acme-frontend").glob("*.tmp"))
    assert leftovers == []
    assert state.read_vibe_heal_state("acme-frontend")["reviewed_shas"] == {"7": {"sha": "sha7", "reviewed_at": 1000.0}}


def test_read_vibe_heal_state_migrates_legacy_string_entries(tmp_xdg):
    import json

    path = tmp_xdg / "state" / "acme-frontend" / "vibe_heal.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "reviewed_shas": {"7": "legacy-sha"}, "last_main_sha": ""}))
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["reviewed_shas"] == {"7": {"sha": "legacy-sha", "reviewed_at": 0}}


def test_read_vibe_heal_state_defaults_missing_last_main_sha(tmp_xdg):
    import json

    path = tmp_xdg / "state" / "acme-frontend" / "vibe_heal.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "reviewed_shas": {}}))
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["last_main_sha"] == ""


def test_read_vibe_heal_state_defaults_missing_reviewed_shas(tmp_xdg):
    import json

    path = tmp_xdg / "state" / "acme-frontend" / "vibe_heal.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "last_main_sha": "abc"}))
    result = state.read_vibe_heal_state("acme-frontend")
    assert result["reviewed_shas"] == {}


def test_read_vibe_heal_corrupted_json_fallback(tmp_xdg, caplog):
    state_file = tmp_xdg / "state" / "acme-frontend" / "vibe_heal.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text('{"version": 1, "last_pr", }')
    result = state.read_vibe_heal_state("acme-frontend")
    assert result == {"version": 1, "reviewed_shas": {}, "last_main_sha": ""}
    assert "Corrupted state file" in caplog.text


def test_prune_self_review_state_drops_closed_prs(tmp_xdg):
    state.write_self_review_state("acme-frontend", [7, 9])
    state.prune_self_review_state("acme-frontend", {9})
    result = state.read_self_review_state("acme-frontend")
    assert result["reviewed_prs"] == [9]


def test_prune_self_review_state_drops_partial_reviews_too(tmp_xdg):
    state.set_partial_reviewed_files("acme-frontend", 7, ["a.py"])
    state.set_partial_reviewed_files("acme-frontend", 9, ["b.py"])
    state.prune_self_review_state("acme-frontend", {9})
    result = state.read_self_review_state("acme-frontend")
    assert result["partial_reviews"] == {"9": ["b.py"]}


def test_prune_self_review_state_no_op_when_nothing_changes(tmp_xdg, monkeypatch):
    state.write_self_review_state("acme-frontend", [7])
    calls = []
    monkeypatch.setattr(state, "atomic_write_text", lambda *a: calls.append(a))
    state.prune_self_review_state("acme-frontend", {7})
    assert calls == []
    assert state.read_self_review_state("acme-frontend")["reviewed_prs"] == [7]


def test_add_design_reviewed_pr_is_independent_of_reviewed_prs(tmp_xdg):
    # reviewed_prs is untouched by design_reviewed_prs — the two are tracked
    # separately so a design-pass retry never forces (or is forced by) the
    # per-file review's retry-from-scratch behavior.
    state.write_self_review_state("acme-frontend", [7])
    state.add_design_reviewed_pr("acme-frontend", 9)
    assert state.get_design_reviewed_prs("acme-frontend") == {9}
    assert state.read_self_review_state("acme-frontend")["reviewed_prs"] == [7]


def test_add_design_reviewed_pr_is_idempotent(tmp_xdg, monkeypatch):
    state.add_design_reviewed_pr("acme-frontend", 9)
    calls = []
    monkeypatch.setattr(state, "atomic_write_text", lambda *a: calls.append(a))
    state.add_design_reviewed_pr("acme-frontend", 9)
    assert calls == []
    assert state.get_design_reviewed_prs("acme-frontend") == {9}


def test_prune_self_review_state_drops_design_reviewed_prs_too(tmp_xdg):
    state.add_design_reviewed_pr("acme-frontend", 7)
    state.add_design_reviewed_pr("acme-frontend", 9)
    state.prune_self_review_state("acme-frontend", {9})
    assert state.get_design_reviewed_prs("acme-frontend") == {9}


def test_read_self_review_corrupted_json_fallback(tmp_xdg, caplog):
    state_file = tmp_xdg / "state" / "acme-frontend" / "self_review.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text('{"version": 1, "reviewed_prs": [1, 2')
    result = state.read_self_review_state("acme-frontend")
    assert result == {
        "version": 1,
        "reviewed_prs": [],
        "partial_reviews": {},
        "design_reviewed_prs": [],
        "traceability_reviewed_prs": [],
        "regret_reviewed_prs": [],
        "conventions_reviewed_prs": [],
    }
    assert "Corrupted state file" in caplog.text


def test_add_traceability_reviewed_pr_is_independent_of_other_state(tmp_xdg):
    state.write_self_review_state("acme-frontend", [7])
    state.add_design_reviewed_pr("acme-frontend", 8)
    state.add_traceability_reviewed_pr("acme-frontend", 9)
    assert state.get_traceability_reviewed_prs("acme-frontend") == {9}
    assert state.get_design_reviewed_prs("acme-frontend") == {8}
    assert state.read_self_review_state("acme-frontend")["reviewed_prs"] == [7]


def test_add_traceability_reviewed_pr_is_idempotent(tmp_xdg, monkeypatch):
    state.add_traceability_reviewed_pr("acme-frontend", 9)
    calls = []
    monkeypatch.setattr(state, "atomic_write_text", lambda *a: calls.append(a))
    state.add_traceability_reviewed_pr("acme-frontend", 9)
    assert calls == []
    assert state.get_traceability_reviewed_prs("acme-frontend") == {9}


def test_prune_self_review_state_drops_traceability_reviewed_prs_too(tmp_xdg):
    state.add_traceability_reviewed_pr("acme-frontend", 7)
    state.add_traceability_reviewed_pr("acme-frontend", 9)
    state.prune_self_review_state("acme-frontend", {9})
    assert state.get_traceability_reviewed_prs("acme-frontend") == {9}


def test_add_regret_reviewed_pr_is_independent_of_other_state(tmp_xdg):
    # regret_reviewed_prs is untouched by — and does not touch — the other three lists:
    # a regret-pass retry never forces (or is forced by) any other pass's retry.
    state.write_self_review_state("acme-frontend", [7])
    state.add_design_reviewed_pr("acme-frontend", 8)
    state.add_traceability_reviewed_pr("acme-frontend", 85)
    state.add_regret_reviewed_pr("acme-frontend", 9)
    assert state.get_regret_reviewed_prs("acme-frontend") == {9}
    assert state.get_design_reviewed_prs("acme-frontend") == {8}
    assert state.get_traceability_reviewed_prs("acme-frontend") == {85}
    assert state.read_self_review_state("acme-frontend")["reviewed_prs"] == [7]


def test_add_regret_reviewed_pr_is_idempotent(tmp_xdg, monkeypatch):
    state.add_regret_reviewed_pr("acme-frontend", 9)
    calls = []
    monkeypatch.setattr(state, "atomic_write_text", lambda *a: calls.append(a))
    state.add_regret_reviewed_pr("acme-frontend", 9)
    assert calls == []
    assert state.get_regret_reviewed_prs("acme-frontend") == {9}


def test_prune_self_review_state_drops_regret_reviewed_prs_too(tmp_xdg):
    state.add_regret_reviewed_pr("acme-frontend", 7)
    state.add_regret_reviewed_pr("acme-frontend", 9)
    state.prune_self_review_state("acme-frontend", {9})
    assert state.get_regret_reviewed_prs("acme-frontend") == {9}


# --- local-review: state reset, CLI, scheduler -------------------------------------------------

import subprocess  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402

from typer.testing import CliRunner  # noqa: E402

from dotharness.pr_review.cli import cli  # noqa: E402
from dotharness.pr_review.config import load_config  # noqa: E402


def _lr_config(tmp_path: Path, repo: Path, extra: str = "") -> Path:
    kd = tmp_path / "knowledge"
    (kd / "pr-review").mkdir(parents=True, exist_ok=True)
    for name in (
        "local-review-file.md",
        "local-review-summary.md",
        "local-review-design.md",
        "local-review-test-layers.md",
        "local-review-conventions.md",
    ):
        (kd / "pr-review" / name).write_text("T {OUTPUT_FILE}", encoding="utf-8")
    cfg = tmp_path / "lr.toml"
    cfg.write_text(
        f'[harness]\nknowledge_dir = "{kd}"\n[repo]\nworking_dir = "{repo}"\n'
        f'[local_review]\noutput_dir = "{tmp_path / "out"}"\n{extra}'
    )
    return cfg


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _make_repo(tmp_path: Path) -> Path:
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "base.txt").write_text("b")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "feature/x")
    (repo / "a.py").write_text("print(1)\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat")
    return repo


def test_state_reset_local_review_deletes_slug_dir_only(tmp_xdg, tmp_path):
    repo = _make_repo(tmp_path)
    cfg_path = _lr_config(tmp_path, repo)
    slug = load_config(cfg_path, require_repo_name=False).repo_slug
    out = tmp_path / "out"
    (out / slug / "feature" / "x" / "abc").mkdir(parents=True)
    (out / slug / "feature" / "x" / "abc" / "manifest.json").write_text("{}")
    (out / "other-slug").mkdir()
    r = CliRunner().invoke(cli, ["state", "reset", "local-review", "--config", str(cfg_path), "--yes"])
    assert r.exit_code == 0, r.output
    assert not (out / slug).exists()
    assert (out / "other-slug").is_dir()


def test_state_reset_local_review_prompt_names_dir_and_abort_keeps(tmp_xdg, tmp_path):
    repo = _make_repo(tmp_path)
    cfg_path = _lr_config(tmp_path, repo)
    slug = load_config(cfg_path, require_repo_name=False).repo_slug
    target = tmp_path / "out" / slug
    target.mkdir(parents=True)
    r = CliRunner().invoke(cli, ["state", "reset", "local-review", "--config", str(cfg_path)], input="n\n")
    assert r.exit_code != 0
    assert str(target) in r.output
    assert target.is_dir()


def test_state_reset_local_review_missing_dir_is_noop(tmp_xdg, tmp_path):
    repo = _make_repo(tmp_path)
    cfg_path = _lr_config(tmp_path, repo)
    r = CliRunner().invoke(cli, ["state", "reset", "local-review", "--config", str(cfg_path), "--yes"])
    assert r.exit_code == 0
    assert "Nothing to reset" in r.output


def test_state_reset_other_commands_unchanged(tmp_xdg, minimal_toml):
    state.record_reviewed_sha("acme-frontend", 10, "sha1", 1000.0)
    r = CliRunner().invoke(cli, ["state", "reset", "review-prs", "--config", str(minimal_toml), "--yes"])
    assert r.exit_code == 0
    assert state.read_vibe_heal_state("acme-frontend")["reviewed_shas"] == {}


class _StubBackend:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def run(self, prompt, cwd, opencode_dir=None, context=None):
        import re

        match = re.search(r"(/\S+\.md)", prompt)
        assert match
        out = Path(match.group(1))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("No findings.\n", encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "", "")


def test_local_review_cli_end_to_end_no_network(tmp_xdg, tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)  # no remotes
    cfg_path = _lr_config(tmp_path, repo)  # no repo.name
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # gh absent
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with patch("dotharness.pr_review.runners.local_review.address.Backend", _StubBackend):
        r = CliRunner().invoke(cli, ["run", "--config", str(cfg_path), "local-review"])
    assert r.exit_code == 0, r.output
    assert "per-file: 1/1 done" in r.output
    assert "summary: done" in r.output
    assert "design: done" in r.output
    assert "Base: main" in r.output
    assert "Head: " in r.output and "Review directory: " in r.output


def test_local_review_cli_precondition_failure_exits_nonzero(tmp_xdg, tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "a.py").write_text("dirty\n")
    cfg_path = _lr_config(tmp_path, repo)
    r = CliRunner().invoke(cli, ["run", "--config", str(cfg_path), "local-review"])
    assert r.exit_code != 0


def test_local_review_cli_nothing_to_review_exits_zero(tmp_xdg, tmp_path):
    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "main")
    cfg_path = _lr_config(tmp_path, repo)
    r = CliRunner().invoke(cli, ["run", "--config", str(cfg_path), "local-review"])
    assert r.exit_code == 0
    assert "Nothing to review" in r.output


def test_local_review_cli_failed_pass_exits_nonzero(tmp_xdg, tmp_path):
    repo = _make_repo(tmp_path)
    cfg_path = _lr_config(tmp_path, repo)

    class _Failing(_StubBackend):
        async def run(self, prompt, cwd, opencode_dir=None, context=None):
            return subprocess.CompletedProcess([], 1, "", "boom")

    with patch("dotharness.pr_review.runners.local_review.address.Backend", _Failing):
        r = CliRunner().invoke(cli, ["run", "--config", str(cfg_path), "local-review"])
    assert r.exit_code != 0
    assert "per-file: 0/1 done" in r.output


def test_cli_resolves_run_local_review_from_package_attribute(tmp_xdg, tmp_path):
    repo = _make_repo(tmp_path)
    cfg_path = _lr_config(tmp_path, repo)
    with patch("dotharness.pr_review.runners.local_review.run_local_review", return_value=0) as lr:
        r = CliRunner().invoke(cli, ["run", "--config", str(cfg_path), "local-review"])
    assert r.exit_code == 0, r.output
    lr.assert_called_once()  # fails if the patch no longer reaches where cli.py resolves the name


def test_local_review_not_in_run_all(tmp_xdg, minimal_toml):
    with (
        patch("dotharness.pr_review.runners.local_review.run_local_review") as lr,
        patch("dotharness.pr_review.runners.review_prs.run"),
        patch("dotharness.pr_review.runners.focused_review.run"),
        patch("dotharness.pr_review.runners.self_review.run"),
        patch("dotharness.pr_review.runners.review_requested.run"),
        patch("dotharness.pr_review.runners.address_comments.run"),
    ):
        CliRunner().invoke(cli, ["run", "--config", str(minimal_toml), "all"])
    lr.assert_not_called()


def test_schedule_accepts_local_review(tmp_xdg, minimal_toml):
    with patch("dotharness.pr_review.scheduler.install_cron") as install:
        r = CliRunner().invoke(
            cli, ["schedule", "install", "local-review", "--config", str(minimal_toml), "--every", "2h"]
        )
    assert r.exit_code == 0, r.output
    entry = install.call_args[0][0]
    assert entry.command == "local-review"
    assert "run --config" in entry.to_cron_line() and "local-review" in entry.to_cron_line()
    with patch("dotharness.pr_review.scheduler.uninstall_cron") as uninstall:
        r = CliRunner().invoke(cli, ["schedule", "uninstall", "local-review", "--config", str(minimal_toml)])
    assert r.exit_code == 0
    uninstall.assert_called_once()


def test_address_comments_state_round_trip_and_prune(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "XDG_DATA", tmp_path)
    state.record_replied_comment("acme-frontend", 1, "issue:10")
    state.record_replied_comment("acme-frontend", 1, "issue:10")
    state.record_replied_comment("acme-frontend", 2, "review:20")
    assert state.get_replied_comment_keys("acme-frontend", 1) == {"issue:10"}
    state.prune_address_comments_state("acme-frontend", {2})
    assert state.get_replied_comment_keys("acme-frontend", 1) == set()
    assert state.get_replied_comment_keys("acme-frontend", 2) == {"review:20"}


def test_prune_address_comments_state_with_empty_set_drops_everything(tmp_path, monkeypatch):
    # The state function itself prunes literally; callers (address_comments.run) must skip it when the
    # open-PR fetch fails, and prune against *all* open PRs rather than the author/assignee-filtered list.
    monkeypatch.setattr(state, "XDG_DATA", tmp_path)
    state.record_replied_comment("acme-frontend", 1, "issue:10")
    state.record_replied_comment("acme-frontend", 2, "review:20")
    state.prune_address_comments_state("acme-frontend", set())
    assert state.get_replied_comment_keys("acme-frontend", 1) == set()
    assert state.get_replied_comment_keys("acme-frontend", 2) == set()


def test_get_replied_comment_keys_returns_empty_for_corrupted_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "XDG_DATA", tmp_path)
    state.record_replied_comment("acme-frontend", 1, "issue:10")
    state._state_path("acme-frontend", state.ADDRESS_COMMENTS_FILE).write_text("{not json", encoding="utf-8")
    assert state.get_replied_comment_keys("acme-frontend", 1) == set()


@pytest.mark.parametrize("raw", ["[]", "null", '"x"', "{", b"\xff\xfe"])
@pytest.mark.parametrize(
    ("reader", "filename"),
    [
        (state.read_vibe_heal_state, "vibe_heal.json"),
        (state.read_self_review_state, "self_review.json"),
        (state.read_address_comments_state, "address_comments.json"),
    ],
)
def test_read_state_malformed_file_returns_defaults(tmp_xdg, reader, filename, raw):
    path = tmp_xdg / "state" / "acme-frontend" / filename
    path.parent.mkdir(parents=True)
    path.write_bytes(raw if isinstance(raw, bytes) else raw.encode())
    result = reader("acme-frontend")
    assert result["version"] == 1


def test_read_state_wrong_typed_fields_are_coerced(tmp_xdg):
    import json

    d = tmp_xdg / "state" / "acme-frontend"
    d.mkdir(parents=True)
    (d / "vibe_heal.json").write_text(json.dumps({"reviewed_shas": None, "last_main_sha": 5}))
    (d / "self_review.json").write_text(json.dumps({"reviewed_prs": {}, "partial_reviews": []}))
    (d / "address_comments.json").write_text(json.dumps({"replied": []}))
    assert state.read_vibe_heal_state("acme-frontend")["reviewed_shas"] == {}
    assert state.read_vibe_heal_state("acme-frontend")["last_main_sha"] == ""
    sr = state.read_self_review_state("acme-frontend")
    assert sr["reviewed_prs"] == [] and sr["partial_reviews"] == {}
    assert state.read_address_comments_state("acme-frontend")["replied"] == {}


def test_old_format_address_comments_file_loads_with_default_handled_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "XDG_DATA", tmp_path)
    d = tmp_path / "state" / "acme-frontend"
    d.mkdir(parents=True)
    (d / "address_comments.json").write_text(json.dumps({"version": 1, "replied": {"1": ["issue:10"]}}))
    data = state.read_address_comments_state("acme-frontend")
    assert data == {"version": 1, "replied": {"1": ["issue:10"]}, "handled_versions": {}}
    assert state.get_comment_watermark("acme-frontend", 1, "issue:issue-comment-5") is None


def test_record_handled_comment_counts_rounds_and_resets_on_new_rocket(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "XDG_DATA", tmp_path)
    key = "issue:issue-comment-5"
    v1, v2, v3 = (datetime(2026, 1, d, tzinfo=UTC) for d in (1, 2, 3))
    r1, r2 = datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 2, 2, tzinfo=UTC)
    state.record_handled_comment("acme-frontend", 1, key, v1, r1)
    state.record_handled_comment("acme-frontend", 1, key, v2, r1)
    wm = state.get_comment_watermark("acme-frontend", 1, key)
    assert wm == state.Watermark(version=v2, rounds=2, rocket_at=r1)
    assert wm.rounds_for(r1) == 2
    assert wm.rounds_for(r2) == 0
    state.record_handled_comment("acme-frontend", 1, key, v3, r2)
    assert state.get_comment_watermark("acme-frontend", 1, key) == state.Watermark(v3, 1, r2)
    # the replied shape is untouched
    assert state.get_replied_comment_keys("acme-frontend", 1) == set()


def test_watermark_is_stale_compares_edit_versions():
    t1, t2 = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
    wm = state.Watermark(t1, 1, None)
    assert not wm.is_stale(t1)
    assert wm.is_stale(t2)
    assert not wm.is_stale(None)
    assert state.Watermark(None, 1, None).is_stale(t1)  # unreadable stored version


def test_prune_address_comments_state_drops_handled_versions_of_closed_prs(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "XDG_DATA", tmp_path)
    state.record_handled_comment("acme-frontend", 1, "issue:issue-comment-5", _T, _T)
    state.record_handled_comment("acme-frontend", 2, "issue:issue-comment-6", _T, _T)
    state.prune_address_comments_state("acme-frontend", {2})
    assert state.get_comment_watermark("acme-frontend", 1, "issue:issue-comment-5") is None
    assert state.get_comment_watermark("acme-frontend", 2, "issue:issue-comment-6") is not None


def test_get_comment_watermark_tolerates_malformed_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "XDG_DATA", tmp_path)
    d = tmp_path / "state" / "acme-frontend"
    d.mkdir(parents=True)
    (d / "address_comments.json").write_text(
        json.dumps({"handled_versions": {"1": {"a": "oops", "b": {"version": "v", "rounds": "x"}}, "2": []}})
    )
    assert state.get_comment_watermark("acme-frontend", 1, "a") is None
    assert state.get_comment_watermark("acme-frontend", 1, "b") == state.Watermark(None, 0, None)
    assert state.get_comment_watermark("acme-frontend", 2, "a") is None


def test_bare_sha_last_main_sha_loads_without_corruption_log(tmp_xdg, caplog):
    path = tmp_xdg / "state" / "acme-frontend" / "vibe_heal.json"
    path.parent.mkdir(parents=True)
    legacy = "a" * 40
    path.write_text(json.dumps({"version": 1, "reviewed_shas": {}, "last_main_sha": legacy}))
    with caplog.at_level("WARNING"):
        result = state.read_vibe_heal_state("acme-frontend")
    assert result["last_main_sha"] == legacy
    assert "Corrupted" not in caplog.text


def test_composite_last_main_sha_round_trips(tmp_xdg):
    state.write_vibe_heal_state("acme-frontend", last_main_sha="develop@" + "b" * 40)
    assert state.read_vibe_heal_state("acme-frontend")["last_main_sha"] == "develop@" + "b" * 40


def test_add_conventions_reviewed_pr_is_independent_of_other_state(tmp_xdg):
    state.write_self_review_state("acme-frontend", [7])
    state.add_design_reviewed_pr("acme-frontend", 8)
    state.add_regret_reviewed_pr("acme-frontend", 85)
    state.add_conventions_reviewed_pr("acme-frontend", 9)
    got = state.get_conventions_reviewed_prs("acme-frontend")
    assert got == {9}
    assert isinstance(got, set)
    assert state.get_design_reviewed_prs("acme-frontend") == {8}
    assert state.get_regret_reviewed_prs("acme-frontend") == {85}
    assert state.read_self_review_state("acme-frontend")["reviewed_prs"] == [7]


def test_add_conventions_reviewed_pr_is_idempotent_and_sorted(tmp_xdg, monkeypatch):
    state.add_conventions_reviewed_pr("acme-frontend", 9)
    state.add_conventions_reviewed_pr("acme-frontend", 3)
    assert state.read_self_review_state("acme-frontend")["conventions_reviewed_prs"] == [3, 9]
    calls = []
    monkeypatch.setattr(state, "atomic_write_text", lambda *a: calls.append(a))
    state.add_conventions_reviewed_pr("acme-frontend", 9)
    assert calls == []


def test_prune_self_review_state_drops_conventions_reviewed_prs_too(tmp_xdg):
    state.add_conventions_reviewed_pr("acme-frontend", 7)
    state.add_conventions_reviewed_pr("acme-frontend", 9)
    result = state.prune_self_review_state("acme-frontend", {9})
    assert result["conventions_reviewed_prs"] == [9]
    assert state.get_conventions_reviewed_prs("acme-frontend") == {9}


def test_prune_detects_change_in_conventions_field_only(tmp_xdg, monkeypatch):
    state.write_self_review_state("acme-frontend", [9])
    state.add_conventions_reviewed_pr("acme-frontend", 7)
    state.add_conventions_reviewed_pr("acme-frontend", 9)
    calls = []
    real = state.atomic_write_text
    monkeypatch.setattr(state, "atomic_write_text", lambda *a: (calls.append(a), real(*a)))
    state.prune_self_review_state("acme-frontend", {9})
    assert len(calls) == 1
    calls.clear()
    state.prune_self_review_state("acme-frontend", {9})
    assert calls == []


def test_legacy_state_file_without_conventions_key_does_not_raise(tmp_xdg):
    state_file = tmp_xdg / "state" / "acme-frontend" / "self_review.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        '{"version": 1, "reviewed_prs": [1], "partial_reviews": {}, "design_reviewed_prs": [],'
        ' "traceability_reviewed_prs": [], "regret_reviewed_prs": []}'
    )
    assert state.get_conventions_reviewed_prs("acme-frontend") == set()
    assert state.prune_self_review_state("acme-frontend", {1})["conventions_reviewed_prs"] == []
    state.add_conventions_reviewed_pr("acme-frontend", 1)
    assert state.get_conventions_reviewed_prs("acme-frontend") == {1}


def test_add_quint_reviewed_pr_is_independent_of_other_state(tmp_xdg):
    state.write_self_review_state("acme-frontend", [7])
    state.add_design_reviewed_pr("acme-frontend", 8)
    state.add_conventions_reviewed_pr("acme-frontend", 85)
    state.add_quint_reviewed_pr("acme-frontend", 9)
    got = state.get_quint_reviewed_prs("acme-frontend")
    assert got == {9}
    assert isinstance(got, set)
    assert state.get_design_reviewed_prs("acme-frontend") == {8}
    assert state.get_conventions_reviewed_prs("acme-frontend") == {85}
    assert state.read_self_review_state("acme-frontend")["reviewed_prs"] == [7]


def test_add_quint_reviewed_pr_is_idempotent_and_sorted(tmp_xdg, monkeypatch):
    state.add_quint_reviewed_pr("acme-frontend", 9)
    state.add_quint_reviewed_pr("acme-frontend", 3)
    assert state.read_self_review_state("acme-frontend")["quint_reviewed_prs"] == [3, 9]
    calls = []
    monkeypatch.setattr(state, "atomic_write_text", lambda *a: calls.append(a))
    state.add_quint_reviewed_pr("acme-frontend", 9)
    assert calls == []


def test_prune_self_review_state_drops_quint_reviewed_prs_too(tmp_xdg, monkeypatch):
    state.write_self_review_state("acme-frontend", [9])
    state.add_quint_reviewed_pr("acme-frontend", 7)
    state.add_quint_reviewed_pr("acme-frontend", 9)
    calls = []
    real = state.atomic_write_text
    monkeypatch.setattr(state, "atomic_write_text", lambda *a: (calls.append(a), real(*a)))
    result = state.prune_self_review_state("acme-frontend", {9})
    assert result["quint_reviewed_prs"] == [9]
    assert len(calls) == 1
    assert state.get_quint_reviewed_prs("acme-frontend") == {9}


def test_quint_key_is_lazy_so_inactive_state_bytes_are_unchanged(tmp_xdg):
    state_file = tmp_xdg / "state" / "acme-frontend" / "self_review.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        '{"version": 1, "reviewed_prs": [1], "partial_reviews": {}, "design_reviewed_prs": [],'
        ' "traceability_reviewed_prs": [], "regret_reviewed_prs": [], "conventions_reviewed_prs": []}'
    )
    assert "quint_reviewed_prs" not in state.read_self_review_state("acme-frontend")
    assert state.get_quint_reviewed_prs("acme-frontend") == set()
    result = state.prune_self_review_state("acme-frontend", {1})
    assert "quint_reviewed_prs" not in result
    state.add_design_reviewed_pr("acme-frontend", 1)
    state.add_conventions_reviewed_pr("acme-frontend", 1)
    assert "quint_reviewed_prs" not in state_file.read_text()
    state.add_quint_reviewed_pr("acme-frontend", 1)
    assert state.get_quint_reviewed_prs("acme-frontend") == {1}


def test_quint_attempts_key_is_lazy_and_counts_per_pr(tmp_xdg):
    state_file = tmp_xdg / "state" / "acme-frontend" / "self_review.json"
    assert state.get_quint_attempts("acme-frontend", 5) == 0
    assert "quint_attempts" not in state.read_self_review_state("acme-frontend")
    state.write_self_review_state("acme-frontend", [5])
    assert "quint_attempts" not in state_file.read_text()
    assert state.increment_quint_attempts("acme-frontend", 5) == 1
    assert state.increment_quint_attempts("acme-frontend", 5) == 2
    assert state.increment_quint_attempts("acme-frontend", 6) == 1
    assert state.read_self_review_state("acme-frontend")["quint_attempts"] == {"5": 2, "6": 1}
    assert state.get_quint_attempts("acme-frontend", 5) == 2
    assert state.get_quint_attempts("acme-frontend", 9) == 0


def test_quint_attempts_ignores_a_wrong_shaped_value(tmp_xdg):
    state_file = tmp_xdg / "state" / "acme-frontend" / "self_review.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text('{"version": 1, "quint_attempts": [1, 2]}')
    assert state.get_quint_attempts("acme-frontend", 1) == 0
    assert state.prune_self_review_state("acme-frontend", {1})["quint_attempts"] == [1, 2]
    assert state.increment_quint_attempts("acme-frontend", 1) == 1


def test_prune_self_review_state_drops_quint_attempts_of_closed_prs(tmp_xdg):
    state.increment_quint_attempts("acme-frontend", 7)
    state.increment_quint_attempts("acme-frontend", 9)
    result = state.prune_self_review_state("acme-frontend", {9})
    assert result["quint_attempts"] == {"9": 1}
    assert state.get_quint_attempts("acme-frontend", 7) == 0


def test_attempts_key_stays_absent_when_pruning_a_file_without_it(tmp_xdg):
    state.write_self_review_state("acme-frontend", [1])
    assert "quint_attempts" not in state.prune_self_review_state("acme-frontend", {1})
