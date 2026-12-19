from importlib import resources
from pathlib import Path

import pytest

from dotharness.spec_prism_flow.config import ConfigError, load_config, resolve_config_path

MINIMAL_TOML = """
[plan]
workspace_dir = "docs"
phase_dir = "docs/phases"
"""


def _write(tmp_path: Path, content: str) -> Path:
    p = tmp_path / ".spec-prism-flow.toml"
    p.write_text(content)
    return p


def test_load_minimal(tmp_path):
    cfg = load_config(_write(tmp_path, MINIMAL_TOML))

    assert cfg.require_plan().workspace_dir == Path("docs")
    assert cfg.require_plan().phase_dir == Path("docs/phases")
    assert cfg.require_plan().conventions_path is None
    assert cfg.agent.backend == "claude"


def test_resolve_config_path_expands_user():
    assert resolve_config_path("~/.spec-prism-flow.toml") == Path.home() / ".spec-prism-flow.toml"


def test_resolve_config_path_defaults_when_absent():
    assert resolve_config_path(None) == Path(".spec-prism-flow.toml")


def test_missing_config_file_raises(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / ".spec-prism-flow.toml")


def test_malformed_toml_raises_config_error(tmp_path):
    p = _write(
        tmp_path,
        """
[plan
workspace_dir = "docs"
""",
    )

    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_config(p)


def test_missing_workspace_dir_raises(tmp_path):
    p = _write(tmp_path, '[plan]\nphase_dir = "docs/phases"\n')

    with pytest.raises(ConfigError, match=r"plan\.workspace_dir"):
        load_config(p)


def test_missing_phase_dir_raises(tmp_path):
    p = _write(tmp_path, '[plan]\nworkspace_dir = "docs"\n')

    with pytest.raises(ConfigError, match=r"plan\.phase_dir"):
        load_config(p)


def test_conventions_path_parsed(tmp_path):
    p = _write(
        tmp_path,
        MINIMAL_TOML
        + """
conventions_path = "docs/CONVENTIONS.md"
""",
    )

    cfg = load_config(p)

    assert cfg.require_plan().conventions_path == Path("docs/CONVENTIONS.md")


def test_agent_backend_defaults_to_claude_when_section_absent(tmp_path):
    cfg = load_config(_write(tmp_path, MINIMAL_TOML))

    assert cfg.agent.backend == "claude"


def test_agent_backend_parsed(tmp_path):
    p = _write(tmp_path, MINIMAL_TOML + '\n[agent]\nbackend = "opencode"\n')

    cfg = load_config(p)

    assert cfg.agent.backend == "opencode"


def test_invalid_agent_backend_raises(tmp_path):
    p = _write(tmp_path, MINIMAL_TOML + '\n[agent]\nbackend = "bogus"\n')

    with pytest.raises(ConfigError, match=r"agent\.backend"):
        load_config(p)


def test_prose_review_defaults(tmp_path):
    cfg = load_config(_write(tmp_path, MINIMAL_TOML))

    assert cfg.prose_review.enabled is False
    assert cfg.prose_review.backend == "claude"


def test_prose_review_parsed(tmp_path):
    p = _write(tmp_path, MINIMAL_TOML + '\n[prose_review]\nenabled = true\nbackend = "opencode"\n')

    cfg = load_config(p)

    assert cfg.prose_review.enabled is True
    assert cfg.prose_review.backend == "opencode"


def test_invalid_prose_review_backend_raises(tmp_path):
    p = _write(tmp_path, MINIMAL_TOML + '\n[prose_review]\nbackend = "bogus"\n')

    with pytest.raises(ConfigError, match=r"prose_review\.backend"):
        load_config(p)


def _pr(tmp_path, body):
    return load_config(_write(tmp_path, MINIMAL_TOML + "\n" + body)).prose_review


def test_prose_review_model_defaults_to_none(tmp_path):
    pr = _pr(tmp_path, "[prose_review]\nenabled = true\n")

    assert pr.model is None
    assert pr.backend == "claude"


def test_prose_review_flat_model_read(tmp_path):
    assert _pr(tmp_path, '[prose_review]\nmodel = "m1"\n').model == "m1"


def test_prose_review_phase_model_read(tmp_path):
    pr = _pr(tmp_path, '[prose_review.phases.prose_review]\nmodel = "m2"\n')

    assert pr.model == "m2"
    assert pr.backend == "claude"


def test_prose_review_phase_backend_overrides_flat(tmp_path):
    pr = _pr(tmp_path, '[prose_review]\nbackend = "opencode"\n[prose_review.phases.prose_review]\nbackend = "pi"\n')

    assert pr.backend == "pi"


def test_prose_review_flat_model_kept_with_phase_backend(tmp_path):
    body = '[prose_review]\nmodel = "m1"\n[prose_review.phases.prose_review]\nbackend = "opencode"\n'
    pr = _pr(tmp_path, body)

    assert pr.backend == "opencode"
    assert pr.model == "m1"


