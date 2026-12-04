from dotharness.pr_review.runners.local_review.review import _head_moved_problem, _tracked_changes_problem


def test_head_moved_problem() -> None:
    assert _head_moved_problem("b", "a") == "HEAD moved from a to b"
    assert _head_moved_problem("a", "a") is None
    assert _head_moved_problem("", "a") is None


def test_tracked_changes_problem() -> None:
    assert _tracked_changes_problem(0, "", "") is None
    assert _tracked_changes_problem(0, " \n", "") is None
    assert _tracked_changes_problem(1, "", " boom \n") == "git status failed: boom"
    assert _tracked_changes_problem(0, " M a.py\n?? b\n\nA  c.py\n", "") == "tracked files changed: a.py, b, c.py"
