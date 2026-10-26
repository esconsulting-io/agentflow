from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from botocore.exceptions import NoCredentialsError
import pytest

from framework.knowledge import kb_lifecycle
from framework.knowledge.kb_lifecycle import KBCleanupResult, ResourceCleanupOutcome

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _database_with_no_rows() -> SimpleNamespace:
    class _Result:
        @staticmethod
        def all() -> list[object]:
            return []

        @staticmethod
        def scalar_one() -> int:
            return 0

        @staticmethod
        def scalar_one_or_none() -> None:
            return None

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


async def test_cleanup_revokes_only_deleted_binding_scopes_before_commit(monkeypatch) -> None:
    events: list[str] = []
    statements: list[object] = []
    binding_scope = SimpleNamespace(provider="xplor", scope_type="account", scope_id="airport")

    class _Result:
        def all(self):
            return [binding_scope]

        def scalar_one(self):
            return 0

        def scalar_one_or_none(self):
            return None

    class _Session:
        async def execute(self, statement, _params=None):
            statements.append(statement)
            events.append(str(statement))
            return _Result()

        async def commit(self):
            events.append("commit")

    class _Context:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *_args):
            return False

    async def _revoke(*_args, **_kwargs) -> None:
        events.append("revoke")

    revoke = AsyncMock(side_effect=_revoke)
    monkeypatch.setattr(
        kb_lifecycle,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: _Context())),
    )
    monkeypatch.setattr(kb_lifecycle, "get_current_tenant", lambda: None)
    monkeypatch.setattr(kb_lifecycle.kb_registry, "unregister", lambda **_kwargs: None)
    monkeypatch.setattr(
        "framework.execution.runtime_sessions.revoke_runtime_snapshots_for_scope_in_session",
        revoke,
    )

    other_kb_id = "22222222-2222-2222-2222-222222222222"
    await kb_lifecycle.delete_kb_resources_by_identity(kb_id="kb-1", kb_name=other_kb_id)

    revoked = {(call.kwargs["scope_type"], call.kwargs["scope_id"]) for call in revoke.await_args_list}
    assert revoked == {("account", "airport")}
    assert any("DELETE FROM scoped_resource_bindings" in event for event in events)
    binding_delete = next(
        statement for statement in statements if "DELETE FROM scoped_resource_bindings" in str(statement)
    )
    assert "replace(lower(scoped_resource_bindings.resource_type)" in str(binding_delete)
    binding_params = repr(binding_delete.compile().params)
    assert "knowledge-base" not in binding_params
    assert "kb-1" in binding_params
    assert other_kb_id not in binding_params
    assert events.index("revoke") < events.index("commit")
    assert events.index("commit") > max(i for i, event in enumerate(events) if "DELETE FROM" in event)


@pytest.mark.parametrize(
    ("legacy_verified", "include_legacy_uploads", "expected_verified"),
    [(True, True, True), (False, True, False), (False, False, True)],
)
async def test_delete_lifecycle_reports_legacy_residuals(
    monkeypatch,
    legacy_verified: bool,
    include_legacy_uploads: bool,
    expected_verified: bool,
) -> None:
    source_paths = ["uploads/knowledge_bases/Contracts/owned.pdf"]

    class _Result:
        def __init__(self, value=None) -> None:
            self.value = value

        def scalar_one_or_none(self):
            return self.value

        def scalar_one(self):
            return 0

        def all(self):
            return []

    class _Session:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, _statement, _params=None):
            self.calls += 1
            return _Result({"source_paths": source_paths}) if self.calls == 1 else _Result()

        async def commit(self):
            return None

    session = _Session()

    class _Context:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_args):
            return False

    legacy_cleanup = Mock(return_value=legacy_verified)
    monkeypatch.setattr(
        kb_lifecycle,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: _Context())),
    )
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
    expect_residual = include_legacy_uploads and not legacy_verified
    assert filesystem.detail == ("legacy_residuals_require_operator_cleanup" if expect_residual else None)


async def test_delete_lifecycle_does_not_unlink_legacy_sources_when_database_delete_fails(monkeypatch) -> None:
    statements: list[str] = []

    class _Result:
        def scalar_one_or_none(self):
            return {"source_paths": ["uploads/knowledge_bases/Contracts/owned.pdf"]}

        def all(self):
            return []

    class _Session:
        async def execute(self, statement, _params=None):
            statements.append(str(statement))
            if str(statement).startswith("DELETE FROM kb_documents"):
                raise RuntimeError("database unavailable")
            return _Result()

        async def commit(self):
            statements.append("commit")

    class _Context:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(
        kb_lifecycle,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: _Context())),
    )
    monkeypatch.setattr(kb_lifecycle.kb_registry, "unregister", lambda **_kwargs: None)
    legacy_cleanup = Mock(return_value=True)
    monkeypatch.setattr(kb_lifecycle, "cleanup_legacy_kb_source_paths", legacy_cleanup)

    with pytest.raises(RuntimeError, match="database unavailable"):
        await kb_lifecycle.delete_kb_resources_by_identity(
            kb_id="11111111-1111-1111-1111-111111111111",
            kb_name="Contracts",
        )

    legacy_cleanup.assert_not_called()
    assert "commit" not in statements
