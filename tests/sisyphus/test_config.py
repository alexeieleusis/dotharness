from __future__ import annotations

import logging
from pathlib import Path

import pytest

from dotharness.sisyphus import config as config_mod
from dotharness.sisyphus.config import (
    DEFAULT_CONFIG_FILE,
    PHASES_SECTION,
    AgentConfig,
    ConfigError,
    PreworkConfig,
    ProjectConfig,
    RefactorConfig,
    SisyphusConfig,
    load_config,
    valid_phases,
)

MIN = "[project]\n"


def write(tmp_path: Path, text: str, name: str = DEFAULT_CONFIG_FILE) -> Path:
    p = tmp_path / name
    p.write_text(text)
    return p


def test_default_name() -> None:
    assert DEFAULT_CONFIG_FILE == ".sisyphus.toml"


def test_minimal_defaults(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN))
    assert isinstance(cfg, SisyphusConfig)
    assert cfg.limits.max_tickets_per_run == 1
    assert cfg.limits.max_leaves_per_run == 32
    assert cfg.limits.max_run_minutes == 180
    assert cfg.limits.presentation_timeout_minutes == 5
    assert cfg.presentation.present_stops is True
    assert not hasattr(cfg, "merge")
    assert cfg.project.repo_dir is None
    assert cfg.source.work_item is None
    assert cfg.agent.backend is None
    assert cfg.digest.path_template == "<workspace_dir>/digest-<date>.md"
    assert cfg.knowledge.sizing_file is None


def test_archive_dir_default(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, MIN)).archive.dir == "archive"
    assert load_config(write(tmp_path, MIN + "[archive]\n")).archive.dir == "archive"


@pytest.mark.parametrize("value", ["out/archive", "/abs/archive", "~/archive", "../a"])
def test_archive_dir_verbatim(tmp_path: Path, value: str) -> None:
    assert load_config(write(tmp_path, MIN + f'[archive]\ndir = "{value}"\n')).archive.dir == value


def test_str_path_accepted(tmp_path: Path) -> None:
    assert load_config(str(write(tmp_path, MIN))).project.repo_dir is None


def test_github_pick_label_default(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "github"\n'))
    assert cfg.source.work_item is not None
    assert cfg.source.work_item.pick_label == "sisyphus"


def test_github_pick_label_override_and_linear_none(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "github"\npick_label = "bot"\n'))
    assert cfg.source.work_item is not None
    assert cfg.source.work_item.pick_label == "bot"
    cfg = load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "linear"\npick_state = "Todo"\n'))
    assert cfg.source.work_item is not None
    assert cfg.source.work_item.pick_label is None
    assert cfg.source.work_item.pick_state == "Todo"


def test_full_config(tmp_path: Path) -> None:
    text = """
[project]
repo_dir = "r"
workspace_dir = "w"
brief_path_template = "b/{id}.md"
[source.work_item]
kind = "linear"
instruction = "do"
assignee = "me"
[source.ci]
kind = "github"
max_fix_attempts = 2
[source.host]
token_cmd = "gh auth token"  # noqa
[agent]
backend = "opencode"
[limits]
max_run_minutes = 10
[merge]
enabled = true
require_all_files_viewed = true
max_changed_lines = 50
[digest]
path_template = "d/{date}.md"
[knowledge]
sizing_file = "s"
conventions_path = "c"
"""
    cfg = load_config(write(tmp_path, text))
    assert cfg.project.brief_path_template == "b/{id}.md"
    assert cfg.project.base_branch is None
    assert not hasattr(cfg.source, "ci")
    assert cfg.source.host is not None
    assert cfg.source.host.token_cmd == "gh auth token"  # noqa: S105
    assert cfg.agent.backend == "opencode"
    assert cfg.limits.max_run_minutes == 10
    assert not hasattr(cfg, "merge")
    assert cfg.knowledge.conventions_path == "c"


def test_digest_table_without_key_uses_default(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN + "[digest]\n"))
    assert cfg.digest.path_template == "<workspace_dir>/digest-<date>.md"


def test_empty_digest_path_template_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"\[digest\] path_template"):
        load_config(write(tmp_path, MIN + '[digest]\npath_template = ""\n'))


