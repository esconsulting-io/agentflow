from types import SimpleNamespace
from unittest.mock import AsyncMock

from botocore.exceptions import NoCredentialsError
import pytest

from framework.knowledge import kb_lifecycle
from framework.knowledge.kb_lifecycle import KBCleanupResult, ResourceCleanupOutcome

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _database_with_no_rows() -> SimpleNamespace:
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

    return SimpleNamespace(async_session_factory=lambda: _SessionContext())


def test_cleanup_is_verified_only_when_every_owned_resource_is_absent() -> None:
    assert KBCleanupResult(
        (
            ResourceCleanupOutcome("database", "absent"),
            ResourceCleanupOutcome("s3", "deleted"),
            ResourceCleanupOutcome("filesystem", "absent"),
        )
    ).verified


async def test_cleanup_without_tenant_does_not_verify_s3_absence(monkeypatch) -> None:
    database = _database_with_no_rows()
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


async def test_cleanup_keeps_database_delete_successful_when_s3_credentials_are_unavailable(
    monkeypatch,
) -> None:
    database = _database_with_no_rows()
    s3 = SimpleNamespace(
        delete_kb_files=AsyncMock(side_effect=NoCredentialsError()),
    )
    monkeypatch.setattr(kb_lifecycle, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(kb_lifecycle, "get_current_tenant", lambda: "agentflow")
    monkeypatch.setattr(kb_lifecycle, "cleanup_kb_data", AsyncMock())
    monkeypatch.setattr(kb_lifecycle.kb_registry, "unregister", lambda **_kwargs: None)
    monkeypatch.setattr(
        "framework.services.s3_service.get_s3_service",
        lambda _tenant: s3,
    )
    monkeypatch.setattr(
        kb_lifecycle,
        "invalidate_tenant_prompt_block_cache",
        lambda _tenant: None,
    )

    result = await kb_lifecycle.delete_kb_resources(
        SimpleNamespace(id="kb-1", name="KB"),
    )

    s3_outcome = next(outcome for outcome in result.outcomes if outcome.resource == "s3")
    assert s3_outcome == ResourceCleanupOutcome("s3", "failed", "NoCredentialsError")
