from dotharness.sisyphus.git_output_rules import count_lines, parse_name_status, parse_numstat_added


def test_name_status_keeps_order_and_skips_renames_and_copies() -> None:
    out = "A\0a.py\0R090\0old.py\0new.py\0M\0b.py\0C100\0x\0y\0D\0c.py\0"
    assert parse_name_status(out) == [("A", "a.py"), ("M", "b.py"), ("D", "c.py")]


def test_name_status_empty_and_truncated() -> None:
    assert parse_name_status("") == []
    assert parse_name_status("A") == []


def test_numstat_added_parses_first_line() -> None:
    assert parse_numstat_added("12\t3\tf.py\n") == 12
    assert parse_numstat_added("0\t0\tf.py\n") == 0


def test_numstat_added_none_for_binary_or_unparsable() -> None:
    assert parse_numstat_added("-\t-\timg.png\n") is None
    assert parse_numstat_added("") is None
    assert parse_numstat_added("12 3 f.py") is None


def test_count_lines() -> None:
    assert count_lines("") == 0
    assert count_lines("a") == 1
    assert count_lines("a\n") == 1
    assert count_lines("a\nb") == 2
    assert count_lines("\n") == 1
