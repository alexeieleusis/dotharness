"""The ``pi`` backend: options. The argv builder and registration come with the backend itself."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PiOptions:
    """Flags for the ``pi`` backend. Callers choose every flag; nothing is on by default."""

    model: str | None = None
    thinking: str | None = None
    no_session: bool = False
    no_context_files: bool = False
    no_tools: bool = False
