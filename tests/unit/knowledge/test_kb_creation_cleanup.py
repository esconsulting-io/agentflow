from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.knowledge import kb_lifecycle
from framework.knowledge.kb_lifecycle import KBCleanupResult, ResourceCleanupOutcome

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_cleanup_is_verified_only_when_every_owned_resource_is_absent() -> None:
    assert KBCleanupResult(
        (
            ResourceCleanupOutcome("database", "absent"),
            ResourceCleanupOutcome("s3", "deleted"),
            ResourceCleanupOutcome("filesystem", "absent"),
        )
    ).verified


async def test_cleanup_without_tenant_does_not_verify_s3_absence(monkeypatch) -> None:
    class _Result:
        @staticmethod
        def scalar_one() -> int:
            return 0

    class _Session:
        async def execute(self, _statement, _params=None):
            return _Result()

        async def commit(self) -> None:
            return None

    class _SessionContext:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, _exc_type, _exc, _tb) -> bool:
            return False

    database = SimpleNamespace(async_session_factory=lambda: _SessionContext())
    monkeypatch.setattr(kb_lifecycle, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(kb_lifecycle, "get_current_tenant", lambda: None)
    monkeypatch.setattr(kb_lifecycle.kb_registry, "unregister", lambda **_kwargs: None)
    monkeypatch.setattr(kb_lifecycle, "cleanup_kb_data", AsyncMock())

    result = await kb_lifecycle.delete_kb_resources(SimpleNamespace(id="kb-1", name="KB"))

    s3_outcome = next(outcome for outcome in result.outcomes if outcome.resource == "s3")
    assert s3_outcome == ResourceCleanupOutcome("s3", "failed", "tenant_unavailable")
    assert not result.verified
    assert not KBCleanupResult(
        (
            ResourceCleanupOutcome("database", "absent"),
            ResourceCleanupOutcome("s3", "failed", "TimeoutError"),
        )
    ).verified
