"""Every registered backend passes the shipped conformance suite."""

import pytest

from dotharness import backends
from dotharness.backends import Backend
from dotharness.backends.testing import BackendConformance


def _make_suite(backend: Backend) -> type[BackendConformance]:
    class Suite(BackendConformance):
        async def make_backend(self) -> Backend:
            return backend

    Suite.__name__ = f"Test{backend.name.title()}Conformance"
    return Suite


for _name in backends.names():
    _suite = _make_suite(backends.get(_name))
    globals()[_suite.__name__] = _suite


async def test_base_class_requires_make_backend() -> None:
    with pytest.raises(NotImplementedError):
        await BackendConformance().make_backend()
