"""Run ``run_refine_agent`` through the real ``launch`` against a stub backend executable (no model, no network)."""

import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from dotharness.ai_backend import TMP_DIR
from dotharness.backends import BackendName
from dotharness.backends.opencode import OpencodeOptions, build_opencode_command
from dotharness.backends.pi import PiOptions, build_pi_command
from dotharness.language import TEMPLATE_SECTION_TITLES, language_directive, with_language_directive
from dotharness.spec_prism_flow.prose_review import NO_TOOLS_PROFILES, READ_ONLY_PROFILES
from dotharness.spec_prism_flow.refine_agent import run_refine_agent, validate_refined_output

StubFactory = Callable[[str], Path]

PROMPT = "line one with spaces\n$HOME `uname` \"quoted\" 'single' ; rm -rf / | & > <\n\nlast line é\n"


def _stub_document() -> str:
    return "\n".join(f"## {n}. {title}\n\ntext\n" for n, title in enumerate(TEMPLATE_SECTION_TITLES, start=1))


_STUB_TEMPLATE = """#!{python}
import json, os, sys
with open({record!r}, "w", encoding="utf-8") as handle:
    json.dump({{"argv": sys.argv[1:], "cwd": os.getcwd()}}, handle)
sys.stdout.write({document!r})
"""


@pytest.fixture
def stub_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StubFactory:
    """Factory: ``stub_backend("claude")`` puts a stub executable of that name first on PATH and returns the path of
    the JSON record file (``{"argv": [...], "cwd": "..."}``) it writes when run. Its stdout is a valid refined document."""
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    monkeypatch.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    def make(executable: str) -> Path:
        record = tmp_path / f"{executable}-record.json"
        script = stub_dir / executable
        script.write_text(_STUB_TEMPLATE.format(python=sys.executable, record=str(record), document=_stub_document()))
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return record

    return make


def _read(record: Path) -> tuple[list[str], str]:
    data = json.loads(record.read_text(encoding="utf-8"))
    return data["argv"], data["cwd"]


def _assert_prompt_inline(argv: list[str]) -> None:
    assert argv.count(PROMPT) == 1, "prompt is not passed as exactly one argv element"
    for element in argv:
        assert not element.startswith(str(TMP_DIR)), "a temp prompt file path was passed"
        assert "and follow the instructions exactly" not in element, "a prompt-file reference was passed"


async def test_grounded_claude_passes_prompt_inline_with_read_only_tools(stub_backend, tmp_path):
    record = stub_backend("claude")
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    out = await run_refine_agent("claude", PROMPT, checkout_path=checkout)

    argv, cwd = _read(record)
    _assert_prompt_inline(argv)
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert argv[argv.index("--permission-mode") + 1] == "default"
    assert argv[argv.index("--disallowedTools") + 1] == "Bash,Write,Edit,WebFetch"
    assert "--disable-slash-commands" in argv
    assert Path(cwd).resolve() == checkout.resolve()
    assert validate_refined_output(out).ok


async def test_ungrounded_claude_passes_prompt_inline_with_no_tools_in_scratch(stub_backend, tmp_path, monkeypatch):
    record = stub_backend("claude")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    test_cwd = tmp_path / "elsewhere"
    test_cwd.mkdir()
    monkeypatch.chdir(test_cwd)

    out = await run_refine_agent("claude", PROMPT, checkout_path=None)

    argv, cwd = _read(record)
    _assert_prompt_inline(argv)
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--permission-mode") + 1] == "default"
    assert argv[argv.index("--disallowedTools") + 1] == "Bash,Write,Edit,WebFetch"
    assert "--disable-slash-commands" in argv
    scratch = Path(cwd)
    assert scratch.name.startswith("refine-work-item-")
    assert scratch.resolve() not in (checkout.resolve(), test_cwd.resolve())
    assert not scratch.exists()
    assert validate_refined_output(out).ok


def _expected_argv(backend: BackendName, profiles: dict, directory: Path) -> list[str]:
    """The argv (without the executable) the profile table asks for, built by the backend's own command builder."""
    options = profiles[backend](directory)
    if backend == BackendName.OPENCODE:
        assert isinstance(options, OpencodeOptions)
        cmd = build_opencode_command(
            PROMPT, standalone=options.standalone, auto=options.auto, opencode_dir=options.opencode_dir
        )
    else:
        assert isinstance(options, PiOptions)
        cmd = build_pi_command(
            PROMPT, no_session=options.no_session, no_context_files=options.no_context_files, no_tools=options.no_tools
        )
    return cmd[1:]


