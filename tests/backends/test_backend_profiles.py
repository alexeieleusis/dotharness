"""Every registered backend has an options profile in every consumer table."""

import pytest

from dotharness import backends
from dotharness.backends import BackendName
from dotharness.pr_review.backend import PR_REVIEW_PROFILES
from dotharness.sisyphus.agent import AGENT_PROFILES
from dotharness.sisyphus.present import PRESENT_PROFILES
from dotharness.spec_prism_flow.prose_review import NO_TOOLS_PROFILES, PROSE_REVIEW_PROFILES, READ_ONLY_PROFILES

_TABLES = {
    "pr_review": PR_REVIEW_PROFILES,
    "prose_review": PROSE_REVIEW_PROFILES,
    "prose_review read-only": READ_ONLY_PROFILES,
    "prose_review no-tools": NO_TOOLS_PROFILES,
    "sisyphus agent": AGENT_PROFILES,
    "sisyphus present": PRESENT_PROFILES,
}


@pytest.mark.parametrize("table", _TABLES.values(), ids=_TABLES.keys())
def test_table_covers_every_registered_backend(table: dict[BackendName, object]) -> None:
    assert set(table) == set(backends.names())
