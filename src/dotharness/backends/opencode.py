"""The ``opencode`` backend: options, argv builder, guards hooks and registration."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotharness.backends import BackendBase, BackendName, register
from dotharness.opencode_guards import assert_no_opencode_plugins


@dataclass(frozen=True)
class OpencodeOptions:
    """Flags and guards for the ``opencode`` backend. Callers choose every flag; nothing is on by default."""

    standalone: bool = False
    auto: bool = False
    opencode_dir: str | Path | None = None
    model: str | None = None
    monitor_cwd: bool = False
    check_plugins: bool = False


def build_opencode_command(
    prompt: str,
    *,
    standalone: bool = False,
    auto: bool = False,
    opencode_dir: str | Path | None = None,
    model: str | None = None,
) -> list[str]:
    """Build the ``opencode run`` argv. Callers choose every flag; nothing is on by default."""
    cmd = ["opencode", "run"]
    if standalone:
        cmd.append("--standalone")
    if auto:
        cmd.append("--auto")
    if opencode_dir:
        cmd += ["--dir", str(opencode_dir)]
    cmd.append(prompt)
    if model:
        cmd += ["-m", model]
    return cmd


class OpencodeBackend(BackendBase):
    name = BackendName.OPENCODE
    executable = "opencode"
    survivor_process_name: str | None = "opencode"
    options_type = OpencodeOptions

    def build_command(self, text: str, options: OpencodeOptions) -> list[str]:
        return build_opencode_command(
            text,
            standalone=options.standalone,
            auto=options.auto,
            opencode_dir=options.opencode_dir,
            model=options.model,
        )

    def prompt_reference(self, path: Path) -> str:
        return f"Read {path} and follow the instructions exactly."

    async def before_run(self, options: OpencodeOptions, cwd: str, env: Mapping[str, str]) -> None:
        if options.check_plugins:
            await assert_no_opencode_plugins(cwd, env)

    def monitor_cwd(self, options: OpencodeOptions) -> bool:
        return options.monitor_cwd


register(OpencodeBackend())