def test_prose_review_phase_model_overrides_flat(tmp_path):
    pr = _pr(tmp_path, '[prose_review]\nmodel = "m1"\n[prose_review.phases.prose_review]\nmodel = "m2"\n')

    assert pr.model == "m2"


@pytest.mark.parametrize(
    "body",
    [
        '[prose_review.phases.bogus]\nmodel = "m"\n',
        '[prose_review.phases.prose_review]\ncolour = "red"\n',
        '[prose_review.phases.prose_review]\nbackend = "bogus"\n',
        '[prose_review]\nmodel = ""\n',
        "[prose_review]\nmodel = 3\n",
        '[prose_review.phases.prose_review]\nmodel = ""\n',
        "[prose_review.phases.prose_review]\nmodel = 3\n",
        '[prose_review]\nphases = "x"\n',
        '[prose_review]\nenabled = false\n[prose_review.phases.prose_review]\nbackend = "bogus"\n',
        '[prose_review]\nenabled = false\nbackend = "bogus"\n',
    ],
)
def test_prose_review_invalid_raises(tmp_path, body):
    with pytest.raises(ConfigError):
        _pr(tmp_path, body)


def test_prose_review_unknown_flat_key_ignored(tmp_path):
    pr = _pr(tmp_path, "[prose_review]\nenabled = true\nwhatever = 1\n")

    assert pr.enabled is True
    assert pr.model is None


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def test_harness_knowledge_dir_default_is_packaged_without_user_dir(tmp_path, fake_home):
    cfg = load_config(_write(tmp_path, MINIMAL_TOML))

    assert not str(cfg.harness.knowledge_dir).startswith("~")
    assert cfg.harness.knowledge_dir == Path(str(resources.files("dotharness") / "knowledge"))


def test_harness_knowledge_dir_default_prefers_user_dir_when_present(tmp_path, fake_home):
    user_dir = fake_home / ".harness" / "knowledge"
    user_dir.mkdir(parents=True)

    cfg = load_config(_write(tmp_path, MINIMAL_TOML))

    assert cfg.harness.knowledge_dir == user_dir


def test_harness_knowledge_dir_parsed(tmp_path):
    p = _write(
        tmp_path,
        MINIMAL_TOML
        + """
[harness]
knowledge_dir = "~/custom/knowledge"
""",
    )

    cfg = load_config(p)

    assert not str(cfg.harness.knowledge_dir).startswith("~")
    assert str(cfg.harness.knowledge_dir).endswith("custom/knowledge")


def test_harness_knowledge_dir_default_uses_shared_helper(tmp_path, fake_home):
    from dotharness.paths import default_knowledge_dir

    cfg = load_config(_write(tmp_path, MINIMAL_TOML))

    assert cfg.harness.knowledge_dir == default_knowledge_dir()


def test_legacy_sections_are_ignored_and_plan_keys_still_read(tmp_path):
    p = _write(
        tmp_path,
        MINIMAL_TOML
        + """
[build]
commands = ["make"]
state_dir = "~/custom/state"

[[build.gate]]
name = "lint"

[review]
enabled = true

[vibe_heal]
enabled = true

[unknown_table]
x = 1
""",
    )

    cfg = load_config(p)

    assert cfg.require_plan().workspace_dir == Path("docs")
    assert cfg.require_plan().phase_dir == Path("docs/phases")
    assert not hasattr(cfg, "build")
    assert not hasattr(cfg, "review")
    assert not hasattr(cfg, "vibe_heal")


def test_invalid_backend_messages_are_exact(tmp_path):
    with pytest.raises(ConfigError) as agent_exc:
        load_config(_write(tmp_path, MINIMAL_TOML + '\n[agent]\nbackend = "bogus"\n'))
    assert str(agent_exc.value) == "Invalid agent.backend 'bogus': must be 'claude', 'opencode' or 'pi'"

    with pytest.raises(ConfigError) as pr_exc:
        load_config(_write(tmp_path, MINIMAL_TOML + '\n[prose_review]\nbackend = "bogus"\n'))
    assert str(pr_exc.value) == "Invalid prose_review.backend 'bogus': must be 'claude', 'opencode' or 'pi'"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("", "en"),
        ('target_language = "en"\n', "en"),
        ('target_language = "es"\n', "es"),
        ('target_language = "ES "\n', "es"),
    ],
)
def test_target_language_valid(tmp_path, line, expected, caplog):
    cfg = load_config(_write(tmp_path, line + MINIMAL_TOML))

    assert cfg.target_language == expected
    assert not caplog.records


@pytest.mark.parametrize("line", ['target_language = "fr"\n', "target_language = 3\n", 'target_language = ""\n'])
def test_target_language_invalid_falls_back_with_one_warning(tmp_path, line, caplog):
    with caplog.at_level("WARNING"):
        cfg = load_config(_write(tmp_path, line + MINIMAL_TOML))

    assert cfg.target_language == "en"
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


