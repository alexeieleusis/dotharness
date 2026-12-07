"""Private to the reference code host: pure mappers from host JSON rows to ``code_host.models`` values.

No I/O and no command lines live here. Each function turns one decoded row into a model, taking the empty default for
an absent field. Nothing but ``reference`` imports this module.
"""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import Enum
from typing import Any, TypeVar

from dotharness.code_host.declarations import Anchor
from dotharness.code_host.errors import CodeHostError
from dotharness.code_host.models import (
    ChangeRequest,
    ChangeRequestState,
    Check,
    CheckStatus,
    Comment,
    CommitInfo,
    MergeableState,
    Reaction,
    RepositoryRef,
    Review,
    ReviewDecision,
    ReviewState,
    ReviewThread,
    User,
    WorkItem,
    WorkItemState,
)

_E = TypeVar("_E", bound=Enum)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _try_parse_time(value: object) -> datetime | None:
    """The timezone-aware ISO timestamp in ``value``, or None when it is not a parseable string."""
    if isinstance(value, str):
        try:
            return _aware(datetime.fromisoformat(value))
        except ValueError:
            pass
    return None


def _parse_time(value: object) -> datetime:
    parsed = _try_parse_time(value)
    return parsed if parsed is not None else datetime.fromtimestamp(0, tz=UTC)


def _parse_time_strict(value: object, what: str) -> datetime:
    """Like ``_parse_time`` but raises ``CodeHostError`` instead of substituting the epoch sentinel.

    Used where a wrong timestamp would silently mislead a time-ordered decision (comments, commits).
    """
    parsed = _try_parse_time(value)
    if parsed is not None:
        return parsed
    msg = f"{what} has a missing or unparseable timestamp"
    raise CodeHostError(msg)


