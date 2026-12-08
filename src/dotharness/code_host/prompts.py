"""Prompt template rendering. The host supplies the variable values (``Discussion.prompt_variables``)."""

import re
from collections.abc import Mapping

# The valid prompt variable names. Every host supplies a value for each, templates may declare only these, and
# code that iterates or validates variable keys uses ``HOST_VARIABLES`` rather than its own list.
HOST_CLI = "host-cli"
HOST_DIRECT_REPLY_CMDS = "host-direct-reply-cmds"
HOST_DISCLAIMER = "host-disclaimer"
HOST_ISSUE_COMMENT_CMD = "host-issue-comment-cmd"
HOST_MINIMIZE_COMMENT_CMD = "host-minimize-comment-cmd"
HOST_POST_COMMENT_CMD = "host-post-comment-cmd"
HOST_PR_COMMENT_CMD = "host-pr-comment-cmd"
HOST_POST_INLINE_COMMENT_CMD = "host-post-inline-comment-cmd"
HOST_REPLY_INLINE_CMD = "host-reply-inline-cmd"
HOST_RESOLVE_THREAD_CMD = "host-resolve-thread-cmd"
HOST_VARIABLES: frozenset[str] = frozenset({
    HOST_CLI,
    HOST_DIRECT_REPLY_CMDS,
    HOST_DISCLAIMER,
    HOST_ISSUE_COMMENT_CMD,
    HOST_MINIMIZE_COMMENT_CMD,
    HOST_POST_COMMENT_CMD,
    HOST_PR_COMMENT_CMD,
    HOST_POST_INLINE_COMMENT_CMD,
    HOST_REPLY_INLINE_CMD,
    HOST_RESOLVE_THREAD_CMD,
})
# Names a host may leave unsupplied. A template guards the text that uses one in an ``if``/``endif`` block (see
# ``render_prompt``), and the block is dropped when the host supplies no value.
OPTIONAL_HOST_VARIABLES: frozenset[str] = frozenset({HOST_DISCLAIMER})


class PromptVariableError(ValueError):
    """A prompt template and the host disagree about the variables the template uses."""

    def __init__(self, declared: set[str], used: set[str], missing: set[str]) -> None:
        super().__init__(f"declared {sorted(declared)}, used {sorted(used)}, without a host value {sorted(missing)}")


_PREAMBLE_RE = re.compile(r"\A<!-- host-variables: ([^>]*?) -->\n\n")
_VARIABLE_RE = re.compile(r"<(host-[a-z-]+)>")
_BLOCK_MARKER_RE = re.compile(r"<!-- (if|else|endif) (host-[a-z-]+) -->\n?")


def _next_open_block(kind: str, name: str, open_name: str | None, declared: set[str], used: set[str]) -> str | None:
    """Return the block open after the ``kind`` marker for ``name``, raising when the marker is misplaced."""
    if kind == "if":
        if open_name is not None or name not in OPTIONAL_HOST_VARIABLES:
            raise PromptVariableError(declared, used, {name})
        return name
    if open_name != name:
        raise PromptVariableError(declared, used, {name})
    return None if kind == "endif" else name


def _resolve_blocks(body: str, variables: Mapping[str, str], declared: set[str], used: set[str]) -> str:
    """Drop the marker lines of each ``if`` block, and the whole block when its variable is not supplied."""
    kept: list[str] = []
    open_name: str | None = None
    in_else = False
    for line in body.splitlines(keepends=True):
        marker = _BLOCK_MARKER_RE.fullmatch(line)
        if marker is None:
            if open_name is None or (open_name in variables) != in_else:
                kept.append(line)
            continue
        kind, name = marker.groups()
        if kind == "else" and in_else:
            raise PromptVariableError(declared, used, {name})
        open_name = _next_open_block(kind, name, open_name, declared, used)
        in_else = kind == "else"
    if open_name is not None:
        raise PromptVariableError(declared, used, {open_name})
    return "".join(kept)


def render_prompt(template: str, variables: Mapping[str, str]) -> str:
    """Return ``template`` with its preamble removed and each declared ``<variable>`` replaced by the host's value.

    A template without a preamble is returned unchanged, so rendering is idempotent. It raises ``PromptVariableError`` when
    the body uses a variable the preamble does not declare, the preamble declares one the body does not use, the
    host supplies no value for a declared one (except a name in ``OPTIONAL_HOST_VARIABLES``), or a declared name is not in
    ``HOST_VARIABLES``: an agent is never given a command the host does not provide.

    Text that uses an optional variable sits between the lines ``<!-- if NAME -->`` and ``<!-- endif NAME -->``. The
    host supplying ``NAME`` keeps the text and drops the two marker lines; otherwise the whole block is dropped. An
    optional ``<!-- else NAME -->`` line splits the block: the text after it is kept only when ``NAME`` is not supplied. A block
    headed by a non-optional name, a nested or unclosed block, or a stray ``endif`` raises ``PromptVariableError``.
    """
    match = _PREAMBLE_RE.match(template)
    if match is None:
        return template
    declared = {name.strip() for name in match.group(1).split(",")}
    body = template[match.end() :]
    used = set(_VARIABLE_RE.findall(body))
    missing = declared - variables.keys() - OPTIONAL_HOST_VARIABLES
    if used != declared or missing or not declared <= HOST_VARIABLES:
        raise PromptVariableError(declared, used, missing)
    body = _resolve_blocks(body, variables, declared, used)
    unsupplied = set(_VARIABLE_RE.findall(body)) - variables.keys()
    if unsupplied:
        raise PromptVariableError(declared, used, unsupplied)
    return _VARIABLE_RE.sub(lambda m: variables[m.group(1)], body)