def test_missing_project(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"\[project\]"):
        load_config(write(tmp_path, '[agent]\nbackend = "claude"\n'))


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")


def test_unreadable_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path)


def test_bad_work_item_kind(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="kind"):
        load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "jira"\n'))


def test_source_ci_must_be_table(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="must be a table"):
        load_config(write(tmp_path, MIN + "[source]\nci = 1\n"))


def test_bad_backend(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="backend"):
        load_config(write(tmp_path, MIN + '[agent]\nbackend = "codex"\n'))


def test_unknown_top_level(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="mystery"):
        load_config(write(tmp_path, MIN + "mystery = 1\n"))


@pytest.mark.parametrize(
    "section",
    [
        "project",
        "source",
        "source.work_item",
        "source.host",
        "agent",
        "limits",
        "digest",
        "knowledge",
        "archive",
        "refactor",
        "prework",
    ],
)
def test_unknown_key_in_each_section(tmp_path: Path, section: str) -> None:
    text = f"{MIN}[{section}]\nbogus = 1\n" if section != "project" else "[project]\nbogus = 1\n"
    with pytest.raises(ConfigError, match="bogus"):
        load_config(write(tmp_path, text))


@pytest.mark.parametrize("other", ["linear", "github", "file"])
def test_two_trackers(tmp_path: Path, other: str) -> None:
    text = MIN + f'[source.work_item]\nkind = "linear"\n[source.{other}]\nteam = "x"\n'
    with pytest.raises(ConfigError, match="two trackers"):
        load_config(write(tmp_path, text))


def test_tracker_table_alone_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"source\.linear"):
        load_config(write(tmp_path, MIN + "[source.linear]\n"))


def test_unknown_source_subtable(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="jira"):
        load_config(write(tmp_path, MIN + "[source.jira]\n"))


def test_cross_kind_keys(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="pick_state"):
        load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "github"\npick_state = "Todo"\n'))
    with pytest.raises(ConfigError, match="pick_label"):
        load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "linear"\npick_label = "x"\n'))


def test_file_kind(tmp_path: Path) -> None:
    text = MIN + '[source.work_item]\nkind = "file"\ndir = "~/.sisyphus/inbox"\n'
    wi = load_config(write(tmp_path, text)).source.work_item
    assert wi is not None
    assert wi.kind == "file"
    assert wi.dir == "~/.sisyphus/inbox"
    assert wi.assignee is None
    assert wi.pick_state is None
    assert wi.pick_label is None


def test_file_kind_producer_keys(tmp_path: Path) -> None:
    text = MIN + '[source.work_item]\nkind = "file"\ndir = "inbox"\nassignee = "a@b.c"\n'
    text += 'pick_state = "Todo"\npick_label = "sisyphus"\n'
    wi = load_config(write(tmp_path, text)).source.work_item
    assert wi is not None
    assert (wi.assignee, wi.pick_state, wi.pick_label) == ("a@b.c", "Todo", "sisyphus")


def test_file_kind_requires_dir(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="dir"):
        load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "file"\n'))


@pytest.mark.parametrize("kind", ["linear", "github"])
def test_dir_rejected_for_other_kinds(tmp_path: Path, kind: str) -> None:
    with pytest.raises(ConfigError, match="dir"):
        load_config(write(tmp_path, MIN + f'[source.work_item]\nkind = "{kind}"\ndir = "x"\n'))


def test_dir_must_be_string(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="dir must be a string"):
        load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "file"\ndir = 1\n'))


def test_file_kind_no_default_label(tmp_path: Path) -> None:
    wi = load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "file"\ndir = "x"\n')).source.work_item
    assert wi is not None
    assert wi.pick_label is None


