import re
import subprocess
from importlib import resources
from pathlib import Path

import pytest

from dotharness.lock import working_dir_lock_key
from dotharness.pr_review.config import (
    CiFixConfig,
    ConfigError,
    HarnessSection,
    MergeConfig,
    PreCommand,
    QuintConfig,
    check_quint_availability,
    default_vibe_types_repo,
    load_config,
)


def test_load_minimal(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.repo.name == "acme/frontend"
    assert cfg.harness.backend == "opencode"


def test_defaults_applied(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.harness.backend_timeout_seconds == 900
    assert cfg.harness.host_token_cmd == "echo test-token"  # noqa: S105
    assert cfg.vibe_heal.enabled is False


def test_tilde_expanded_in_working_dir(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "~/dev/repo"
""")
    cfg = load_config(p)
    assert not str(cfg.repo.working_dir).startswith("~")


def test_tilde_expanded_in_knowledge_dir(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
knowledge_dir = "~/.harness/knowledge"
[repo]
name = "a/b"
working_dir = "/tmp"
""")
    cfg = load_config(p)
    assert not str(cfg.harness.knowledge_dir).startswith("~")


def test_tilde_expanded_in_review_knowledge_file(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
review_knowledge_file = "~/.harness/review-guide.md"
[repo]
name = "a/b"
working_dir = "/tmp"
""")
    cfg = load_config(p)
    assert cfg.harness.review_knowledge_file is not None
    assert not str(cfg.harness.review_knowledge_file).startswith("~")


def test_review_knowledge_file_defaults_to_none(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.harness.review_knowledge_file is None


def test_path_prepend_order_preserved(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[harness.path_prepend]
java = "/java/bin"
node = "/node/bin"
[repo]
name = "a/b"
working_dir = "/tmp"
""")
    cfg = load_config(p)
    assert cfg.harness.path_prepend == ["/java/bin", "/node/bin"]


def test_invalid_backend_raises(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
backend = "gpt4"
[repo]
name = "a/b"
working_dir = "/tmp"
""")
    with pytest.raises(ConfigError, match="backend"):
        load_config(p)


def test_opencode_dir_inside_working_dir_parses(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text(f"""
[harness]
[repo]
name = "a/b"
working_dir = "{tmp_path}"
opencode_dir = "{tmp_path}/plugins/foo"
""")
    cfg = load_config(p)
    assert cfg.repo.opencode_dir == tmp_path / "plugins/foo"


def test_opencode_dir_defaults_to_none(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.repo.opencode_dir is None


def test_opencode_dir_outside_working_dir_raises(tmp_path):
    p = tmp_path / ".harness.toml"
    other_dir = tmp_path.parent / "elsewhere"
    p.write_text(f"""
[harness]
[repo]
name = "a/b"
working_dir = "{tmp_path}"
opencode_dir = "{other_dir}"
""")
    with pytest.raises(ConfigError, match="opencode_dir"):
        load_config(p)


def test_missing_repo_name_raises(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
working_dir = "/tmp"
""")
    with pytest.raises(ConfigError, match=r"repo\.name"):
        load_config(p)


def test_missing_working_dir_raises(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
""")
    with pytest.raises(ConfigError, match=r"repo\.working_dir"):
        load_config(p)


def test_subdir_missing_path_raises(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[[repo.subdir]]
pre_commands = ["npm ci"]
""")
    with pytest.raises(ConfigError, match=r"repo\.subdir.*path"):
        load_config(p)


def test_subdirs_parsed(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[[repo.subdir]]
path = "."
pre_commands = ["pnpm install"]
coverage = true
timeout = 300
""")
    cfg = load_config(p)
    assert len(cfg.repo.subdirs) == 1
    assert cfg.repo.subdirs[0].coverage is True
    assert cfg.repo.subdirs[0].pre_commands == [PreCommand(cmd="pnpm install")]


def _load_subdir_env_file(tmp_path, line):
    p = tmp_path / ".harness.toml"
    p.write_text(f"""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[[repo.subdir]]
path = "."
{line}
""")
    return load_config(p).repo.subdirs[0].env_file


def test_subdir_env_file_absent(tmp_path):
    assert _load_subdir_env_file(tmp_path, "") is None


def test_subdir_env_file_tilde_expanded(tmp_path):
    assert _load_subdir_env_file(tmp_path, 'env_file = "~/x.env"') == str(Path("~/x.env").expanduser())


def test_subdir_env_file_relative_unchanged(tmp_path):
    assert _load_subdir_env_file(tmp_path, 'env_file = ".env.local"') == ".env.local"


def test_subdir_env_file_absolute_unchanged(tmp_path):
    assert _load_subdir_env_file(tmp_path, 'env_file = "/abs/x.env"') == "/abs/x.env"


def test_subdir_env_file_non_string_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"repo\.subdir\[\]\.env_file"):
        _load_subdir_env_file(tmp_path, "env_file = 5")


def test_subdir_env_file_empty_is_none(tmp_path):
    assert _load_subdir_env_file(tmp_path, 'env_file = ""') is None


def test_subdir_env_file_whitespace_is_none(tmp_path):
    assert _load_subdir_env_file(tmp_path, 'env_file = "   "') is None


def test_subdir_pre_commands_table_form(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[[repo.subdir]]
path = "."
pre_commands = [
  { cmd = "poetry install", critical = true },
  { cmd = "pnpm ci" },
  "npm ci",
]
""")
    cfg = load_config(p)
    assert cfg.repo.subdirs[0].pre_commands == [
        PreCommand(cmd="poetry install", critical=True),
        PreCommand(cmd="pnpm ci", critical=False),
        PreCommand(cmd="npm ci", critical=False),
    ]


def test_pre_command_missing_cmd_raises(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[[repo.subdir]]
path = "."
pre_commands = [
  { critical = true },
]
""")
    with pytest.raises(ConfigError, match="cmd"):
        load_config(p)


def test_repo_slug(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.repo_slug == "acme-frontend"


def test_lock_key_delegates_to_working_dir_lock_key(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.lock_key == working_dir_lock_key(cfg.repo_slug, cfg.repo.working_dir)


def test_focused_review_defaults(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.focused_review.enabled is False
    assert cfg.vibe_types_repo == default_vibe_types_repo()
    assert cfg.vibe_types_repo.parts[-2:] == ("vendor", "vibe-types")


def test_focused_review_parsed(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[focused_review]
enabled = true
vibe_types_repo = "~/custom/vibe-types"
""")
    cfg = load_config(p)
    assert cfg.focused_review.enabled is True
    assert not str(cfg.vibe_types_repo).startswith("~")
    assert str(cfg.vibe_types_repo).endswith("custom/vibe-types")


def test_vibe_types_repo_top_level_parsed_and_wins_over_legacy(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
vibe_types_repo = "~/top/vibe-types"

[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[focused_review]
vibe_types_repo = "~/legacy/vibe-types"
""")
    cfg = load_config(p)
    assert not str(cfg.vibe_types_repo).startswith("~")
    assert str(cfg.vibe_types_repo).endswith("top/vibe-types")


def test_vibe_types_repo_default_falls_back_to_home_when_checkout_unlocatable(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("dotharness.vibe_heal.ai_tools.external_docs.default_vibe_types_checkout", lambda: None)
    assert load_config(_write_min(tmp_path)).vibe_types_repo == home / ".harness" / "vendor" / "vibe-types"


def test_address_comments_defaults(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.address_comments.enabled is True
    assert cfg.address_comments.trusted_commenters == "*"


def test_address_comments_disabled(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[address_comments]
enabled = false
""")
    cfg = load_config(p)
    assert cfg.address_comments.enabled is False


def test_min_reanalysis_interval_hours_default(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.vibe_heal.min_reanalysis_interval_hours == 24.0


def test_min_reanalysis_interval_hours_parsed(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[vibe_heal]
min_reanalysis_interval_hours = 6
""")
    cfg = load_config(p)
    assert cfg.vibe_heal.min_reanalysis_interval_hours == 6


def test_address_comments_parsed(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[address_comments]
trusted_commenters = ["alice", "bob"]
""")
    cfg = load_config(p)
    assert cfg.address_comments.trusted_commenters == ["alice", "bob"]


def test_regret_review_defaults(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.regret_review.enabled is False
    assert cfg.regret_review.max_diff_lines == 50
    assert cfg.regret_review.authors == "*"
    assert cfg.regret_review.regret_review_timeout == 300


def test_regret_review_parsed(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[regret_review]
enabled = true
max_diff_lines = 120
authors = ["alice", "bob"]
regret_review_timeout = 900
""")
    cfg = load_config(p)
    assert cfg.regret_review.enabled is True
    assert cfg.regret_review.max_diff_lines == 120
    assert cfg.regret_review.authors == ["alice", "bob"]
    assert cfg.regret_review.regret_review_timeout == 900


def test_malformed_toml_raises_config_error(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text("""
[harness]
backend = "opencode"
[repo
name = "a/b"
""")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_config(p)


_NO_NAME_TOML = """
[harness]
[repo]
working_dir = "{wd}"
{extra}
"""


def _write_no_name(tmp_path, wd=None, extra=""):
    p = tmp_path / ".harness.toml"
    p.write_text(_NO_NAME_TOML.format(wd=wd or tmp_path, extra=extra))
    return p


def test_missing_repo_name_still_raises_by_default(tmp_path):
    with pytest.raises(ConfigError, match=r"repo\.name is required"):
        load_config(_write_no_name(tmp_path))


def test_require_repo_name_false_allows_missing_name(tmp_path):
    cfg = load_config(_write_no_name(tmp_path), require_repo_name=False)
    assert cfg.repo.name == ""
    assert cfg.repo.name_provided is False


def test_working_dir_still_required_when_name_optional(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text('[harness]\n[repo]\nname = "a/b"\n')
    with pytest.raises(ConfigError, match=r"repo\.working_dir is required"):
        load_config(p, require_repo_name=False)


def test_repo_slug_uses_name_when_present(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.repo.name_provided is True
    assert cfg.repo_slug == "acme-frontend"


def test_repo_slug_fallback_matches_state_regex_and_is_stable(tmp_path):
    wd = tmp_path / "my weird repo!"
    wd.mkdir()
    cfg = load_config(_write_no_name(tmp_path, wd=wd), require_repo_name=False)
    slug = cfg.repo_slug
    assert re.fullmatch(r"[a-zA-Z0-9._-]+", slug)
    assert re.fullmatch(r"my-weird-repo-[0-9a-f]{8}", slug)
    assert slug == cfg.repo_slug
    assert slug == load_config(_write_no_name(tmp_path, wd=wd), require_repo_name=False).repo_slug


def test_repo_slug_fallback_differs_per_path(tmp_path):
    a = tmp_path / "a" / "repo"
    b = tmp_path / "b" / "repo"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    slug_a = load_config(_write_no_name(tmp_path, wd=a), require_repo_name=False).repo_slug
    slug_b = load_config(_write_no_name(tmp_path, wd=b), require_repo_name=False).repo_slug
    assert slug_a != slug_b


def test_local_review_section_parsed(tmp_path):
    p = _write_no_name(tmp_path, extra="")
    p.write_text(p.read_text() + '\n[local_review]\nbase = "main"\noutput_dir = "~/reviews"\n')
    cfg = load_config(p, require_repo_name=False)
    assert cfg.local_review.base == "main"
    assert cfg.local_review.output_dir == "~/reviews"


def test_local_review_absent_yields_empty_config(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.local_review.base is None
    assert cfg.local_review.output_dir is None


@pytest.mark.parametrize("bad", ["..", ".", "a b", "a;b"])
def test_invalid_repo_name_rejected(tmp_path, bad):
    p = tmp_path / ".harness.toml"
    p.write_text(f'[harness]\n[repo]\nname = "{bad}"\nworking_dir = "{tmp_path}"\n')
    with pytest.raises(ConfigError, match=r"Invalid repo\.name"):
        load_config(p)
    with pytest.raises(ConfigError, match=r"Invalid repo\.name"):
        load_config(p, require_repo_name=False)


def _auto_approve_toml(tmp_path, body: str):
    p = tmp_path / ".harness.toml"
    p.write_text(f'[harness]\n[repo]\nname = "a/b"\nworking_dir = "/tmp"\n\n[auto_approve]\n{body}\n')
    return p


def test_auto_approve_defaults(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.auto_approve.enabled is False
    assert cfg.auto_approve.viewed_max_lines == 75
    assert cfg.auto_approve.approve_max_lines == 500


def test_auto_approve_parsed(tmp_path):
    cfg = load_config(_auto_approve_toml(tmp_path, "enabled = true\nviewed_max_lines = 10\napprove_max_lines = 20"))
    assert cfg.auto_approve.enabled is True
    assert cfg.auto_approve.viewed_max_lines == 10
    assert cfg.auto_approve.approve_max_lines == 20


def test_auto_approve_zero_accepted(tmp_path):
    cfg = load_config(_auto_approve_toml(tmp_path, "viewed_max_lines = 0\napprove_max_lines = 0"))
    assert cfg.auto_approve.viewed_max_lines == 0
    assert cfg.auto_approve.approve_max_lines == 0


@pytest.mark.parametrize("field_name", ["viewed_max_lines", "approve_max_lines"])
@pytest.mark.parametrize("bad", ["true", "-1", '"75"', "7.5"])
def test_auto_approve_bad_int_names_field(tmp_path, field_name, bad):
    with pytest.raises(ConfigError, match=rf"auto_approve\.{field_name}"):
        load_config(_auto_approve_toml(tmp_path, f"{field_name} = {bad}"))


@pytest.mark.parametrize("bad", ['"yes"', "1"])
def test_auto_approve_enabled_non_bool_rejected(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"auto_approve\.enabled"):
        load_config(_auto_approve_toml(tmp_path, f"enabled = {bad}"))


def _section_toml(tmp_path, section: str, body: str):
    p = tmp_path / ".harness.toml"
    p.write_text(f'[harness]\n[repo]\nname = "a/b"\nworking_dir = "/tmp"\n\n[{section}]\n{body}\n')
    return p


def _ci_fix_toml(tmp_path, body: str):
    return _section_toml(tmp_path, "ci_fix", body)


def _merge_toml(tmp_path, body: str):
    return _section_toml(tmp_path, "merge", body)


def test_ci_fix_and_merge_defaults_when_absent(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.ci_fix == CiFixConfig()
    assert cfg.merge == MergeConfig()
    assert cfg.ci_fix.enabled is False
    assert cfg.ci_fix.max_fix_attempts == 3
    assert cfg.merge.enabled is False
    assert cfg.merge.require_all_files_viewed is True
    assert cfg.merge.max_changed_lines == 500
    assert cfg.auto_approve.approve_max_lines == 500


def test_ci_fix_defaults_when_empty(tmp_path):
    assert load_config(_ci_fix_toml(tmp_path, "")).ci_fix == CiFixConfig()


def test_merge_defaults_when_empty(tmp_path):
    assert load_config(_merge_toml(tmp_path, "")).merge == MergeConfig()


def test_ci_fix_parsed(tmp_path):
    cfg = load_config(_ci_fix_toml(tmp_path, "enabled = true\nmax_fix_attempts = 5"))
    assert cfg.ci_fix == CiFixConfig(enabled=True, max_fix_attempts=5)


def test_merge_parsed(tmp_path):
    cfg = load_config(
        _merge_toml(tmp_path, "enabled = true\nrequire_all_files_viewed = false\nmax_changed_lines = 120")
    )
    assert cfg.merge == MergeConfig(enabled=True, require_all_files_viewed=False, max_changed_lines=120)


def test_ci_fix_unknown_key_named(tmp_path):
    with pytest.raises(ConfigError, match=r"ci_fix\.bogus"):
        load_config(_ci_fix_toml(tmp_path, "bogus = 1"))


def test_merge_unknown_key_named(tmp_path):
    with pytest.raises(ConfigError, match=r"merge\.bogus"):
        load_config(_merge_toml(tmp_path, "bogus = 1"))


@pytest.mark.parametrize("bad", ['"yes"', "1", "0"])
def test_ci_fix_enabled_non_bool_rejected(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"ci_fix\.enabled"):
        load_config(_ci_fix_toml(tmp_path, f"enabled = {bad}"))


@pytest.mark.parametrize("key", ["enabled", "require_all_files_viewed"])
@pytest.mark.parametrize("bad", ['"yes"', "1", "0"])
def test_merge_bool_keys_non_bool_rejected(tmp_path, key, bad):
    with pytest.raises(ConfigError, match=rf"merge\.{key}"):
        load_config(_merge_toml(tmp_path, f"{key} = {bad}"))


@pytest.mark.parametrize("bad", ["0", "-1", "true", "false", "2.5", '"3"'])
def test_ci_fix_max_fix_attempts_invalid(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"ci_fix\.max_fix_attempts"):
        load_config(_ci_fix_toml(tmp_path, f"max_fix_attempts = {bad}"))


@pytest.mark.parametrize("bad", ["0", "-1", "true", "false", "2.5", '"3"'])
def test_merge_max_changed_lines_invalid(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"merge\.max_changed_lines"):
        load_config(_merge_toml(tmp_path, f"max_changed_lines = {bad}"))


# --- [address_comments] push cadence keys -------------------------------------------------------------------------


def _ac_toml(tmp_path, body: str):
    return _section_toml(tmp_path, "address_comments", body)


def test_address_comments_push_defaults(minimal_toml):
    ac = load_config(minimal_toml).address_comments
    assert ac.push_every_commits == 0
    assert ac.push_every_minutes == 60
    assert ac.push_wait_for_ci is False
    assert ac.push_on_cancel is False
    assert ac.enabled is True
    assert ac.trusted_commenters == "*"


def test_address_comments_push_values_parsed(tmp_path):
    body = 'push_every_commits = 5\npush_every_minutes = 15\npush_wait_for_ci = true\npush_on_cancel = true\ntrusted_commenters = ["a"]'
    ac = load_config(_ac_toml(tmp_path, body)).address_comments
    assert (ac.push_every_commits, ac.push_every_minutes) == (5, 15)
    assert ac.push_wait_for_ci is True
    assert ac.push_on_cancel is True
    assert ac.trusted_commenters == ["a"]


def test_address_comments_zero_accepted(tmp_path):
    ac = load_config(_ac_toml(tmp_path, "push_every_commits = 0\npush_every_minutes = 0")).address_comments
    assert ac.push_every_commits == 0
    assert ac.push_every_minutes == 0


@pytest.mark.parametrize("key", ["push_every_commits", "push_every_minutes"])
@pytest.mark.parametrize("bad", ["-1", "true", "false", "2.5", '"3"'])
def test_address_comments_int_keys_invalid(tmp_path, key, bad):
    with pytest.raises(ConfigError, match=rf"address_comments\.{key} must be a non-negative integer"):
        load_config(_ac_toml(tmp_path, f"{key} = {bad}"))


@pytest.mark.parametrize("key", ["enabled", "push_wait_for_ci", "push_on_cancel"])
@pytest.mark.parametrize("bad", ["1", '"yes"', "0"])
def test_address_comments_bool_keys_invalid(tmp_path, key, bad):
    with pytest.raises(ConfigError, match=rf"address_comments\.{key} must be a boolean"):
        load_config(_ac_toml(tmp_path, f"{key} = {bad}"))


def test_address_comments_unknown_key_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"address_comments\.bogus is not a recognized key"):
        load_config(_ac_toml(tmp_path, "bogus = 1"))


def test_ci_fix_zero_still_positive_integer_error(tmp_path):
    with pytest.raises(ConfigError, match=r"ci_fix\.max_fix_attempts must be a positive integer"):
        load_config(_ci_fix_toml(tmp_path, "max_fix_attempts = 0"))


def test_process_pr_context_push_field_defaults():
    import dataclasses

    from dotharness.pr_review.runners.address_comments import _ProcessPrContext

    defaults = {f.name: f.default for f in dataclasses.fields(_ProcessPrContext)}
    assert defaults["push_every_commits"] == 0
    assert defaults["push_every_minutes"] == 60
    assert defaults["push_wait_for_ci"] is False
    assert defaults["push_on_cancel"] is False


# --- packaging-sensitive path defaults (D-7, D-10) ---------------------------------------------------------------


def _write_min(tmp_path, harness_body=""):
    p = tmp_path / ".harness.toml"
    p.write_text(f'[harness]\n{harness_body}\n[repo]\nname = "a/b"\nworking_dir = "/tmp"\n')
    return p


def test_knowledge_dir_defaults_to_home_dir_when_it_exists(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".harness" / "knowledge").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    cfg = load_config(_write_min(tmp_path))
    assert cfg.harness.knowledge_dir == home / ".harness" / "knowledge"
    assert HarnessSection().knowledge_dir == home / ".harness" / "knowledge"


def test_knowledge_dir_falls_back_to_packaged_knowledge_when_home_dir_missing(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    expected = Path(str(resources.files("dotharness") / "knowledge"))
    cfg = load_config(_write_min(tmp_path))
    assert cfg.harness.knowledge_dir == expected
    assert HarnessSection().knowledge_dir == expected
    assert (cfg.harness.knowledge_dir / "pr-review" / "review-file.md").is_file()


def test_explicit_knowledge_dir_is_never_replaced_by_the_fallback(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cfg = load_config(_write_min(tmp_path, 'knowledge_dir = "~/.harness/knowledge"'))
    assert cfg.harness.knowledge_dir == home / ".harness" / "knowledge"
    assert not cfg.harness.knowledge_dir.exists()


def test_vibe_types_repo_default_is_resolver_default(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "dotharness.vibe_heal.ai_tools.external_docs.default_vibe_types_checkout", lambda: tmp_path / "vt"
    )
    assert load_config(_write_min(tmp_path)).vibe_types_repo == tmp_path / "vt"


async def test_fetch_pr_comments_uses_per_call_output_file_not_shared_cache(tmp_path, monkeypatch):
    # The shared ~/.harness/cache/pr-<n>-comments.json has no repo component, so two repos with the same
    # PR number could read each other's comments. fetch_pr_comments must pass its own --output file.
    import json
    import subprocess

    from dotharness.pr_review.runners import common

    monkeypatch.setenv("HOME", str(tmp_path))
    shared = tmp_path / ".harness" / "cache" / "pr-12-comments.json"
    shared.parent.mkdir(parents=True)
    shared.write_text(json.dumps({"inline_comments": [{"id": "OTHER_REPO"}]}))
    seen = {}

    async def fake_run_cmd(cmd, **_kwargs):
        out = Path(cmd[cmd.index("--output") + 1])
        seen["out"] = out
        out.write_text(json.dumps({"inline_comments": [{"id": "MINE"}]}))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(common.comment_cache, "run_cmd", fake_run_cmd)
    comments = await common.fetch_pr_comments(12, Path("pr-comments.py"), str(tmp_path), {})
    assert [c["id"] for c in comments] == ["MINE"]
    assert seen["out"] != shared
    assert not seen["out"].exists()  # temp dir cleaned up


def _write(tmp_path, harness_body):
    p = tmp_path / ".harness.toml"
    p.write_text(f'[harness]\n{harness_body}\n[repo]\nname = "a/b"\nworking_dir = "/tmp"\n')
    return p


def test_host_keys_default_to_absent(tmp_path):
    h = load_config(_write(tmp_path, "")).harness
    assert (h.host, h.host_options, h.host_token_cmd) == (None, {}, None)


def test_host_keys_loaded(tmp_path):
    h = load_config(_write(tmp_path, 'host = "examplehost"\n[harness.host_options]\nregion = "x"')).harness
    assert h.host == "examplehost"
    assert h.host_options == {"region": "x"}


def test_host_token_cmd_loaded(tmp_path):
    assert load_config(_write(tmp_path, 'host_token_cmd = "new"')).harness.host_token_cmd == "new"  # noqa: S105


@pytest.mark.parametrize("extra", ["", '\nhost_token_cmd = "new"'])
def test_gh_token_cmd_is_removed_and_names_host_token_cmd(tmp_path, extra):
    with pytest.raises(ConfigError, match=r"gh_token_cmd.*removed.*host_token_cmd"):
        load_config(_write(tmp_path, 'gh_token_cmd = "old"' + extra))


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ("host = 3", "harness.host"),
        ("host_options = 3", "harness.host_options"),
        ("host_token_cmd = 3", "harness.host_token_cmd"),
    ],
)
def test_host_keys_type_validated(tmp_path, body, key):
    with pytest.raises(ConfigError, match=key):
        load_config(_write(tmp_path, body))


def test_test_layer_review_defaults(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.test_layer_review.enabled is True


def test_test_layer_review_explicit_false(tmp_path):
    cfg = load_config(_section_toml(tmp_path, "test_layer_review", "enabled = false"))
    assert cfg.test_layer_review.enabled is False


@pytest.mark.parametrize("bad", ['"no"', "0"])
def test_test_layer_review_enabled_non_bool_rejected(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"test_layer_review\.enabled"):
        load_config(_section_toml(tmp_path, "test_layer_review", f"enabled = {bad}"))


def _toml_with_base(minimal_toml, value_line: str):
    minimal_toml.write_text(minimal_toml.read_text() + value_line + "\n")
    return minimal_toml


def test_base_branch_parsed(minimal_toml):
    cfg = load_config(_toml_with_base(minimal_toml, 'base_branch = "develop"'))
    assert cfg.repo.base_branch == "develop"


@pytest.mark.parametrize("line", ["", 'base_branch = ""', 'base_branch = "   "'])
def test_base_branch_unset_is_none(minimal_toml, line):
    assert load_config(_toml_with_base(minimal_toml, line)).repo.base_branch is None


def test_base_branch_is_stripped(minimal_toml):
    cfg = load_config(_toml_with_base(minimal_toml, 'base_branch = "  develop "'))
    assert cfg.repo.base_branch == "develop"


@pytest.mark.parametrize("value", ["origin/develop", "refs/heads/develop"])
def test_base_branch_non_short_name_rejected(minimal_toml, value):
    with pytest.raises(ConfigError, match=r"repo\.base_branch.*" + re.escape(value)):
        load_config(_toml_with_base(minimal_toml, f'base_branch = "{value}"'))


def test_base_branch_non_string_rejected(minimal_toml):
    with pytest.raises(ConfigError, match=r"repo\.base_branch"):
        load_config(_toml_with_base(minimal_toml, "base_branch = 5"))


@pytest.mark.parametrize("bad", ["-f", "--upload-pack=x", "a b", "a..b", "x:y", "a\\tb", "a/", "x.lock"])
def test_base_branch_invalid_ref_rejected(minimal_toml, bad):
    with pytest.raises(ConfigError, match=r"repo\.base_branch"):
        load_config(_toml_with_base(minimal_toml, f'base_branch = "{bad}"'))


def test_base_branch_with_slash_accepted(minimal_toml):
    cfg = load_config(_toml_with_base(minimal_toml, 'base_branch = "release/1.2_x"'))
    assert cfg.repo.base_branch == "release/1.2_x"


@pytest.mark.parametrize("value", ["release/1.0", "feature/x"])
def test_base_branch_common_slashed_names_returned_verbatim(minimal_toml, value):
    cfg = load_config(_toml_with_base(minimal_toml, f'base_branch = "{value}"'))
    assert cfg.repo.base_branch == value


@pytest.mark.parametrize("value", ["upstream/develop", "heads/develop"])
def test_base_branch_other_remote_like_prefix_is_treated_as_branch_name(minimal_toml, value):
    # Intentional: only `origin/` and `refs/` are rejected. `upstream/develop` or
    # `heads/develop` cannot be told apart from a legitimate slashed branch name
    # (e.g. `feature/x`), so they are accepted as short names and returned verbatim.
    cfg = load_config(_toml_with_base(minimal_toml, f'base_branch = "{value}"'))
    assert cfg.repo.base_branch == value


def test_convention_docs_defaults(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.convention_docs.enabled is True
    assert cfg.convention_docs.max_chars == 20000


def test_convention_docs_parsed(tmp_path):
    cfg = load_config(_section_toml(tmp_path, "convention_docs", "enabled = false\nmax_chars = 5000"))
    assert cfg.convention_docs.enabled is False
    assert cfg.convention_docs.max_chars == 5000


@pytest.mark.parametrize("bad", ['"no"', "0"])
def test_convention_docs_enabled_non_bool_rejected(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"convention_docs\.enabled"):
        load_config(_section_toml(tmp_path, "convention_docs", f"enabled = {bad}"))


@pytest.mark.parametrize("bad", ['"big"', "1.5", "true", "0", "-1"])
def test_convention_docs_max_chars_bad_rejected(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"convention_docs\.max_chars"):
        load_config(_section_toml(tmp_path, "convention_docs", f"max_chars = {bad}"))


def test_convention_docs_unknown_key_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"convention_docs\.bogus"):
        load_config(_section_toml(tmp_path, "convention_docs", "bogus = 1"))


def test_extra_convention_docs_parsed(minimal_toml):
    cfg = load_config(_toml_with_base(minimal_toml, 'extra_convention_docs = ["docs/a.md", "docs/b.md"]'))
    assert cfg.repo.extra_convention_docs == ["docs/a.md", "docs/b.md"]


@pytest.mark.parametrize("line", ["", "extra_convention_docs = []"])
def test_extra_convention_docs_missing_or_empty(minimal_toml, line):
    assert load_config(_toml_with_base(minimal_toml, line)).repo.extra_convention_docs == []


@pytest.mark.parametrize("line", ['extra_convention_docs = "a.md"', "extra_convention_docs = 3"])
def test_extra_convention_docs_non_list_rejected(minimal_toml, line):
    with pytest.raises(ConfigError, match=r"repo\.extra_convention_docs"):
        load_config(_toml_with_base(minimal_toml, line))


def test_extra_convention_docs_non_string_element_rejected(minimal_toml):
    with pytest.raises(ConfigError, match=r"repo\.extra_convention_docs"):
        load_config(_toml_with_base(minimal_toml, 'extra_convention_docs = ["a.md", 3]'))


def _toml_with_harness_line(minimal_toml, line):
    text = minimal_toml.read_text().replace("[harness]\n", f"[harness]\n{line}\n", 1)
    minimal_toml.write_text(text)
    return minimal_toml


def test_disclaimer_defaults_to_true(minimal_toml):
    assert load_config(minimal_toml).harness.disclaimer is True


def test_disclaimer_false(minimal_toml):
    cfg = load_config(_toml_with_harness_line(minimal_toml, "disclaimer = false"))
    assert cfg.harness.disclaimer is False


def test_disclaimer_true(minimal_toml):
    assert load_config(_toml_with_harness_line(minimal_toml, "disclaimer = true")).harness.disclaimer is True


@pytest.mark.parametrize("raw", ['"no"', "0", "1"])
def test_disclaimer_non_boolean_rejected(minimal_toml, raw):
    path = _toml_with_harness_line(minimal_toml, f"disclaimer = {raw}")
    with pytest.raises(ConfigError, match=r"harness\.disclaimer must be a boolean, got"):
        load_config(path)


@pytest.mark.parametrize(("line", "expected"), [("", True), ("disclaimer = false", False)])
def test_host_selection_carries_disclaimer(minimal_toml, line, expected):
    from dotharness.pr_review.runners.common import host_selection

    cfg = load_config(_toml_with_harness_line(minimal_toml, line))
    assert host_selection(cfg).disclaimer is expected


@pytest.mark.parametrize(("line", "expected"), [("", True), ("disclaimer = false", False)])
def test_build_host_passes_disclaimer(minimal_toml, line, expected, mocker):
    from dotharness.pr_review import cli

    create = mocker.patch.object(cli, "create_code_host")
    cli._build_host(load_config(_toml_with_harness_line(minimal_toml, line)))
    assert create.call_args.args[0].disclaimer is expected


# --- [harness.phases.<phase>] ---------------------------------------------------------------------------------------

_PHASE_KEYS = ("review", "focused_review", "self_review", "address_comments", "ci_fix", "local_review")


def _phase_cfg(tmp_path, harness_body: str):
    p = tmp_path / ".harness.toml"
    p.write_text(f"""
[harness]
{harness_body}
[repo]
name = "a/b"
working_dir = "/tmp"
""")
    return load_config(p)


def test_phases_default_empty_and_all_resolve_to_opencode(tmp_path):
    cfg = _phase_cfg(tmp_path, "")
    assert dict(cfg.harness.phases) == {}
    for key in _PHASE_KEYS:
        r = cfg.harness.resolve(key)
        assert (r.backend.value, r.model, r.source) == ("opencode", None, "tool default")


def test_phases_parse_all_six_keys(tmp_path):
    body = "\n".join(f'[harness.phases.{k}]\nbackend = "claude"\nmodel = "m-{k}"' for k in _PHASE_KEYS)
    cfg = _phase_cfg(tmp_path, body)
    for key in _PHASE_KEYS:
        r = cfg.harness.resolve(key)
        assert (r.backend.value, r.model, r.source) == ("claude", f"m-{key}", "phase")


def test_phases_read_only(tmp_path):
    cfg = _phase_cfg(tmp_path, '[harness.phases.review]\nmodel = "x"')
    with pytest.raises(TypeError):
        cfg.harness.phases["review"] = {}
    with pytest.raises(TypeError):
        cfg.harness.phases["review"]["model"] = "y"


def test_tool_level_backend_inherited_by_phases(tmp_path):
    cfg = _phase_cfg(tmp_path, 'backend = "claude"\n[harness.phases.ci_fix]\nbackend = "pi"')
    assert cfg.harness.resolve("review").backend.value == "claude"
    assert cfg.harness.resolve("review").source == "tool-level"
    assert cfg.harness.resolve("ci_fix").backend.value == "pi"


@pytest.mark.parametrize(
    "body",
    [
        '[harness.phases.bogus]\nmodel = "x"',
        '[harness.phases.review]\nbackend = "gpt4"',
        "[harness.phases.review]\ntimeout = 5",
        '[harness.phases.review]\nmodel = ""',
        "[harness.phases.review]\nmodel = 3",
    ],
)
def test_invalid_phase_config_raises_at_load(tmp_path, body):
    with pytest.raises(ConfigError):
        _phase_cfg(tmp_path, body)


def test_phases_not_a_table_raises(tmp_path):
    with pytest.raises(ConfigError):
        _phase_cfg(tmp_path, 'phases = "x"')


def test_model_for_backend_without_model_option_warns(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr("dotharness.backends.phases.supports_model", lambda _name: False)
    with caplog.at_level("WARNING"):
        cfg = _phase_cfg(tmp_path, '[harness.phases.review]\nbackend = "pi"\nmodel = "m"')
    assert cfg.harness.resolve("review").model == "m"
    assert any("ignored" in r.message for r in caplog.records)


def test_directly_built_section_resolves_from_backend():
    assert HarnessSection(backend="claude").resolve("self_review").backend.value == "claude"


# --- target_language ----------------------------------------------------------------------------------------------


def _write_language(tmp_path, line: str) -> Path:
    p = tmp_path / ".harness.toml"
    p.write_text(f'{line}\n[harness]\n[repo]\nname = "a/b"\nworking_dir = "/tmp/x"\n')
    return p


def _language_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "target_language" in r.getMessage()]


def test_target_language_absent_is_en(minimal_toml, caplog):
    with caplog.at_level("WARNING"):
        cfg = load_config(minimal_toml)
    assert cfg.target_language == "en"
    assert _language_warnings(caplog) == []


@pytest.mark.parametrize("value", ["es", " ES "])
def test_target_language_es(tmp_path, caplog, value):
    with caplog.at_level("WARNING"):
        cfg = load_config(_write_language(tmp_path, f'target_language = "{value}"'))
    assert cfg.target_language == "es"
    assert _language_warnings(caplog) == []


@pytest.mark.parametrize("line", ['target_language = "fr"', "target_language = 3", 'target_language = ""'])
def test_target_language_invalid_falls_back_with_one_warning(tmp_path, caplog, line):
    with caplog.at_level("WARNING"):
        cfg = load_config(_write_language(tmp_path, line))
    assert cfg.target_language == "en"
    assert len(_language_warnings(caplog)) == 1


def test_parse_target_language_reads_data():
    from dotharness.pr_review.config import _parse_target_language

    assert _parse_target_language({"target_language": "es"}) == "es"
    assert _parse_target_language({}) == "en"
    assert _parse_target_language({"harness": {"target_language": "es"}}) == "en"


# --- [quint] ---------------------------------------------------------------------------------------------------------


def _quint_cfg(tmp_path, body: str):
    p = tmp_path / ".harness.toml"
    p.write_text(f"""
[harness]
[repo]
name = "a/b"
working_dir = "/tmp"

[quint]
{body}
""")
    return load_config(p)


def test_quint_absent_equals_defaults(minimal_toml):
    cfg = load_config(minimal_toml)
    assert cfg.quint == QuintConfig()
    q = cfg.quint
    assert (q.enabled, q.paths, q.max_files, q.quint_path, q.max_samples) == (False, [], 50, None, 50)
    assert (q.verify, q.verify_max_steps, q.keep, q.budget_minutes, q.step_timeout_minutes) == (True, 15, False, 80, 20)


def test_quint_parsed(tmp_path):
    cfg = _quint_cfg(
        tmp_path,
        'enabled = true\npaths = ["src/**"]\nmax_files = 3\nquint_path = "/opt/quint"\nmax_samples = 4\n'
        "verify = false\nverify_max_steps = 5\nkeep = true\nbudget_minutes = 6\nstep_timeout_minutes = 7",
    )
    assert cfg.quint == QuintConfig(True, ["src/**"], 3, "/opt/quint", 4, False, 5, True, 6, 7)


@pytest.mark.parametrize(
    "body",
    [
        "bogus = 1",
        'enabled = "yes"',
        "verify = 1",
        "keep = 0",
        "max_files = 0",
        "max_samples = -1",
        "verify_max_steps = 0",
        "budget_minutes = 0",
        "step_timeout_minutes = 0",
        "max_files = true",
        'max_files = "5"',
        'paths = "src/**"',
        "paths = [1]",
        "quint_path = 3",
    ],
)
def test_quint_invalid_values_rejected(tmp_path, body):
    with pytest.raises(ConfigError):
        _quint_cfg(tmp_path, body)


def test_quint_section_not_a_table_rejected(tmp_path):
    p = tmp_path / ".harness.toml"
    p.write_text('quint = "x"\n[harness]\n[repo]\nname = "a/b"\nworking_dir = "/tmp"\n')
    with pytest.raises(ConfigError):
        load_config(p)


_QUINT_PHASES = ("quint_triage", "quint_spec", "quint_consolidate", "quint_report")


def test_quint_phase_keys_resolve_and_fall_back_to_harness_backend(tmp_path):
    cfg = _phase_cfg(tmp_path, 'backend = "claude"')
    for k in _QUINT_PHASES:
        assert cfg.harness.resolve(k).backend.value == "claude"
        assert cfg.harness.resolve(k).from_phase is False


def test_quint_phase_keys_parse_own_backend_and_model(tmp_path):
    body = "\n".join(f'[harness.phases.{k}]\nbackend = "claude"\nmodel = "m-{k}"' for k in _QUINT_PHASES)
    cfg = _phase_cfg(tmp_path, body)
    for k in _QUINT_PHASES:
        res = cfg.harness.resolve(k)
        assert res.backend.value == "claude"
        assert res.model == f"m-{k}"


def test_quint_analyse_is_not_a_phase_key(tmp_path):
    with pytest.raises(ConfigError):
        _phase_cfg(tmp_path, '[harness.phases.quint_analyse]\nmodel = "x"')


class _Run:
    """Fake subprocess.run recording calls; ``version`` is the --version stdout."""

    def __init__(self, version="0.35.0\n", returncode=0, raises=None):
        self.version, self.returncode, self.raises, self.calls = version, returncode, raises, []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[1:2] == ["--version"]:
            if self.raises:
                raise self.raises
            return subprocess.CompletedProcess(cmd, self.returncode, self.version, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


def _which(found=("quint", "java")):
    return lambda name: f"/bin/{name}" if name in found else None


def _checkout(tmp_path, synced=True):
    root = tmp_path / "vendor" / "quint"
    if synced:
        (root / "skills").mkdir(parents=True, exist_ok=True)
    return root


def test_quint_availability_disabled_runs_nothing(tmp_path):
    def boom(*a, **k):
        pytest.fail("must not be called")

    res = check_quint_availability(QuintConfig(), checkout=_checkout(tmp_path), which=boom, run=boom)
    assert res.active is False


def test_quint_availability_active(tmp_path):
    run = _Run("0.36.1")
    root = _checkout(tmp_path)
    res = check_quint_availability(QuintConfig(enabled=True), checkout=root, which=_which(), run=run)
    assert res.active is True
    assert res.version == (0, 36, 1)
    assert res.skills_dir == root / "skills"
    assert res.java_available is True
    sync = [c for c in run.calls if "submodule" in c]
    assert len(sync) == 1
    assert sync[0][-4:] == ["submodule", "update", "--init", "vendor/quint"]


def test_quint_availability_java_missing_exposed(tmp_path):
    res = check_quint_availability(
        QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(("quint",)), run=_Run()
    )
    assert res.active is True
    assert res.java_available is False


def test_quint_availability_missing_binary_skips_before_other_checks(tmp_path):
    run = _Run()
    res = check_quint_availability(QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(()), run=run)
    assert res.active is False
    assert "binary" in (res.reason or "")
    assert run.calls == []


def test_quint_availability_uses_quint_path(tmp_path):
    seen = []

    def which(name):
        seen.append(name)
        return name if name == "/opt/q" else None

    res = check_quint_availability(
        QuintConfig(enabled=True, quint_path="/opt/q"), checkout=_checkout(tmp_path), which=which, run=_Run()
    )
    assert res.active is True
    assert res.binary == "/opt/q"
    assert "quint" not in seen


@pytest.mark.parametrize("version", ["garbage", ""])
def test_quint_availability_unparsable_version_like_missing_binary(tmp_path, version):
    res = check_quint_availability(
        QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(), run=_Run(version)
    )
    assert res.active is False
    assert res.reason == "quint binary not found"


def test_quint_availability_version_command_failure_like_missing_binary(tmp_path):
    for run in (_Run(returncode=1), _Run(raises=OSError("nope")), _Run(raises=subprocess.TimeoutExpired("q", 1))):
        res = check_quint_availability(QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(), run=run)
        assert res.active is False
        assert res.reason == "quint binary not found"


def test_quint_availability_old_version_skips(tmp_path):
    res = check_quint_availability(
        QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(), run=_Run("0.34.9")
    )
    assert res.active is False
    assert "0.34.9" in (res.reason or "")


def test_quint_availability_unsynced_submodule_skips(tmp_path):
    res = check_quint_availability(
        QuintConfig(enabled=True), checkout=_checkout(tmp_path, synced=False), which=_which(), run=_Run()
    )
    assert res.active is False
    assert "vendor/quint" in (res.reason or "")