def _assert_pi_prompt_after_separator(argv: list[str]) -> None:
    separator = argv.index("--")
    assert separator < len(argv) - 1
    assert argv[separator + 1] == PROMPT


@pytest.mark.parametrize("backend", [BackendName.OPENCODE, BackendName.PI])
async def test_grounded_run_passes_prompt_inline_with_read_only_profile(backend, stub_backend, tmp_path):
    record = stub_backend(str(backend))
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    out = await run_refine_agent(str(backend), PROMPT, checkout_path=checkout)

    argv, cwd = _read(record)
    _assert_prompt_inline(argv)
    assert argv == _expected_argv(backend, READ_ONLY_PROFILES, checkout)
    assert "--model" not in argv
    assert "-m" not in argv
    assert Path(cwd).resolve() == checkout.resolve()
    if backend == BackendName.OPENCODE:
        assert "--standalone" in argv
        assert "--auto" not in argv
        assert argv[argv.index("--dir") + 1] == str(checkout)
    else:
        assert "--no-session" in argv
        assert "--no-tools" in argv
        assert "--no-context-files" not in argv
        _assert_pi_prompt_after_separator(argv)
    assert validate_refined_output(out).ok
    assert out == _stub_document()


@pytest.mark.parametrize("backend", [BackendName.OPENCODE, BackendName.PI])
async def test_ungrounded_run_passes_prompt_inline_with_no_tools_profile_in_scratch(
    backend, stub_backend, tmp_path, monkeypatch
):
    record = stub_backend(str(backend))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    test_cwd = tmp_path / "elsewhere"
    test_cwd.mkdir()
    monkeypatch.chdir(test_cwd)

    out = await run_refine_agent(str(backend), PROMPT, checkout_path=None)

    argv, cwd = _read(record)
    scratch = Path(cwd)
    _assert_prompt_inline(argv)
    assert argv == _expected_argv(backend, NO_TOOLS_PROFILES, scratch)
    assert "--model" not in argv
    assert "-m" not in argv
    if backend == BackendName.OPENCODE:
        assert "--standalone" in argv
        assert "--auto" not in argv
        assert Path(argv[argv.index("--dir") + 1]).resolve() == scratch.resolve()
    else:
        assert "--no-session" in argv
        assert "--no-tools" in argv
        assert "--no-context-files" in argv
        _assert_pi_prompt_after_separator(argv)
    assert scratch.name.startswith("refine-work-item-")
    assert scratch.resolve() not in (checkout.resolve(), test_cwd.resolve())
    assert not scratch.exists()
    assert validate_refined_output(out).ok
    assert out == _stub_document()


_ALL_BACKENDS = [BackendName.CLAUDE, BackendName.OPENCODE, BackendName.PI]


@pytest.mark.parametrize("backend", _ALL_BACKENDS)
async def test_spanish_directive_reaches_argv_exactly_once(backend, stub_backend, tmp_path):
    """FR-28 / FR-26: ``target_language="es"`` through the real ``launch``, on claude, opencode and pi alike."""
    record = stub_backend(str(backend))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    directive = language_directive("es")
    assert directive
    assert directive not in PROMPT

    out = await run_refine_agent(str(backend), PROMPT, checkout_path=checkout, target_language="es", timeout=30)

    argv, _ = _read(record)
    expected = with_language_directive(PROMPT, "es")
    assert argv.count(expected) == 1, "argv does not carry exactly one prompt plus directive element"
    prompt_element = argv[argv.index(expected)]
    assert prompt_element.count(directive) == 1, "the directive does not occur exactly once in the prompt element"
    assert sum(element.count(directive) for element in argv) == 1, "the directive occurs outside the prompt element"
    assert validate_refined_output(out).ok


@pytest.mark.parametrize("backend", _ALL_BACKENDS)
@pytest.mark.parametrize("language_kwargs", [{"target_language": "en"}, {}], ids=["en", "default"])
async def test_english_and_default_leave_prompt_unchanged(backend, language_kwargs, stub_backend, tmp_path):
    """FR-26: for ``en`` and for the omitted argument the argv prompt equals the input prompt, no directive."""
    record = stub_backend(str(backend))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    spanish = language_directive("es")

    out = await run_refine_agent(str(backend), PROMPT, checkout_path=checkout, timeout=30, **language_kwargs)

    argv, _ = _read(record)
    assert argv.count(PROMPT) == 1, "argv does not carry the unchanged prompt as exactly one element"
    assert not any(spanish in element for element in argv), "a language directive was added"
    assert validate_refined_output(out).ok