def test_relative_paths_verbatim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "elsewhere"
    cfg_dir.mkdir()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    text = '[project]\nrepo_dir = "repo"\nworkspace_dir = "../ws"\nbrief_path_template = "b/{id}.md"\n'
    text += '[digest]\npath_template = "d.md"\n[knowledge]\nsizing_file = "s.toml"\nconventions_path = "c.md"\n'
    p = write(cfg_dir, text)
    monkeypatch.chdir(cwd)
    cfg = load_config(p)
    assert cfg.project.repo_dir == "repo"
    assert cfg.project.workspace_dir == "../ws"
    assert cfg.project.brief_path_template == "b/{id}.md"
    assert cfg.digest.path_template == "d.md"
    assert cfg.knowledge.sizing_file == "s.toml"
    assert cfg.knowledge.conventions_path == "c.md"


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("[project]\nrepo_dir = 3\n", "repo_dir"),
        ("[project]\nbase_branch = 3\n", "base_branch"),
        ('[project]\n[limits]\nmax_run_minutes = "x"\n', "max_run_minutes"),
        ("[project]\n[limits]\nmax_run_minutes = 1.5\n", "max_run_minutes"),
        ("[project]\n[limits]\nmax_run_minutes = true\n", "max_run_minutes"),
        ("[project]\nsource = 1\n", "source"),
        ("project = 1\n", "project"),
        ("[project]\n[archive]\ndir = 1\n", "dir"),
        ("[project]\n[refactor]\nenabled = 1\n", "enabled"),
        ("[project]\n[prework]\nenabled = 1\n", "enabled"),
    ],
)
def test_wrong_types(tmp_path: Path, text: str, key: str) -> None:
    with pytest.raises(ConfigError, match=key):
        load_config(write(tmp_path, text))


@pytest.mark.parametrize(
    "key", ["max_run_minutes", "max_tickets_per_run", "max_leaves_per_run", "presentation_timeout_minutes"]
)
@pytest.mark.parametrize("value", [0, -1])
def test_limits_positive(tmp_path: Path, key: str, value: int) -> None:
    with pytest.raises(ConfigError, match=key):
        load_config(write(tmp_path, MIN + f"[limits]\n{key} = {value}\n"))


def test_harness_owned_keys_pass_through(tmp_path: Path) -> None:
    text = MIN + "[merge]\nmax_changed_lines = 0\nfuture_key = 1\n[source.ci]\nmax_fix_attempts = -2\nfuture = 1\n"
    cfg = load_config(write(tmp_path, text))
    assert not hasattr(cfg, "merge")
    assert not hasattr(cfg.source, "ci")
    cfg = load_config(write(tmp_path, MIN + '[source.ci]\nkind = "gitlab"\n'))
    assert not hasattr(cfg.source, "ci")


def test_source_ci_does_not_change_config(tmp_path: Path) -> None:
    without = load_config(write(tmp_path, MIN, "a.toml"))
    with_ci = load_config(write(tmp_path, MIN + '[source.ci]\nkind = "github"\n', "b.toml"))
    assert with_ci.source == without.source
    assert not hasattr(with_ci.source, "ci")


def test_representative_config_with_source_ci_loads(tmp_path: Path) -> None:
    text = MIN + '[source.ci]\nkind = "github"\n[limits]\nmax_run_minutes = 5\n[merge]\nenabled = true\n'
    cfg = load_config(write(tmp_path, text))
    assert cfg.limits.max_run_minutes == 5
    assert not hasattr(cfg.source, "ci")


def test_removed_fix_attempts_limit_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unknown key 'max_fix_attempts_per_pr'"):
        load_config(write(tmp_path, MIN + "[limits]\nmax_fix_attempts_per_pr = 3\n"))


def test_merge_table_ignored_and_limits_still_parse(tmp_path: Path) -> None:
    text = MIN + '[merge]\nenabled = "yes"\nfuture = [1]\n'
    text += "[limits]\nmax_run_minutes = 5\nmax_tickets_per_run = 2\nmax_leaves_per_run = 3\n"
    cfg = load_config(write(tmp_path, text))
    assert not hasattr(cfg, "merge")
    assert (cfg.limits.max_run_minutes, cfg.limits.max_tickets_per_run, cfg.limits.max_leaves_per_run) == (5, 2, 3)


