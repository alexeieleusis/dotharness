"""Direct tests for the pure item-encoding rules."""

from __future__ import annotations

import hashlib

import pytest

from dotharness.sisyphus import runrecord
from dotharness.sisyphus.runrecord_rules import encode_item, fold_item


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
