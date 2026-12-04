from dotharness.pr_review.runners.local_review import prompts


def test_cap_keeps_short_log_untouched():
    assert prompts.cap_change_description("H\n", "abc", False) == "H\nabc"


def test_cap_marks_already_truncated_log():
    assert prompts.cap_change_description("H\n", "abc", True) == "H\nabc\n(truncated)"


def test_cap_cuts_at_line_boundary_within_limit():
    log = "\n".join(["x" * 99] * 400)
    out = prompts.cap_change_description("H\n", log, False)
    assert len(out) <= prompts.MAX_DESCRIPTION_CHARS
    assert out.endswith("\n(truncated)")
    assert out.split("\n")[-2] == "x" * 99
