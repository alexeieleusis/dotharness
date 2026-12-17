"""Private to the reference code host: the mapper from a ``gh pr checks --json`` row to a ``Check``.

No I/O. Nothing but ``reference`` imports this module.
"""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from dotharness.code_host.errors import CodeHostError
from dotharness.code_host.models import Check, CheckStatus
from dotharness.code_host.reference_parse import _enum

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
