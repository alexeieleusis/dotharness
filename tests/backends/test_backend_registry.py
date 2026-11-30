"""The Backend registry, the BackendName enum and the launcher's use of both."""

from pathlib import Path
from typing import Any

import pytest

from dotharness import backends
from dotharness.ai_backend import BACKEND_NAMES, ClaudeOptions, OpencodeOptions, _resolve_options, select_backend
from dotharness.backends import BackendBase, BackendName, claude, opencode


def test_registry_names_equal_enum_members() -> None:
    assert set(backends.names()) == set(BackendName)
    assert len(backends.names()) == len(BackendName)
    assert backends.names() == BACKEND_NAMES


def test_enum_members_compare_equal_to_plain_strings() -> None:
    assert BackendName.CLAUDE == "claude"
    assert select_backend("opencode") == "opencode"
    assert isinstance(select_backend("claude"), BackendName)


def test_get_returns_registered_backend() -> None:
    assert backends.get("claude").name is BackendName.CLAUDE
    assert backends.get("opencode").options_type is OpencodeOptions


def test_get_unknown_raises_existing_message_format() -> None:
    with pytest.raises(ValueError, match=r"^Unknown backend: 'codex' \(expected one of: claude, opencode, pi\)$"):
        backends.get("codex")


def test_register_rejects_duplicate_name() -> None:
    with pytest.raises(ValueError, match="already registered"):
        backends.register(claude.ClaudeBackend())


def test_register_rejects_name_outside_backend_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backends, "_REGISTRY", dict(backends._REGISTRY))

    class Fake(claude.ClaudeBackend):
        name = "fake"  # type: ignore[assignment]

    with pytest.raises(ValueError, match="not a BackendName member: 'fake'"):
        backends.register(Fake())
    assert "fake" not in backends._REGISTRY
    assert backends.names() == tuple(BackendName)
    with pytest.raises(ValueError, match=r"^Unknown backend: 'nope'"):
        backends.get("nope")


def test_register_adds_and_names_lists_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backends, "_REGISTRY", dict(backends._REGISTRY))
    # Only BackendName members can be registered; remove one first to re-register a stand-in.
    del backends._REGISTRY["claude"]
    stand_in = claude.ClaudeBackend()
    assert backends.register(stand_in) is stand_in
    assert backends.get("claude") is stand_in


def test_describe_names_reads_as_prose(monkeypatch: pytest.MonkeyPatch) -> None:
    assert backends.describe_names() == "'claude', 'opencode' or 'pi'"
    monkeypatch.setattr(backends, "names", lambda: ("a", "b", "c"))
    assert backends.describe_names() == "'a', 'b' or 'c'"
    monkeypatch.setattr(backends, "names", lambda: ("a",))
    assert backends.describe_names() == "'a'"


def test_resolve_options_none_yields_default_of_the_backends_type() -> None:
    assert _resolve_options(backends.get("claude"), None) == ClaudeOptions()
    assert _resolve_options(backends.get("opencode"), None) == OpencodeOptions()


def test_resolve_options_mismatch_raises_type_error() -> None:
    with pytest.raises(TypeError, match="OpencodeOptions does not apply to the claude backend"):
        _resolve_options(backends.get("claude"), OpencodeOptions())
    with pytest.raises(TypeError, match="ClaudeOptions does not apply to the opencode backend"):
        _resolve_options(backends.get("opencode"), ClaudeOptions())


def test_hooks_default_to_no_ops() -> None:
    backend = backends.get("claude")
    assert backend.monitor_cwd(ClaudeOptions()) is False
    assert isinstance(backend, BackendBase)


def test_opencode_monitor_cwd_follows_options() -> None:
    backend = backends.get("opencode")
    assert backend.monitor_cwd(OpencodeOptions(monitor_cwd=True)) is True
    assert backend.monitor_cwd(OpencodeOptions()) is False


async def test_opencode_before_run_checks_plugins_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, Any]] = []

    async def fake(cwd: str | Path, env: Any = None) -> None:
        calls.append((cwd, env))

    monkeypatch.setattr(opencode, "assert_no_opencode_plugins", fake)
    backend = backends.get("opencode")
    await backend.before_run(OpencodeOptions(), "/w", {})
    assert calls == []
    await backend.before_run(OpencodeOptions(check_plugins=True), "/w", {"K": "v"})
    assert calls == [("/w", {"K": "v"})]


def test_prompt_reference_per_backend() -> None:
    # R-16: only Pi passed W0 for the @path form; claude and opencode keep the sentence.
    sentence = "Read /t/p.md and follow the instructions exactly."
    assert backends.get("claude").prompt_reference(Path("/t/p.md")) == sentence
    assert backends.get("opencode").prompt_reference(Path("/t/p.md")) == sentence
    assert backends.get("pi").prompt_reference(Path("/t/p with space/p.md")) == "@/t/p with space/p.md"


async def test_survivor_check_is_skipped_without_a_process_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from dotharness import ai_backend

    seen: list[list[str]] = []

    async def fake_run(cmd: list[str], **_kw: Any) -> Any:
        seen.append(cmd)
        return None

    monkeypatch.setattr(ai_backend, "run", fake_run)

    class Nameless(claude.ClaudeBackend):
        survivor_process_name = None

    await ai_backend._warn_if_backend_survived(Nameless(), "")
    assert seen == []


def test_consumer_messages_name_the_registered_backends(tmp_path: Path) -> None:
    from dotharness.pr_review.config import ConfigError as PrConfigError
    from dotharness.pr_review.config import _parse_harness_section
    from dotharness.sisyphus import agent, present
    from dotharness.sisyphus.config import AGENT_BACKENDS, ConfigError
    from dotharness.spec_prism_flow.config import ConfigError as SpecError
    from dotharness.spec_prism_flow.config import parse_backend

    with pytest.raises(PrConfigError, match="must be 'claude', 'opencode' or 'pi'"):
        _parse_harness_section({"backend": "bogus"})
    with pytest.raises(SpecError, match="must be 'claude', 'opencode' or 'pi'"):
        parse_backend("bogus", "agent.backend")
    with pytest.raises(ConfigError, match="to run an agent") as run_exc:
        agent.make_agent_runner("bogus", tmp_path, timeout_minutes=1)
    assert "'claude', 'opencode' or 'pi'" in str(run_exc.value)
    with pytest.raises(ConfigError, match="'claude', 'opencode' or 'pi' to present stop texts"):
        present._options("bogus")
    assert backends.names() == AGENT_BACKENDS


def test_pr_review_adapter_rejects_unknown_backend_via_registry() -> None:
    from dotharness.pr_review.backend import Backend

    with pytest.raises(ValueError, match=r"Unknown backend: 'bogus' \(expected one of: claude, opencode, pi\)"):
        Backend("bogus", 1, [], {})