WORK_ITEMS_TOML = """
[plan]
workspace_dir = "~/ws"
phase_dir = "~/ph"

[work_items]
label = "refine"
repository = "owner/repo"
"""


def test_work_items_valid_section_with_defaults(tmp_path):
    cfg = load_config(_write(tmp_path, WORK_ITEMS_TOML))
    wi = cfg.work_items
    assert wi is not None
    assert (wi.label, wi.repository, wi.checkout_path) == ("refine", "owner/repo", None)
    assert wi.host.name is None
    assert dict(wi.host.options) == {}
    assert wi.host.token_cmd is None
    assert wi.host.disclaimer is True
    assert cfg.require_work_items() is wi


def test_work_items_without_plan_loads_with_plan_none(tmp_path):
    body = '[work_items]\nlabel = "refine"\nrepository = "owner/repo"\n'
    cfg = load_config(_write(tmp_path, body))
    assert cfg.plan is None
    assert cfg.work_items is not None
    with pytest.raises(ConfigError, match=r"\[plan\]"):
        cfg.require_plan()


def test_config_with_neither_table_raises_work_items_message(tmp_path):
    p = _write(tmp_path, '[agent]\nbackend = "claude"\n')
    with pytest.raises(ConfigError, match=r"\[work_items\] section is required"):
        load_config(p)


def test_plan_command_on_config_with_neither_table_exits_with_work_items_message(tmp_path):
    from typer.testing import CliRunner

    from dotharness.spec_prism_flow.cli import app

    p = _write(tmp_path, '[agent]\nbackend = "claude"\n')
    result = CliRunner().invoke(app, ["plan", "draft-overview", "--config", str(p)])
    assert result.exit_code == 1
    assert "[work_items] section is required" in result.output


def test_work_items_with_partial_plan_still_raises(tmp_path):
    body = '[plan]\nphase_dir = "x"\n[work_items]\nlabel = "refine"\nrepository = "owner/repo"\n'
    p = _write(tmp_path, body)
    with pytest.raises(ConfigError, match=r"plan\.workspace_dir"):
        load_config(p)


def test_plan_only_config_has_no_work_items(tmp_path):
    cfg = load_config(_write(tmp_path, MINIMAL_TOML))
    assert cfg.work_items is None
    with pytest.raises(ConfigError, match=r"\[work_items\]"):
        cfg.require_work_items()


@pytest.mark.parametrize("missing", ["label", "repository"])
def test_work_items_missing_required_key_raises(tmp_path, missing):
    body = "\n".join(line for line in WORK_ITEMS_TOML.splitlines() if not line.startswith(missing))
    with pytest.raises(ConfigError, match=rf"work_items\.{missing} is required"):
        load_config(_write(tmp_path, body))


def test_work_items_non_string_label_raises(tmp_path):
    body = '[plan]\nworkspace_dir = "w"\nphase_dir = "p"\n[work_items]\nlabel = 3\nrepository = "o/r"\n'
    with pytest.raises(ConfigError, match=r"work_items\.label must be a non-empty string"):
        load_config(_write(tmp_path, body))


def test_work_items_checkout_path_expanded(tmp_path):
    cfg = load_config(_write(tmp_path, WORK_ITEMS_TOML + 'checkout_path = "~/clone"\n'))
    assert cfg.work_items is not None
    assert cfg.work_items.checkout_path == Path("~/clone").expanduser()
    assert cfg.work_items.host.working_directory == cfg.work_items.checkout_path


def test_work_items_host_selection_parsed(tmp_path):
    body = (
        WORK_ITEMS_TOML
        + '[work_items.host]\nname = "mod:attr"\ntoken_cmd = "echo secret"\n[work_items.host.options]\nk = "v"\n'
    )
    host = load_config(_write(tmp_path, body)).work_items.host  # ty: ignore[missing-union-attribute]
    assert host.name == "mod:attr"
    assert dict(host.options) == {"k": "v"}
    assert host.token_cmd == "echo secret"  # noqa: S105
    assert host.disclaimer is True


@pytest.mark.parametrize(
    ("host_body", "message"),
    [
        ('name = ""', r"host\.name must be a non-empty string"),
        ("name = 3", r"host\.name must be a non-empty string"),
        ('options = "x"', r"options must be a table"),
        ("[work_items.host.options]\nk = 1", r"options requires work_items\.host\.name"),
        ("token_cmd = 3", r"token_cmd must be a string"),
    ],
)
def test_work_items_host_invalid_raises(tmp_path, host_body, message):
    body = WORK_ITEMS_TOML + "[work_items.host]\n" + host_body + "\n"
    with pytest.raises(ConfigError, match=message):
        load_config(_write(tmp_path, body))


def test_agent_backend_comment_no_longer_says_unused():
    from dotharness.spec_prism_flow import config

    assert "unused (D6)" not in Path(config.__file__).read_text(encoding="utf-8")
