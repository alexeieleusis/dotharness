"""The ``pi`` backend: options, argv builder and registration."""

from dataclasses import dataclass
from pathlib import Path

from dotharness.backends import BackendBase, BackendName, register


@dataclass(frozen=True)
class PiOptions:
    """Flags for the ``pi`` backend. Callers choose every flag; nothing is on by default."""

    model: str | None = None
    thinking: str | None = None
    no_session: bool = False
    no_context_files: bool = False
    no_tools: bool = False


def build_pi_command(
    prompt: str,
    *,
    model: str | None = None,
    thinking: str | None = None,
    no_session: bool = False,
    no_context_files: bool = False,
    no_tools: bool = False,
) -> list[str]:
    """Build the ``pi --print`` argv. The prompt follows ``--`` so that it is never read as a flag."""
    cmd = ["pi", "--print"]
    if model:
        cmd += ["--model", model]
    if thinking:
        cmd += ["--thinking", thinking]
    if no_session:
        cmd.append("--no-session")
    if no_context_files:
        cmd.append("--no-context-files")
    if no_tools:
        cmd.append("--no-tools")
    cmd += ["--", prompt]
    return cmd


class PiBackend(BackendBase):
    name = BackendName.PI
    executable = "pi"
    # A running pi shows up as plain ``pi`` in ps, which would match unrelated sessions: skip the survivor check.
    survivor_process_name: str | None = None
    options_type = PiOptions

    def build_command(self, text: str, options: PiOptions) -> list[str]:
        return build_pi_command(
            text,
            model=options.model,
            thinking=options.thinking,
            no_session=options.no_session,
            no_context_files=options.no_context_files,
            no_tools=options.no_tools,
        )

    def prompt_reference(self, path: Path) -> str:
        return f"@{path}"


register(PiBackend())
