from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from botocore.exceptions import NoCredentialsError
import pytest

from framework.knowledge import kb_lifecycle
from framework.knowledge.kb_lifecycle import ResourceCleanupOutcome

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def database_stage(monkeypatch):
    stage = AsyncMock(return_value=(None, ResourceCleanupOutcome("database", "absent")))
    monkeypatch.setattr(kb_lifecycle, "_delete_kb_database_state", stage)
    return stage


async def test_cleanup_without_tenant_does_not_verify_s3_absence(monkeypatch) -> None:
    monkeypatch.setattr(kb_lifecycle, "get_current_tenant", lambda: None)
    monkeypatch.setattr(kb_lifecycle.kb_registry, "unregister", lambda **_kwargs: None)
    monkeypatch.setattr(kb_lifecycle, "cleanup_kb_data", AsyncMock())

    result = await kb_lifecycle.delete_kb_resources(SimpleNamespace(id="kb-1", name="KB"))

    s3_outcome = next(outcome for outcome in result.outcomes if outcome.resource == "s3")
    assert s3_outcome == ResourceCleanupOutcome("s3", "failed", "tenant_unavailable")
    assert not result.verified


async def test_cleanup_keeps_database_delete_successful_when_s3_credentials_are_unavailable(monkeypatch) -> None:
    s3 = SimpleNamespace(delete_kb_files=AsyncMock(side_effect=NoCredentialsError()))
    monkeypatch.setattr(kb_lifecycle, "get_current_tenant", lambda: "agentflow")
    monkeypatch.setattr(kb_lifecycle, "cleanup_kb_data", AsyncMock())
    monkeypatch.setattr(kb_lifecycle.kb_registry, "unregister", lambda **_kwargs: None)
    monkeypatch.setattr("framework.services.s3_service.get_s3_service", lambda _tenant: s3)
    monkeypatch.setattr(kb_lifecycle, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    result = await kb_lifecycle.delete_kb_resources(SimpleNamespace(id="kb-1", name="KB"))

    assert next(outcome for outcome in result.outcomes if outcome.resource == "database") == ResourceCleanupOutcome(
        "database", "absent"
    )
    assert next(outcome for outcome in result.outcomes if outcome.resource == "s3") == ResourceCleanupOutcome(
        "s3", "failed", "NoCredentialsError"
    )
    assert not result.verified


@pytest.mark.parametrize(
    ("legacy_verified", "include_legacy_uploads", "expected_verified"),
    [(True, True, True), (False, True, False), (False, False, True)],
)
async def test_delete_lifecycle_reports_legacy_residuals(
    monkeypatch, database_stage, legacy_verified, include_legacy_uploads, expected_verified
) -> None:
    source_paths = ["uploads/knowledge_bases/Contracts/owned.pdf"]
    database_stage.return_value = ({"source_paths": source_paths}, ResourceCleanupOutcome("database", "absent"))
    legacy_cleanup = Mock(return_value=legacy_verified)
    monkeypatch.setattr(kb_lifecycle, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(kb_lifecycle.kb_registry, "unregister", lambda **_kwargs: None)
    monkeypatch.setattr(kb_lifecycle, "cleanup_kb_data", AsyncMock())
    monkeypatch.setattr(kb_lifecycle, "cleanup_legacy_kb_source_paths", legacy_cleanup)
    monkeypatch.setattr(
        "framework.services.s3_service.get_s3_service",
        lambda _tenant: SimpleNamespace(delete_kb_files=AsyncMock(return_value=0)),
    )
    monkeypatch.setattr(kb_lifecycle, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    result = await kb_lifecycle.delete_kb_resources_by_identity(
        kb_id="11111111-1111-1111-1111-111111111111",
        kb_name="Contracts",
        include_legacy_uploads=include_legacy_uploads,
    )

    if include_legacy_uploads:
        legacy_cleanup.assert_called_once_with(kb_name="Contracts", source_paths=source_paths)
    else:
        legacy_cleanup.assert_not_called()
    assert result.verified is expected_verified
    filesystem = next(outcome for outcome in result.outcomes if outcome.resource == "filesystem")
    assert filesystem.detail == (
        "legacy_residuals_require_operator_cleanup" if include_legacy_uploads and not legacy_verified else None
    )


async def test_delete_lifecycle_does_not_unlink_legacy_sources_when_database_delete_fails(
    monkeypatch, database_stage
) -> None:
    database_stage.side_effect = RuntimeError("database unavailable")
    monkeypatch.setattr(kb_lifecycle.kb_registry, "unregister", lambda **_kwargs: None)
    legacy_cleanup = Mock(return_value=True)
    monkeypatch.setattr(kb_lifecycle, "cleanup_legacy_kb_source_paths", legacy_cleanup)

    with pytest.raises(RuntimeError, match="database unavailable"):
        await kb_lifecycle.delete_kb_resources_by_identity(
            kb_id="11111111-1111-1111-1111-111111111111", kb_name="Contracts"
        )
    legacy_cleanup.assert_not_called()