def test_invalid_toml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(write(tmp_path, "[project\n"))


@pytest.mark.parametrize("table", ["build", "plan", "review", "vibe_heal"])
def test_other_tool_keys_rejected(tmp_path: Path, table: str) -> None:
    with pytest.raises(ConfigError, match=table):
        load_config(write(tmp_path, MIN + f"[{table}]\ncommands = []\n"))
    with pytest.raises(ConfigError, match="gh_token_cmd"):
        load_config(write(tmp_path, 'gh_token_cmd = "x"\n' + MIN))


def test_remove_label_when_settled_absent_stays_none_for_github(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "github"\n'))
    assert cfg.source.work_item is not None
    assert cfg.source.work_item.remove_label_when_settled is None
    on = MIN + '[source.work_item]\nkind = "github"\nremove_label_when_settled = true\n'
    cfg = load_config(write(tmp_path, on))
    assert cfg.source.work_item is not None
    assert cfg.source.work_item.remove_label_when_settled is True
    off = MIN + '[source.work_item]\nkind = "github"\nremove_label_when_settled = false\n'
    cfg = load_config(write(tmp_path, off))
    assert cfg.source.work_item is not None
    assert cfg.source.work_item.remove_label_when_settled is False


def test_remove_label_when_settled_rejected_for_linear(tmp_path: Path) -> None:
    text = MIN + '[source.work_item]\nkind = "linear"\nremove_label_when_settled = true\n'
    with pytest.raises(ConfigError, match=r"remove_label_when_settled is a github key.*linear.*mixed tracker"):
        load_config(write(tmp_path, text))
    cfg = load_config(write(tmp_path, MIN + '[source.work_item]\nkind = "linear"\n'))
    assert cfg.source.work_item is not None
    assert cfg.source.work_item.remove_label_when_settled is None


def test_remove_label_when_settled_ignored_for_file(tmp_path: Path) -> None:
    text = MIN + '[source.work_item]\nkind = "file"\ndir = "t"\nremove_label_when_settled = true\n'
    assert load_config(write(tmp_path, text)).source.work_item is not None


def test_remove_label_when_settled_must_be_boolean(tmp_path: Path) -> None:
    text = MIN + '[source.work_item]\nkind = "github"\nremove_label_when_settled = "yes"\n'
    with pytest.raises(ConfigError, match="remove_label_when_settled must be a boolean"):
        load_config(write(tmp_path, text))


def test_refactor_table_empty(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, MIN + "[refactor]\n")).refactor == RefactorConfig()


def test_presentation_timeout_parses(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN + "[limits]\npresentation_timeout_minutes = 2\n"))
    assert cfg.limits.presentation_timeout_minutes == 2


@pytest.mark.parametrize("value", [True, False])
def test_refactor_enabled(tmp_path: Path, value: bool) -> None:
    cfg = load_config(write(tmp_path, MIN + f"[refactor]\nenabled = {str(value).lower()}\n"))
    assert cfg.refactor.enabled is value


@pytest.mark.parametrize("value", ['"x"', "1.5", "true"])
def test_presentation_timeout_rejects_non_integer(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match="presentation_timeout_minutes"):
        load_config(write(tmp_path, MIN + f"[limits]\npresentation_timeout_minutes = {value}\n"))


def test_refactor_enabled_not_bool(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"\[refactor\] enabled must be a boolean"):
        load_config(write(tmp_path, MIN + '[refactor]\nenabled = "yes"\n'))


def test_refactor_unknown_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="bogus"):
        load_config(write(tmp_path, MIN + "[refactor]\nbogus = 1\n"))
    with pytest.raises(ConfigError, match=r"unknown key 'bogus' in \[refactor\] \(allowed: enabled, pattern_set\)"):
        load_config(write(tmp_path, MIN + "[refactor]\nbogus = 1\n"))


@pytest.mark.parametrize("value", [True, False])
def test_present_stops_parses(tmp_path: Path, value: bool) -> None:
    cfg = load_config(write(tmp_path, MIN + f"[presentation]\npresent_stops = {str(value).lower()}\n"))
    assert cfg.presentation.present_stops is value


