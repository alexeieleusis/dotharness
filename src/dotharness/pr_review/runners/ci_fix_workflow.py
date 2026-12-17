"""Finding a workflow step's ``run:`` command in ``.github/workflows/`` for the ci-fix runner.

A small line-based reader (no YAML dependency); pure apart from reading the workflow files.
"""

import re
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path


@dataclass(frozen=True)
class _Step:
    name: str
    command: str
    working_dir: str  # relative to the repo root; "" for the root


_WD_RE = re.compile(r"^\s+working-directory:\s*(\S.*?)\s*$")
_JOB_KEY_RE = re.compile(r"^ {2}[\w.-]+:\s*$")
_DASH_RE = re.compile(r"^(\s*)-\s")


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _first_wd(lines: list[str]) -> str:
    for line in lines:
        m = _WD_RE.match(line)
        if m and "${{" not in m.group(1):
            return _unquote(m.group(1))
    return ""


def _block_scalar(following: list[str], key_indent: int) -> str:
    """The body of a ``|`` / ``>`` block: the lines after the key that are indented deeper than it."""
    block = []
    for follow in following:
        if follow.strip() and len(follow) - len(follow.lstrip()) <= key_indent:
            break
        block.append(follow)
    indent = min((len(b) - len(b.lstrip()) for b in block if b.strip()), default=0)
    return "\n".join(b[indent:] for b in block).strip()


def _step_field(step: list[str], key: str, key_indent: int) -> str | None:
    """Value of ``key:`` at ``key_indent`` inside a step; handles ``|`` and ``>`` blocks."""
    prefix = " " * key_indent
    for i, line in enumerate(step):
        text = prefix + line.lstrip()[2:] if i == 0 and line.lstrip().startswith("- ") else line
        if not text.startswith(prefix + key + ":"):
            continue
        value = text[len(prefix) + len(key) + 1 :].strip()
        if value[:1] in ("|", ">"):
            return _block_scalar(step[i + 1 :], key_indent)
        return _unquote(value)
    return None


def _split_steps(lines: list[str]) -> list[tuple[list[str], int]]:
    """Split the lines after ``steps:`` into (step lines, key indent) pairs."""
    steps: list[tuple[list[str], int]] = []
    dash_indent: int | None = None
    for line in lines:
        m = _DASH_RE.match(line)
        if m and (dash_indent is None or len(m.group(1)) == dash_indent):
            dash_indent = len(m.group(1))
            steps.append(([line], dash_indent + 2))
        elif steps:
            steps[-1][0].append(line)
    return steps


def _workflow_matches(path: Path, lines: list[str], workflow: str) -> bool:
    """Whether a workflow file is the one the host names ``workflow`` (its ``name:``, else its repo-relative path)."""
    top = next((line for line in lines if line.startswith("name:")), None)
    declared = _unquote(top[len("name:") :]) if top else f".github/workflows/{path.name}"
    return declared == workflow


def find_step_command(wdir: str, step_name: str, workflow: str = "") -> _Step | None:
    """Find the ``run:`` command of the workflow step called ``step_name``.

    Step names such as ``Run tests`` repeat across workflows, so when ``workflow`` is given only the
    workflow file with that name is searched.

    A small line-based reader (no YAML dependency): it understands the standard two-space layout
    and takes the working directory from the step, else the job's ``defaults``, else the workflow's.
    A step whose command uses a ``${{ }}`` expression cannot be run locally and is not returned.
    """
    for path in sorted((Path(wdir) / ".github" / "workflows").glob("*.y*ml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        if workflow and not _workflow_matches(path, lines, workflow):
            continue
        found = _step_in_workflow(lines, step_name)
        if found:
            return found
    return None


def _step_in_workflow(lines: list[str], step_name: str) -> _Step | None:
    jobs_at = next((i for i, line in enumerate(lines) if line.rstrip() == "jobs:"), None)
    if jobs_at is None:
        return None
    file_wd = _first_wd(lines[:jobs_at])
    body = lines[jobs_at + 1 :]
    starts = [i for i, line in enumerate(body) if _JOB_KEY_RE.match(line)] + [len(body)]
    for a, b in pairwise(starts):
        found = _step_in_job(body[a:b], step_name, file_wd)
        if found:
            return found
    return None


def _step_in_job(job: list[str], step_name: str, file_wd: str) -> _Step | None:
    steps_at = next((i for i, line in enumerate(job) if line.strip() == "steps:"), None)
    if steps_at is None:
        return None
    job_wd = _first_wd(job[:steps_at]) or file_wd
    for lines_of_step, key_indent in _split_steps(job[steps_at + 1 :]):
        name = _step_field(lines_of_step, "name", key_indent)
        command = _step_field(lines_of_step, "run", key_indent)
        if name != step_name or not command or "${{" in command:
            continue
        step_wd = _step_field(lines_of_step, "working-directory", key_indent) or job_wd
        return _Step(step_name, command, step_wd)
    return None