def _str(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _int(data: Mapping[str, Any], key: str) -> int:
    value = data.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _summary(
    repo: RepositoryRef, data: Mapping[str, Any], *, state: ChangeRequestState | None = None, head: str = ""
) -> ChangeRequest:
    """A ``ChangeRequest`` from the few fields sisyphus reads. Unread fields take the empty defaults (decision 4)."""
    return ChangeRequest(
        repository=repo,
        number=_int(data, "number"),
        title=_str(data, "title"),
        body=_str(data, "body"),
        url=_str(data, "url"),
        state=_state(_str(data, "state")) if state is None else state,
        is_draft=False,
        author=None,
        head_reference=head,
        head_revision=_str(data, "headRefOid"),
        base_reference="",
        is_cross_repository=False,
        created_at=_parse_time(None),
    )


def _enum(kind: type[_E], value: object, default: _E | None) -> _E | None:
    if isinstance(value, str):
        try:
            return kind(value.lower())
        except ValueError:
            return default
    return default


def _opt_int(data: Mapping[str, Any], key: str) -> int | None:
    value = data.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _change_request(repo: RepositoryRef, data: Mapping[str, Any], number: int = 0) -> ChangeRequest:
    """A ``ChangeRequest`` from the host's JSON output of a change request. Absent fields take the empty defaults."""
    reviewers = data.get("reviewRequests")
    return ChangeRequest(
        repository=repo,
        number=_int(data, "number") or number,
        title=_str(data, "title"),
        body=_str(data, "body"),
        url=_str(data, "url"),
        state=_state(_str(data, "state")),
        is_draft=bool(data.get("isDraft", False)),
        author=_user(data.get("author")),
        head_reference=_str(data, "headRefName"),
        head_revision=_str(data, "headRefOid"),
        base_reference=_str(data, "baseRefName"),
        is_cross_repository=bool(data.get("isCrossRepository", False)),
        created_at=_parse_time(data.get("createdAt")),
        mergeable=_enum(MergeableState, data.get("mergeable"), MergeableState.UNKNOWN) if "mergeable" in data else None,
        auto_merge_enabled=data.get("autoMergeRequest") is not None,
        review_decision=_enum(ReviewDecision, data.get("reviewDecision"), None),
        requested_reviewers=tuple(u for u in (_user(r) for r in reviewers) if u is not None)
        if isinstance(reviewers, list)
        else (),
        additions=_opt_int(data, "additions"),
        deletions=_opt_int(data, "deletions"),
    )


def _obj(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _rest_user(value: object) -> User | None:
    if isinstance(value, dict) and isinstance(value.get("login"), str):
        login = value["login"]
        return User(login=login, is_bot=value.get("type") == "Bot" or login.endswith("[bot]"))
    return None


def _rest_change_request(repo: RepositoryRef, data: Mapping[str, Any]) -> ChangeRequest:
    """A ``ChangeRequest`` from a REST pull request object."""
    head = _obj(data, "head")
    base = _obj(data, "base")
    head_repo = _obj(head, "repo")
    base_repo = _obj(base, "repo")
    state = ChangeRequestState.MERGED if data.get("merged_at") else _state(_str(data, "state"))
    return ChangeRequest(
        repository=repo,
        number=_int(data, "number"),
        title=_str(data, "title"),
        body=_str(data, "body"),
        url=_str(data, "html_url"),
        state=state,
        is_draft=bool(data.get("draft", False)),
        author=_rest_user(data.get("user")),
        head_reference=_str(head, "ref"),
        head_revision=_str(head, "sha"),
        base_reference=_str(base, "ref"),
        is_cross_repository=_str(head_repo, "full_name") != _str(base_repo, "full_name"),
        created_at=_parse_time(data.get("created_at")),
    )


def _commit_info(row: Mapping[str, Any]) -> CommitInfo:
    commit = _obj(row, "commit")
    committer = _obj(commit, "committer")
    message = commit.get("message")
    authors = tuple(u for u in (_rest_user(row.get("author")),) if u is not None)
    stamp = committer.get("date")
    return CommitInfo(
        revision=_str(row, "sha"),
        message=message if isinstance(message, str) else None,
        authors=authors,
        committed_at=_parse_time_strict(stamp, "commit") if stamp is not None else None,
    )


def _review(row: Mapping[str, Any]) -> Review:
    stamp = row.get("submitted_at")
    commit = row.get("commit_id")
    return Review(
        id=str(row.get("id", "")),
        author=_rest_user(row.get("user")),
        state=_enum(ReviewState, row.get("state"), ReviewState.COMMENTED) or ReviewState.COMMENTED,
        body=_str(row, "body"),
        submitted_at=_parse_time(stamp) if isinstance(stamp, str) else None,
        revision=commit if isinstance(commit, str) and commit else None,
        comments=(),
    )


def _state(value: str) -> ChangeRequestState:
    try:
        return ChangeRequestState(value.lower())
    except ValueError:
        return ChangeRequestState.OPEN


def _user(value: object) -> User | None:
    if isinstance(value, dict) and isinstance(value.get("login"), str):
        return User(login=value["login"], is_bot=bool(value.get("is_bot", False)))
    return None


def _rest_comment(row: Mapping[str, Any]) -> Comment:
    url = row.get("html_url")
    return Comment(
        id=str(row.get("id", "")),
        author=_rest_user(row.get("user")),
        body=_str(row, "body"),
        created_at=_parse_time_strict(row.get("created_at"), "comment"),
        url=url if isinstance(url, str) else None,
        updated_at=_parse_time_optional(row.get("updated_at")),
    )


def _parse_time_optional(value: object) -> datetime | None:
    """A timestamp, or None when absent, null or unparseable (the host does not report it)."""
    return _try_parse_time(value)


def _rest_reaction(row: Mapping[str, Any]) -> Reaction:
    return Reaction(
        reactor=_rest_user(row.get("user")),
        content=_str(row, "content").strip().lower(),
        created_at=_parse_time_strict(row.get("created_at"), "reaction"),
    )


def _graphql_comment(node: Mapping[str, Any]) -> Comment:
    """A ``Comment`` from a GraphQL node. The id is the REST database id when present, else the node id."""
    author = node.get("author")
    login = author.get("login") if isinstance(author, dict) else None
    bot = isinstance(author, dict) and (author.get("__typename") == "Bot" or str(login).endswith("[bot]"))
    database_id = node.get("databaseId")
    hunk = node.get("diffHunk")
    url = node.get("url")
    return Comment(
        id=str(database_id) if database_id is not None else _str(node, "id"),
        author=User(login=login, is_bot=bot) if isinstance(login, str) else None,
        body=_str(node, "body"),
        created_at=_parse_time_strict(node.get("createdAt"), "comment"),
        url=url if isinstance(url, str) else None,
        is_hidden=bool(node.get("isMinimized", False)),
        diff_hunk=hunk if isinstance(hunk, str) and hunk else None,
    )


def _review_thread(node: Mapping[str, Any]) -> ReviewThread:
    comments = node.get("comments")
    items = comments.get("nodes") if isinstance(comments, dict) else None
    info = comments.get("pageInfo") if isinstance(comments, dict) else None
    if not isinstance(items, list) or (isinstance(info, dict) and info.get("hasNextPage")):
        msg = "a review thread has more comments than one page returns"
        raise CodeHostError(msg)
    path = node.get("path")
    line = _opt_int(node, "line") or _opt_int(node, "originalLine")
    side = node.get("diffSide")
    diff_side = side if isinstance(side, str) and side else "RIGHT"
    anchor = Anchor(path, line, diff_side) if isinstance(path, str) and path and line else None
    return ReviewThread(
        id=_str(node, "id"),
        is_resolved=bool(node.get("isResolved", False)),
        anchor=anchor,
        comments=tuple(_graphql_comment(item) for item in items if isinstance(item, dict)),
    )


def _reference_repository(repo: RepositoryRef, ref: Mapping[str, Any]) -> RepositoryRef:
    """The repository a closing reference names. A reference without repository data is local."""
    repository = ref.get("repository")
    if isinstance(repository, dict):
        full = repository.get("nameWithOwner")
        if isinstance(full, str) and full:
            return RepositoryRef(full)
        owner = repository.get("owner")
        login = owner.get("login") if isinstance(owner, dict) else None
        name = repository.get("name")
        if isinstance(login, str) and isinstance(name, str):
            return RepositoryRef(f"{login}/{name}")
    return repo


def _same_repository(repo: RepositoryRef, ref: Mapping[str, Any]) -> bool:
    """False only when ``ref`` names a different repository. A reference without repository data is taken as local."""
    repository = ref.get("repository")
    if not isinstance(repository, dict):
        return True
    full = repository.get("nameWithOwner")
    if not isinstance(full, str):
        owner = repository.get("owner")
        login = owner.get("login") if isinstance(owner, dict) else None
        name = repository.get("name")
        if not isinstance(login, str) or not isinstance(name, str):
            return True
        full = f"{login}/{name}"
    return full.lower() == repo.value.lower()


def _work_item(repo: RepositoryRef, row: Mapping[str, Any]) -> WorkItem:
    assignees = row.get("assignees")
    labels = row.get("labels")
    return WorkItem(
        repository=repo,
        number=_int(row, "number"),
        title=_str(row, "title"),
        body=_str(row, "body"),
        labels=tuple(_str(lbl, "name") for lbl in labels if isinstance(lbl, dict)) if isinstance(labels, list) else (),
        assignees=tuple(u for u in (_user(a) for a in assignees) if u is not None)
        if isinstance(assignees, list)
        else (),
        created_at=_parse_time(row.get("createdAt")),
        state=_enum(WorkItemState, row.get("state"), WorkItemState.OPEN) or WorkItemState.OPEN,
    )


_ZERO_YEAR = 1  # gh reports an unset completedAt as 0001-01-01T00:00:00Z
_JOB_ID_RE = re.compile(r"/job/(\d+)")
_UNNAMED_CHECK = "<unnamed>"


def _check_time(value: object) -> datetime | None:
    """A check timestamp, or ``None`` when it is unset (empty, unparseable or the zero value)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.year <= _ZERO_YEAR:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _check(row: Mapping[str, Any]) -> Check:
    """A ``Check`` from one ``gh pr checks --json`` entry. The ``/job/<id>`` of the link is the job id."""
    status = _enum(CheckStatus, row.get("bucket"), None)
    if status is None:
        msg = "gh pr checks returned a check with an unknown bucket"
        raise CodeHostError(msg)
    name = row.get("name")
    link = row.get("link")
    workflow = row.get("workflow")
    job = _JOB_ID_RE.search(link) if isinstance(link, str) else None
    return Check(
        name=name if isinstance(name, str) and name else _UNNAMED_CHECK,
        status=status,
        details_url=link if isinstance(link, str) and link else None,
        workflow_name=workflow if isinstance(workflow, str) and workflow else None,
        started_at=_check_time(row.get("startedAt")),
        completed_at=_check_time(row.get("completedAt")),
        job_id=job.group(1) if job else None,
    )


def _object(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        msg = f"gh {what} returned an unexpected response"
        raise CodeHostError(msg)
    return value


def _split(repo: RepositoryRef) -> tuple[str, str]:
    owner, _, name = repo.value.partition("/")
    if not owner or not name:
        msg = "repository identity must be written owner/repo"
        raise CodeHostError(msg)
    return owner, name


def _path(data: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    """Follow ``keys`` through nested objects. Raises CodeHostError when a step is not an object."""
    node: Any = data
    for key in keys:
        node = node.get(key) if isinstance(node, dict) else None
    if not isinstance(node, dict):
        msg = "gh api graphql returned an unexpected response"
        raise CodeHostError(msg)
    return node


def _collect_viewed(files: Mapping[str, Any], viewed: dict[str, bool]) -> Mapping[str, Any]:
    """Add the viewed flag of every file node of one page to ``viewed``. Returns the page info."""
    nodes = files.get("nodes")
    info = files.get("pageInfo")
    if not isinstance(nodes, list) or not isinstance(info, dict):
        msg = "gh api graphql returned an unexpected files response"
        raise CodeHostError(msg)
    for node in nodes:
        if isinstance(node, dict) and isinstance(node.get("path"), str):
            viewed[node["path"]] = node.get("viewerViewedState") == "VIEWED"
    return info