def test_present_stops_defaults_on_in_empty_table(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, MIN + "[presentation]\n")).presentation.present_stops is True


def test_present_stops_rejects_non_boolean(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="present_stops"):
        load_config(write(tmp_path, MIN + '[presentation]\npresent_stops = "no"\n'))


def test_presentation_unknown_key_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unknown key 'bogus'"):
        load_config(write(tmp_path, MIN + "[presentation]\nbogus = 1\n"))


def test_refactor_absent_defaults_enabled(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN))
    assert cfg.refactor.enabled is True
    assert cfg == SisyphusConfig(project=ProjectConfig())


@pytest.mark.parametrize("name", ["fastapi", "generic", "react"])
def test_refactor_pattern_set_accepted(tmp_path: Path, name: str) -> None:
    cfg = load_config(write(tmp_path, MIN + f'[refactor]\npattern_set = "{name}"\n'))
    assert cfg.refactor.pattern_set == name


def test_refactor_pattern_set_unknown(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, MIN + '[refactor]\npattern_set = "django"\n'))
    assert "[refactor] pattern_set must be one of fastapi, generic, react, got 'django'" in str(exc.value)


@pytest.mark.parametrize("bad", ["", "FastAPI", " fastapi"])
def test_refactor_pattern_set_exact_match(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ConfigError, match=r"\[refactor\] pattern_set must be one of"):
        load_config(write(tmp_path, MIN + f'[refactor]\npattern_set = "{bad}"\n'))


def test_refactor_pattern_set_not_string(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"\[refactor\] pattern_set must be a string, got int"):
        load_config(write(tmp_path, MIN + "[refactor]\npattern_set = 3\n"))


@pytest.mark.parametrize("body", ["", "[refactor]\n", "[refactor]\nenabled = false\n"])
def test_refactor_pattern_set_absent_reads_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    def boom() -> tuple[str, ...]:
        pytest.fail("helper must not be called")

    monkeypatch.setattr(config_mod.stack, "pattern_set_names", boom)
    cfg = load_config(write(tmp_path, MIN + body))
    assert cfg.refactor.pattern_set is None


def test_refactor_pattern_set_list_from_directories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "pats"
    (root / "beta").mkdir(parents=True)
    (root / "alpha").mkdir()
    (root / "notes.md").write_text("x")

    def fake() -> tuple[str, ...]:
        return tuple(sorted(p.name for p in root.iterdir() if p.is_dir()))

    monkeypatch.setattr(config_mod.stack, "pattern_set_names", fake)
    cfg = load_config(write(tmp_path, MIN + '[refactor]\npattern_set = "alpha"\n'))
    assert cfg.refactor.pattern_set == "alpha"
    with pytest.raises(ConfigError, match="alpha, beta"):
        load_config(write(tmp_path, MIN + '[refactor]\npattern_set = "fastapi"\n'))


def test_refactor_pattern_set_missing_generic_is_config_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("dotharness.paths.default_knowledge_dir", lambda: tmp_path)
    with pytest.raises(ConfigError, match=r"cannot validate \[refactor\] pattern_set: .*generic is missing"):
        load_config(write(tmp_path, MIN + '[refactor]\npattern_set = "fastapi"\n'))


def test_host_name_and_options(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN + '[source.host]\nname = "x:y"\n[source.host.options]\na = 1\n'))
    assert cfg.source.host is not None
    assert cfg.source.host.name == "x:y"
    assert cfg.source.host.options == {"a": 1}


def test_host_defaults(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN + '[source.host]\ntoken_cmd = "t"\n'))
    assert cfg.source.host is not None
    assert cfg.source.host.name is None
    assert cfg.source.host.options == {}


def test_host_name_must_be_nonempty_string(tmp_path: Path) -> None:
    for bad in ('name = ""', 'name = "  "', "name = 3"):
        with pytest.raises(ConfigError, match="name"):
            load_config(write(tmp_path, MIN + f"[source.host]\n{bad}\n"))


