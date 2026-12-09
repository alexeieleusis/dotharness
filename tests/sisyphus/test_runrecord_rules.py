"""Direct tests for the pure item-encoding rules."""

from __future__ import annotations

import hashlib

import pytest

from dotharness.sisyphus import runrecord
from dotharness.sisyphus.runrecord_rules import encode_item, fold_item, validate_record_data


def test_fold_item_only_ascii():
    assert fold_item("ENG-1 É") == "eng-1 É"


def test_encode_item_literal_and_hex():
    assert encode_item("ENG-1") == "eng-1"
    assert encode_item("a_b/c.d") == "a_5f" + "b_2fc_2ed"


def test_encode_item_long_uses_hash():
    item = "x" * 200
    out = encode_item(item)
    assert out == "x" * 50 + "__" + hashlib.sha256(item.encode()).hexdigest()


@pytest.mark.parametrize("bad", ["", None, 3])
def test_encode_item_rejects_non_string_or_empty(bad):
    with pytest.raises(ValueError):
        encode_item(bad)


def test_runrecord_reexports_same_objects():
    assert runrecord.encode_item is encode_item
    assert runrecord.fold_item is fold_item


def _good():
    return {
        "item": "ENG-1",
        "stage": None,
        "stage_status": None,
        "checkpoint": None,
        "started_at": "t",
        "updated_at": "t",
        "retries": {},
    }


def test_validate_accepts_minimal_record_case_insensitive_item():
    assert validate_record_data(_good(), "eng-1") is None


def test_validate_rejects_non_object_and_missing_field():
    assert validate_record_data([], "x") == "top level is not a JSON object"
    data = _good()
    del data["stage"]
    assert validate_record_data(data, "ENG-1") == "missing field 'stage'"


def test_validate_rejects_item_mismatch_and_bad_scalars():
    error = validate_record_data(_good(), "other")
    assert error is not None
    assert "does not match" in error
    data = _good()
    data["stage"] = 3
    assert validate_record_data(data, "ENG-1") == "field 'stage' must be a string or null"
    data = _good()
    data["stage_status"] = "bogus"
    assert validate_record_data(data, "ENG-1") == "field 'stage_status' has an unknown value"
    data = _good()
    data["started_at"] = 1
    assert validate_record_data(data, "ENG-1") == "field 'started_at' must be a string"


def test_validate_retries_resets_base_branch():
    for bad in ({"a": -1}, {"a": True}, {1: 1}, []):
        data = _good()
        data["retries"] = bad
        assert validate_record_data(data, "ENG-1") == "field 'retries' must map strings to non-negative integers"
    data = _good()
    data["resets"] = [{"at": "t", "stage": None, "keys": {}}]
    assert validate_record_data(data, "ENG-1") is None
    data["resets"] = [{"at": "t", "stage": 1, "keys": {}}]
    assert validate_record_data(data, "ENG-1") == "field 'resets' must be a list of reset events"
    data = _good()
    data["base_branch"] = ""
    assert validate_record_data(data, "ENG-1") == "field 'base_branch' must be a non-empty string"


def test_runrecord_reexports_stage_constants():
    assert runrecord.STAGE_STATUSES == ("in_progress", "complete")
