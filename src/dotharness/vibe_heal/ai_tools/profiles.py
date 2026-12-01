"""Per-backend vibe_heal profiles: display name, launcher options and output parsing, keyed by backend name."""

from collections.abc import Callable
from dataclasses import dataclass

from dotharness.ai_backend import BackendOptions
from dotharness.backends import BackendName
from dotharness.backends.claude import ClaudeOptions
from dotharness.backends.opencode import OpencodeOptions
from dotharness.backends.pi import PiOptions
from dotharness.vibe_heal.ai_tools.output import parse_modified_files


def _assume_target_modified(_stdout: str, file_path: str) -> list[str]:
    """Backends without structured output are assumed to have edited the one target file."""
    return [file_path]


@dataclass(frozen=True)
class BackendProfile:
    """What vibe_heal needs to know about one backend.

    vibe_heal runs every backend unrestricted (no tool or permission limits).
    """

    display_name: str
    options: Callable[[str | None], BackendOptions]
    parse_modified_files: Callable[[str, str], list[str]] = _assume_target_modified


PROFILES: dict[str, BackendProfile] = {
    BackendName.CLAUDE: BackendProfile(
        display_name="Claude Code",
        options=lambda _model: ClaudeOptions(skip_permissions=True, print_flag="--print", output_format="json"),
        parse_modified_files=parse_modified_files,
    ),
    BackendName.OPENCODE: BackendProfile(
        display_name="OpenCode",
        options=lambda model: OpencodeOptions(model=model),
    ),
    BackendName.PI: BackendProfile(
        display_name="Pi",
        # R-15: every Pi profile sets no_session; the dataclass default stays False
        options=lambda model: PiOptions(model=model, no_session=True),
    ),
}