def test_host_options_must_be_table(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="options must be a table"):
        load_config(write(tmp_path, MIN + "[source.host]\noptions = 3\n"))


def _wi(tmp_path: Path, extra: str, kind: str):
    cfg = load_config(write(tmp_path, MIN + f'[source.work_item]\nkind = "{kind}"\n{extra}'))
    assert cfg.source.work_item is not None
    return cfg.source.work_item


def test_host_and_github_kinds_parse_equal(tmp_path: Path) -> None:
    host, github = _wi(tmp_path, "", "host"), _wi(tmp_path, "", "github")
    assert host == github
    assert host.kind == github.kind == "host"
    assert (host.written_kind, github.written_kind) == ("host", "github")
    assert host.pick_label == github.pick_label == "sisyphus"
    assert host.remove_label_when_settled is None and github.remove_label_when_settled is None  # host-aware default


@pytest.mark.parametrize("kind", ["host", "github"])
def test_host_kinds_reject_pick_state_and_dir(tmp_path: Path, kind: str) -> None:
    with pytest.raises(ConfigError, match=f'pick_state is a linear key and cannot be used with kind = "{kind}"'):
        _wi(tmp_path, 'pick_state = "Todo"\n', kind)
    with pytest.raises(ConfigError, match="dir is a file-tracker key"):
        _wi(tmp_path, 'dir = "x"\n', kind)


def test_host_options_table_with_work_item_parses(tmp_path: Path) -> None:
    text = MIN + '[source.work_item]\nkind = "host"\n[source.host]\nname = "gitea"\n'
    cfg = load_config(write(tmp_path, text))
    assert cfg.source.host is not None and cfg.source.host.name == "gitea"
    assert cfg.source.work_item is not None and cfg.source.work_item.kind == "host"
    assert load_config(write(tmp_path, MIN + "[source.host]\nname = 'gitea'\n")).source.host is not None


def test_unknown_kind_lists_accepted_values(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="must be one of linear, github, host, file, got 'jira'"):
        _wi(tmp_path, "", "jira")


def test_repo_name_slash_replaced(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, '[project]\nrepo_name = "owner/repo"\n'))
    assert cfg.project.repo_name == "owner/repo"
    assert cfg.project.repo_slug == "owner-repo"


def test_repo_name_plain_kept(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, '[project]\nrepo_name = "my.repo_1"\n'))
    assert cfg.project.repo_slug == "my.repo_1"


@pytest.mark.parametrize("bad", ["..", ".", "a b", "", "a\\\\n"])
def test_repo_name_invalid(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ConfigError) as ei:
        load_config(write(tmp_path, f'[project]\nrepo_name = "{bad}"\n'))
    assert "project" in str(ei.value)
    assert "repo_name" in str(ei.value)


def test_repo_name_non_string(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="must be a string"):
        load_config(write(tmp_path, "[project]\nrepo_name = 3\n"))


def test_repo_name_unset_uses_fallback_over_repo_dir(tmp_path: Path) -> None:
    from dotharness.paths import fallback_repo_slug

    cfg = load_config(write(tmp_path, f'[project]\nrepo_dir = "{tmp_path}"\n'))
    assert cfg.project.repo_name is None
    assert cfg.project.repo_slug == fallback_repo_slug(tmp_path)


def test_repo_name_unset_no_repo_dir_uses_cwd(tmp_path: Path) -> None:
    from dotharness.paths import fallback_repo_slug

    cfg = load_config(write(tmp_path, MIN))
    assert cfg.project.repo_name is None
    assert cfg.project.repo_slug == fallback_repo_slug(Path("."))


def test_prework_table_empty(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, MIN + "[prework]\n")).prework == PreworkConfig()


@pytest.mark.parametrize("value", [True, False])
def test_prework_enabled(tmp_path: Path, value: bool) -> None:
    cfg = load_config(write(tmp_path, MIN + f"[prework]\nenabled = {str(value).lower()}\n"))
    assert cfg.prework.enabled is value


