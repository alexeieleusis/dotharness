"""The ``claude`` backend: options, argv builder and registration."""

from dataclasses import dataclass
from pathlib import Path

from dotharness.backends import BackendBase, BackendName, register


@dataclass(frozen=True)
class ClaudeOptions:
    """Flags for the ``claude`` backend. Callers choose every flag; nothing is on by default."""

    print_mode: bool = True
    print_flag: str = "-p"
    skip_permissions: bool = False
    permission_mode: str | None = None
    disable_slash_commands: bool = False
    output_format: str | None = None
    allowed_tools: str | None = None
    tools: str | None = None
    disallowed_tools: str | None = None
    model: str | None = None


def build_claude_command(
    prompt: str,
    *,
    print_mode: bool = True,
    print_flag: str = "-p",
    skip_permissions: bool = False,
    permission_mode: str | None = None,
    disable_slash_commands: bool = False,
    output_format: str | None = None,
    allowed_tools: str | None = None,
    tools: str | None = None,
    disallowed_tools: str | None = None,
    model: str | None = None,
) -> list[str]:
    """Build the ``claude`` argv. Callers choose every flag; nothing is on by default."""
    cmd = ["claude"]
    if skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    if disable_slash_commands:
        cmd.append("--disable-slash-commands")
    if print_mode:
        cmd += [print_flag, prompt]
    else:
        cmd.append(prompt)
    if output_format:
        cmd += ["--output-format", output_format]
    if permission_mode:
        cmd += ["--permission-mode", permission_mode]
    if allowed_tools:
        cmd += ["--allowedTools", allowed_tools]
    if tools is not None:  # "" is meaningful: it removes every built-in tool
        cmd += ["--tools", tools]
    if disallowed_tools:
        cmd += ["--disallowedTools", disallowed_tools]
    if model:
        cmd += ["--model", model]
    return cmd


class ClaudeBackend(BackendBase):
    name = BackendName.CLAUDE
    executable = "claude"
    survivor_process_name: str | None = "claude"
    options_type = ClaudeOptions

    def build_command(self, text: str, options: ClaudeOptions) -> list[str]:
        return build_claude_command(
            text,
            print_mode=options.print_mode,
            print_flag=options.print_flag,
            skip_permissions=options.skip_permissions,
            permission_mode=options.permission_mode,
            disable_slash_commands=options.disable_slash_commands,
            output_format=options.output_format,
            allowed_tools=options.allowed_tools,
            tools=options.tools,
            disallowed_tools=options.disallowed_tools,
            model=options.model,
        )

    def prompt_reference(self, path: Path) -> str:
        return f"Read {path} and follow the instructions exactly."


register(ClaudeBackend())
