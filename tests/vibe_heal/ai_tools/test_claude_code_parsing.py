"""Tests for the pure Claude output-parsing helpers."""

import json

from dotharness.vibe_heal.ai_tools.claude_code import (
    extract_file_path_from_tool_use,
    extract_modified_files_from_data,
    parse_modified_files,
)


def test_invalid_json_assumes_target_file() -> None:
    assert parse_modified_files("not json", "a.py") == ["a.py"]


def test_valid_json_without_tool_uses_assumes_target_file() -> None:
    assert parse_modified_files(json.dumps({"result": "ok"}), "a.py") == ["a.py"]


def test_tool_uses_override_target_file() -> None:
    data = {"toolUses": [{"name": "Edit", "parameters": {"file_path": "b.py"}}]}
    assert parse_modified_files(json.dumps(data), "a.py") == ["b.py"]


def test_non_dict_data_yields_no_files() -> None:
    assert extract_modified_files_from_data([1, 2]) == set()


def test_tool_use_filtering() -> None:
    assert extract_file_path_from_tool_use([]) is None
    assert extract_file_path_from_tool_use({"name": "Read", "parameters": {"file_path": "x"}}) is None
    assert extract_file_path_from_tool_use({"name": "Write", "parameters": {}}) is None
    assert extract_file_path_from_tool_use({"name": "Write", "parameters": []}) is None
    assert extract_file_path_from_tool_use({"name": "Write", "parameters": {"file_path": "x"}}) == "x"


def test_non_list_tool_uses_falls_back_to_target_file() -> None:
    for bad in (None, {"name": "Edit"}, "Edit"):
        assert parse_modified_files(json.dumps({"toolUses": bad}), "a.py") == ["a.py"]
        assert extract_modified_files_from_data({"toolUses": bad}) == set()