def test_prework_enabled_not_bool(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"\[prework\] enabled must be a boolean"):
        load_config(write(tmp_path, MIN + '[prework]\nenabled = "yes"\n'))


def test_prework_unknown_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"unknown key 'bogus' in \[prework\] \(allowed: enabled\)"):
        load_config(write(tmp_path, MIN + "[prework]\nbogus = 1\n"))


def test_prework_absent_defaults_enabled(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN))
    assert cfg.prework.enabled is True
    assert PreworkConfig.__dataclass_params__.frozen


def test_code_host_absent_and_true_mean_a_code_host(tmp_path: Path) -> None:
    for text in (MIN, "[project]\ncode_host = true\n"):
        project = load_config(write(tmp_path, text)).project
        assert project.no_code_host is False
    assert load_config(write(tmp_path, MIN)).project.code_host is None
    assert load_config(write(tmp_path, "[project]\ncode_host = true\n")).project.code_host is True


@pytest.mark.parametrize("tracker", ["linear", "file"])
def test_code_host_false_valid_with_non_host_tracker(tmp_path: Path, tracker: str) -> None:
    extra = 'dir = "d"\n' if tracker == "file" else ""
    text = f'[project]\ncode_host = false\n[source.work_item]\nkind = "{tracker}"\n{extra}'
    project = load_config(write(tmp_path, text)).project
    assert project.code_host is False
    assert project.no_code_host is True


def test_code_host_false_without_work_item_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"\[project\] code_host = false.*\[source\.work_item\].*absent"):
        load_config(write(tmp_path, "[project]\ncode_host = false\n"))


@pytest.mark.parametrize("kind", ["host", "github"])
def test_code_host_false_with_host_backed_tracker_is_an_error(tmp_path: Path, kind: str) -> None:
    text = f'[project]\ncode_host = false\n[source.work_item]\nkind = "{kind}"\n'
    with pytest.raises(ConfigError, match=rf'\[project\] code_host = false.*\[source\.work_item\].*kind = "{kind}"'):
        load_config(write(tmp_path, text))


def test_code_host_false_with_source_host_is_an_error(tmp_path: Path) -> None:
    text = '[project]\ncode_host = false\n[source.work_item]\nkind = "linear"\n[source.host]\ntoken_cmd = "x"\n'
    with pytest.raises(ConfigError, match=r"\[project\] code_host = false.*\[source\.host\]"):
        load_config(write(tmp_path, text))


def test_code_host_must_be_boolean(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"code_host"):
        load_config(write(tmp_path, '[project]\ncode_host = "no"\n'))


def test_source_host_name_none_is_an_ordinary_name(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN + '[source.host]\nname = "none"\n'))
    assert cfg.source.host is not None
    assert cfg.source.host.name == "none"
    assert cfg.project.no_code_host is False


def test_project_disclaimer_defaults_on(tmp_path: Path) -> None:
    assert ProjectConfig().disclaimer is True
    assert load_config(write(tmp_path, MIN)).project.disclaimer is True
    assert load_config(write(tmp_path, "[project]\nbase_branch = 'main'\n")).project.disclaimer is True


def test_project_disclaimer_true_and_false(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, "[project]\ndisclaimer = true\n")).project.disclaimer is True
    assert load_config(write(tmp_path, "[project]\ndisclaimer = false\n")).project.disclaimer is False


@pytest.mark.parametrize("value", ['"false"', "0", "1", "[]"])
def test_project_disclaimer_must_be_a_boolean(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match=r"\[project\] disclaimer must be a boolean"):
        load_config(write(tmp_path, f"[project]\ndisclaimer = {value}\n"))


def test_project_still_rejects_unknown_keys_and_lists_disclaimer(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"unknown key 'bogus' in \[project\].*disclaimer"):
        load_config(write(tmp_path, "[project]\nbogus = 1\n"))


def test_valid_phases_and_section() -> None:
    assert valid_phases == (
        "intake",
        "plan",
        "prework",
        "build",
        "refactor",
        "presentation",
        "prework_vibe_heal",
        "refactor_vibe_heal",
    )
    assert PHASES_SECTION == "agent.phases"


