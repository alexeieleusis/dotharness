from dotharness.sisyphus.refactor_input_rules import REFACTOR_INPUT_KEYS, refactor_input_problem

VALID = dict.fromkeys(REFACTOR_INPUT_KEYS)


def test_valid_and_empty() -> None:
    assert refactor_input_problem([]) is None
    assert refactor_input_problem([VALID, VALID]) is None


def test_not_a_list() -> None:
    assert refactor_input_problem({}) == "not a list"
    assert refactor_input_problem("x") == "not a list"


def test_entry_not_an_object() -> None:
    assert refactor_input_problem([VALID, 3]) == "entry is not an object"


def test_missing_keys_quoted_in_key_order() -> None:
    entry = {k: 1 for k in REFACTOR_INPUT_KEYS if k not in ("files", "head_before")}
    assert refactor_input_problem([entry]) == "'files, head_before'"
