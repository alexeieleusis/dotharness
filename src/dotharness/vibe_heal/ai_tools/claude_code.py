"""Claude Code specific helpers: parsing of the JSON output of ``claude --output-format json``."""

import json
from typing import cast

CLAUDE_TIMEOUT_SECONDS = 1200


def parse_modified_files(json_output: str, file_path: str) -> list[str]:
    """Parse JSON output to extract modified files.

    Args:
        json_output: JSON output from Claude CLI
        file_path: The file we asked Claude to fix

    Returns:
        List of modified file paths
    """
    try:
        data = json.loads(json_output)
    except json.JSONDecodeError:
        # If JSON parsing fails, assume the file was modified
        return [file_path]

    # Extract modified files from tool uses
    modified_files = extract_modified_files_from_data(data)

    # If we found specific modified files, return them
    if modified_files:
        return list(modified_files)

    # Otherwise, assume the target file was modified if JSON was valid
    return [file_path]


def extract_modified_files_from_data(data: dict | list) -> set[str]:
    """Extract modified files from Claude CLI JSON data.

    Args:
        data: Parsed JSON data from Claude CLI

    Returns:
        Set of modified file paths
    """
    modified_files: set[str] = set()

    if not isinstance(data, dict):
        return modified_files

    # Check for 'toolUses' or similar fields that indicate Edit/Write operations
    tool_uses = data.get("toolUses", [])
    if not isinstance(tool_uses, list):
        return modified_files
    for tool_use in tool_uses:
        file_path = extract_file_path_from_tool_use(tool_use)
        if file_path:
            modified_files.add(file_path)

    return modified_files


def extract_file_path_from_tool_use(tool_use: dict | list) -> str | None:
    """Extract file path from a tool use entry.

    Args:
        tool_use: Tool use dictionary

    Returns:
        File path if found, None otherwise
    """
    if not isinstance(tool_use, dict):
        return None

    tool_name = tool_use.get("name", "")
    # Edit and Write tools modify files
    if tool_name not in ("Edit", "Write"):
        return None

    # Extract file_path parameter if present
    params = tool_use.get("parameters", {})
    if isinstance(params, dict) and "file_path" in params:
        return cast(str, params["file_path"])

    return None