def test_no_phases_equals_default_agent(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, MIN)).agent == AgentConfig()
    assert load_config(write(tmp_path, MIN + "[agent]\n")).agent == AgentConfig()
    assert load_config(write(tmp_path, MIN + "[agent.phases]\n")).agent == AgentConfig()
    assert AgentConfig(backend="claude").phases == {}


def test_phases_load(tmp_path: Path) -> None:
    text = MIN + (
        '[agent]\nbackend = "claude"\n'
        '[agent.phases.build]\nbackend = "opencode"\nmodel = "m1"\n'
        '[agent.phases.plan]\nmodel = "m2"\n'
        "[agent.phases.intake]\n"
    )
    agent = load_config(write(tmp_path, text)).agent
    assert agent.phases == {"build": {"backend": "opencode", "model": "m1"}, "plan": {"model": "m2"}, "intake": {}}
    with pytest.raises(TypeError):
        agent.phases["x"] = {}  # ty: ignore[invalid-assignment]


def test_phases_without_tool_backend_load(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, MIN + '[agent.phases.build]\nbackend = "opencode"\n'))
    assert cfg.agent.backend is None
    assert cfg.agent.phases["build"]["backend"] == "opencode"


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("[agent.phases.bogus]\n", r"unknown phase 'bogus'.*intake.*refactor_vibe_heal"),
        ('[agent.phases.build]\nbackend = "nope"\n', r"unknown backend 'nope'"),
        ("[agent.phases]\nbuild = 3\n", r"\[agent\.phases\.build\].*expected a table"),
        ("[agent.phases.build]\nfoo = 1\n", r"unknown setting\(s\) 'foo'"),
        ('[agent.phases.build]\nmodel = ""\n', r"model must not be empty"),
        ("[agent.phases.build]\nmodel = 3\n", r"model must be a non-empty string"),
        ("[agent]\nphases = 3\n", r"\[agent\.phases\] must be a table"),
    ],
)
def test_phases_bad_input(tmp_path: Path, body: str, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        load_config(write(tmp_path, MIN + body))


def test_agent_still_rejects_unknown_keys(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"unknown key 'bogus' in \[agent\] \(allowed: backend, phases\)"):
        load_config(write(tmp_path, MIN + "[agent]\nbogus = 1\n"))


@pytest.mark.parametrize("key", ["prework_vibe_heal", "refactor_vibe_heal"])
def test_model_on_vibe_heal_phase_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture, key: str) -> None:
    with caplog.at_level(logging.WARNING, logger="dotharness.sisyphus.config"):
        cfg = load_config(write(tmp_path, MIN + f'[agent.phases.{key}]\nmodel = "m"\n'))
    assert cfg.agent.phases[key] == {"model": "m"}
    assert any(key in r.getMessage() for r in caplog.records)


def test_model_on_other_phase_does_not_warn_in_sisyphus(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="dotharness.sisyphus.config"):
        load_config(write(tmp_path, MIN + '[agent.phases.build]\nmodel = "m"\n'))
    assert not caplog.records


# ------------------------------------------------------------ target_language


def test_target_language_absent_is_en(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        cfg = load_config(write(tmp_path, MIN))
    assert cfg.target_language == "en"
    assert caplog.records == []


@pytest.mark.parametrize(("value", "expected"), [('"es"', "es"), ('"ES "', "es"), ('"en"', "en")])
def test_target_language_accepted(tmp_path: Path, value: str, expected: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        cfg = load_config(write(tmp_path, f"target_language = {value}\n{MIN}"))
    assert cfg.target_language == expected
    assert caplog.records == []


@pytest.mark.parametrize("value", ['"fr"', '""', "3"])
def test_target_language_invalid_falls_back_with_one_warning(
    tmp_path: Path, value: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        cfg = load_config(write(tmp_path, f"target_language = {value}\n{MIN}"))
    assert cfg.target_language == "en"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "falling back to 'en'" in warnings[0].getMessage()
