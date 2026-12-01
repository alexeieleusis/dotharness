"""The ``pi`` backend: argv builder, backend object, launch and consumer profiles."""

import logging
import os
import textwrap
from pathlib import Path

import pytest

from dotharness import ai_backend, backends
from dotharness.ai_backend import launch, select_backend
from dotharness.backends import BackendName
from dotharness.backends.claude import ClaudeOptions
from dotharness.backends.pi import PiOptions, build_pi_command


def test_default_argv_is_print_then_double_dash_then_prompt() -> None:
    assert build_pi_command("hi") == ["pi", "--print", "--", "hi"]


def test_each_field_maps_to_its_flag() -> None:
    assert build_pi_command("p", model="m")[2:4] == ["--model", "m"]
    assert build_pi_command("p", thinking="high")[2:4] == ["--thinking", "high"]
    assert build_pi_command("p", no_session=True)[2] == "--no-session"
    assert build_pi_command("p", no_context_files=True)[2] == "--no-context-files"
    assert build_pi_command("p", no_tools=True)[2] == "--no-tools"


def test_all_fields_ordering_and_prompt_after_separator() -> None:
    cmd = build_pi_command(
        "--looks-like-a-flag", model="m", thinking="low", no_session=True, no_context_files=True, no_tools=True
    )
    assert cmd == [
        "pi",
        "--print",
        "--model",
        "m",
        "--thinking",
        "low",
        "--no-session",
        "--no-context-files",
        "--no-tools",
        "--",
        "--looks-like-a-flag",
    ]


def test_backend_object_and_registration() -> None:
    backend = backends.get("pi")
    assert backend.name is BackendName.PI
    assert backend.executable == "pi"
    assert backend.survivor_process_name is None
    assert backend.options_type is PiOptions
    assert backend.monitor_cwd(PiOptions()) is False
    assert "pi" in backends.names()
    assert select_backend("pi") is BackendName.PI
    assert backend.build_command("x", PiOptions(no_session=True)) == ["pi", "--print", "--no-session", "--", "x"]


async def test_launch_pi_delivers_prompt_file_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setattr(ai_backend, "TMP_DIR", tmp_path / "tmpdir")
    log = tmp_path / "argv.log"
    exe = bin_dir / "pi"
    exe.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            for a in "$@"; do echo "$a" >> {log}; done
            for a in "$@"; do last="$a"; done
            cat "${{last#@}}" >> {log}
            """
        )
    )
    exe.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    result = await launch("pi", "PROMPT BODY", cwd=work, timeout=10, backend_options=PiOptions(no_session=True))
    assert result.returncode == 0
    lines = log.read_text().splitlines()
    assert lines[:3] == ["--print", "--no-session", "--"]
    assert lines[3].startswith(f"@{tmp_path / 'tmpdir'}")
    assert lines[4] == "PROMPT BODY"
    assert list((tmp_path / "tmpdir").glob("*")) == []


async def test_launch_pi_missing_executable_is_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(ai_backend, "TMP_DIR", tmp_path / "tmpdir")
    result = await launch("pi", "p", cwd=tmp_path, timeout=5)
    assert result.not_found


async def test_launch_pi_rejects_other_options(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="does not apply to the pi backend"):
        await launch("pi", "p", cwd=tmp_path, timeout=5, backend_options=ClaudeOptions())


async def test_no_argv_env_or_prompt_in_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sentinel = "tok-SENTINEL-0123456789abcdef"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setattr(ai_backend, "TMP_DIR", tmp_path / "tmpdir")
    exe = bin_dir / "pi"
    exe.write_text("#!/bin/sh\nexit 1\n")
    exe.chmod(0o755)
    with caplog.at_level(logging.DEBUG):
        result = await launch(
            "pi",
            sentinel,
            cwd=tmp_path,
            timeout=10,
            env={"API_TOKEN": sentinel},
            backend_options=PiOptions(model=sentinel),
            max_retries=1,
            retry_on_nonzero=True,
        )
    assert sentinel not in caplog.text
    assert sentinel not in result.stdout + result.stderr


def test_consumer_profiles_use_pi_with_no_session(tmp_path: Path) -> None:
    from dotharness.sisyphus import present
    from dotharness.spec_prism_flow.prose_review import _backend_options

    assert present._options("pi") == PiOptions(no_session=True)
    assert _backend_options("pi", tmp_path) == PiOptions(no_session=True)


async def test_pr_review_adapter_runs_pi_with_no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    from dotharness.pr_review import backend as pr_backend
    from dotharness.subprocess_runner import RunResult

    seen: dict[str, object] = {}

    async def fake_launch(name: str, prompt: str, **kw: object) -> RunResult:
        seen["name"] = name
        seen["options"] = kw["backend_options"]
        return RunResult(returncode=0, stdout="", stderr="", timed_out=False, not_found=False)

    monkeypatch.setattr(pr_backend, "launch", fake_launch)
    adapter = pr_backend.Backend("pi", 1, [], {})
    await adapter.run("do it", "/w", opencode_dir="/ignored")
    assert seen == {"name": "pi", "options": PiOptions(no_session=True)}


async def test_sisyphus_agent_runner_pi_profile(tmp_path: Path) -> None:
    from dotharness.sisyphus import agent
    from dotharness.subprocess_runner import RunResult

    calls: list[tuple[str, object]] = []

    async def fake(name: str, prompt: str, **kw: object) -> RunResult:
        calls.append((name, kw["backend_options"]))
        return RunResult(returncode=0, stdout="", stderr="", timed_out=False, not_found=False)

    runner = agent.make_agent_runner("pi", tmp_path, fake, timeout_minutes=1)  # type: ignore[arg-type]
    await runner("p")
    assert calls == [("pi", PiOptions(no_session=True))]
