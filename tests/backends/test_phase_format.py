from dotharness.backends import BackendName
from dotharness.backends.phases import PhaseResolution, format_phase


def test_backend_name_str_is_plain_value() -> None:
    assert str(BackendName.CLAUDE) == "claude"


def test_format_without_model() -> None:
    record = PhaseResolution(phase="build", backend=BackendName.CLAUDE, model=None, source="phase")
    assert format_phase(record) == "phase build -> backend claude"


def test_format_with_model() -> None:
    record = PhaseResolution(phase="review", backend=BackendName.PI, model="anthropic/sonnet", source="tool default")
    assert format_phase(record) == "phase review -> backend pi [model anthropic/sonnet]"


def test_format_ignores_source() -> None:
    a = PhaseResolution(phase="build", backend=BackendName.CLAUDE, model=None, source="phase")
    b = PhaseResolution(phase="build", backend=BackendName.CLAUDE, model=None, source="tool-level")
    assert format_phase(a) == format_phase(b)
