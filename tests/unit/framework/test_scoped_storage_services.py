from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from framework.plugins.contracts import ScopeRef
from framework.services.scoped_config_override_service import ScopedConfigOverrideService
from framework.services.scoped_resource_binding_service import ScopedResourceBindingService
from framework.services.tenant_mapping_service import TenantMappingService

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _ScalarRows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _Result:
    def __init__(self, *, scalar: Any = None, rows: list[Any] | None = None) -> None:
        self._scalar = scalar
        self._rows = rows or []

    def scalar_one(self) -> Any:
        if self._scalar is None:
            raise AssertionError("Expected scalar row")
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def scalars(self) -> _ScalarRows:
        return _ScalarRows(self._rows)

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class _RecordingSession:
    def __init__(self, *results: _Result) -> None:
        self._results = list(results)
        self.statements: list[Any] = []
        self.commits = 0

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, _exc_type: object, _exc: object, _traceback: object) -> bool:
        return False

    async def execute(self, statement: Any, _parameters: Any = None) -> _Result:
        self.statements.append(statement)
        if not self._results:
            raise AssertionError("No queued result for statement")
        return self._results.pop(0)

    async def scalar(self, statement: Any) -> Any:
        return (await self.execute(statement)).scalar_one_or_none()

    async def commit(self) -> None:
        self.commits += 1


class _RecordingDatabase:
    def __init__(self, session: _RecordingSession) -> None:
        self._session = session

    def async_session_factory(self) -> _RecordingSession:
        return self._session


def _database_provider(session: _RecordingSession):
    async def provider() -> _RecordingDatabase:
        return _RecordingDatabase(session)

    return provider


def _postgres_sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def _postgres_params(statement: Any) -> dict[str, Any]:
    return statement.compile(dialect=postgresql.dialect()).params


@pytest.mark.asyncio
async def test_tenant_mapping_upsert_uses_provider_external_scope_conflict_key() -> None:
    row = SimpleNamespace(
        id="mapping-id",
        provider="external",
        external_scope_type="account",
        external_scope_id="acct-1",
        display_name="Account One",
        agentflow_tenant="tenant_a",
        created_at=None,
        updated_at=None,
    )
    session = _RecordingSession(_Result(scalar=row))
    service = TenantMappingService(database_provider=_database_provider(session))

    saved = await service.upsert_mapping(
        provider=" External ",
        external_scope_type=" Account ",
        external_scope_id=" acct-1 ",
        display_name=" Account One ",
        agentflow_tenant=" Tenant_A ",
    )

    sql = _postgres_sql(session.statements[0])
    params = _postgres_params(session.statements[0])
    assert "ON CONFLICT (provider, external_scope_type, external_scope_id) DO UPDATE" in sql
    assert "external" in params.values()
    assert "account" in params.values()
    assert "acct-1" in params.values()
    assert "tenant_a" in params.values()
    assert saved.provider == "external"
    assert saved.agentflow_tenant == "tenant_a"
    assert session.commits == 1


@pytest.mark.asyncio
async def test_tenant_mapping_list_empty_supports_tenant_only_mode() -> None:
    session = _RecordingSession(_Result(rows=[]))
    service = TenantMappingService(database_provider=_database_provider(session))

    assert await service.list_mappings(provider="external") == []


@pytest.mark.asyncio
async def test_tenant_mapping_delete_returns_false_when_absent() -> None:
    session = _RecordingSession(_Result(scalar=None))
    service = TenantMappingService(database_provider=_database_provider(session))

    deleted = await service.delete_mapping(
        provider="external",
        external_scope_type="account",
        external_scope_id="missing",
    )

    assert deleted is False
    assert "DELETE FROM tenant_mappings" in _postgres_sql(session.statements[0])
    assert session.commits == 1


@pytest.mark.asyncio
async def test_scoped_config_override_upsert_uses_provider_scope_conflict_key() -> None:
    row = SimpleNamespace(
        id="override-id",
        provider="external",
        scope_type="account",
        scope_id="acct-1",
        display_name="Account One",
        override_document={"theme": {"mode": "compact"}},
        created_by_user_id="user-1",
        updated_by_user_id="user-1",
        created_at=None,
        updated_at=None,
        lock_version=1,
    )
    session = _RecordingSession(_Result(), _Result(), _Result(scalar=row), _Result())
    service = ScopedConfigOverrideService(database_provider=_database_provider(session))

    saved = await service.upsert_override(
        provider="external",
        scope_type="account",
        scope_id="acct-1",
        display_name="Account One",
        override_document={"theme": {"mode": "compact"}},
        user_id="user-1",
    )

    sql = _postgres_sql(session.statements[2])
    params = _postgres_params(session.statements[2])
    assert "ON CONFLICT (provider, scope_type, scope_id) DO UPDATE" in sql
    assert {"theme": {"mode": "compact"}} in params.values()
    assert saved.override_document == {"theme": {"mode": "compact"}}
    assert saved.updated_by_user_id == "user-1"
    assert "UPDATE runtime_session_snapshots" in _postgres_sql(session.statements[3])
    assert set(_postgres_params(session.statements[3]).values()) == {"external", "account", "acct-1"}
    assert session.commits == 1


@pytest.mark.asyncio
async def test_scoped_config_override_rejects_non_object_document() -> None:
    session = _RecordingSession()
    service = ScopedConfigOverrideService(database_provider=_database_provider(session))

    with pytest.raises(ValueError, match="override_document must be a JSON object"):
        await service.upsert_override(
            provider="external",
            scope_type="account",
            scope_id="acct-1",
            override_document=["not", "object"],  # type: ignore[arg-type]
        )

    assert session.statements == []


@pytest.mark.asyncio
async def test_scoped_config_override_clear_returns_true_when_row_deleted() -> None:
    session = _RecordingSession(_Result(), _Result(scalar={"theme": {"mode": "compact"}}), _Result())
    service = ScopedConfigOverrideService(database_provider=_database_provider(session))

    cleared = await service.clear_override(provider="external", scope_type="account", scope_id="acct-1")

    assert cleared is True
    assert "DELETE FROM scoped_config_overrides" in _postgres_sql(session.statements[1])
    assert "UPDATE runtime_session_snapshots" in _postgres_sql(session.statements[2])
    assert session.commits == 1


@pytest.mark.asyncio
async def test_scoped_resource_binding_upsert_uses_provider_scope_resource_conflict_key() -> None:
    row = SimpleNamespace(
        id="binding-id",
        provider="external",
        scope_type="account",
        scope_id="acct-1",
        resource_type="knowledge_base",
        resource_id="kb-1",
        binding_action="override",
        binding_document={"retrieval": {"top_k": 4}},
        inheritance_policy="inherit",
        included_external_scope_ids=["child-1"],
        excluded_external_scope_ids=["child-2"],
        created_at=None,
        updated_at=None,
    )
    session = _RecordingSession(_Result(scalar=row), _Result())
    service = ScopedResourceBindingService(database_provider=_database_provider(session))

    saved = await service.upsert_binding(
        provider="external",
        scope_type="account",
        scope_id="acct-1",
        resource_type="Knowledge_Base",
        resource_id="kb-1",
        binding_action="OVERRIDE",
        binding_document={"retrieval": {"top_k": 4}},
        inheritance_policy="INHERIT",
        included_external_scope_ids=["child-1", "child-1"],
        excluded_external_scope_ids=["child-2"],
    )

    sql = _postgres_sql(session.statements[0])
    params = _postgres_params(session.statements[0])
    assert "ON CONFLICT (provider, scope_type, scope_id, resource_type, resource_id) DO UPDATE" in sql
    assert "knowledge_base" in params.values()
    assert "override" in params.values()
    assert {"retrieval": {"top_k": 4}} in params.values()
    assert "inherit" in params.values()
    assert ["child-1"] in params.values()
    assert ["child-1", "child-1"] not in params.values()
    assert saved.resource_type == "knowledge_base"
    assert saved.binding_action == "override"
    assert saved.binding_document == {"retrieval": {"top_k": 4}}
    assert saved.included_external_scope_ids == ["child-1"]
    assert saved.excluded_external_scope_ids == ["child-2"]
    assert "UPDATE runtime_session_snapshots" in _postgres_sql(session.statements[1])
    assert session.commits == 1


@pytest.mark.asyncio
async def test_scoped_resource_binding_rejects_include_exclude_overlap() -> None:
    session = _RecordingSession()
    service = ScopedResourceBindingService(database_provider=_database_provider(session))

    with pytest.raises(ValueError, match="cannot be both included and excluded"):
        await service.upsert_binding(
            provider="external",
            scope_type="account",
            scope_id="acct-1",
            resource_type="knowledge_base",
            resource_id="kb-1",
            included_external_scope_ids=["child-1"],
            excluded_external_scope_ids=["child-1"],
        )

    assert session.statements == []


@pytest.mark.asyncio
async def test_scoped_resource_binding_rejects_nested_secret_fields() -> None:
    session = _RecordingSession()
    service = ScopedResourceBindingService(database_provider=_database_provider(session))

    with pytest.raises(
        ValueError,
        match=r"binding_document\.oauth\.client_secret is secret-bearing",
    ):
        await service.upsert_binding(
            provider="external",
            scope_type="account",
            scope_id="acct-1",
            resource_type="mcp_server",
            resource_id="mcp-1",
            binding_document={
                "credential_id": "credential-reference",
                "oauth": {"client_secret": "plaintext-secret"},
            },
        )

    assert session.statements == []


@pytest.mark.asyncio
async def test_scoped_resource_binding_rejects_unknown_action() -> None:
    session = _RecordingSession()
    service = ScopedResourceBindingService(database_provider=_database_provider(session))

    with pytest.raises(ValueError, match="binding_action must be one of"):
        await service.upsert_binding(
            provider="external",
            scope_type="account",
            scope_id="acct-1",
            resource_type="knowledge_base",
            resource_id="kb-1",
            binding_action="archive",
        )

    assert session.statements == []


@pytest.mark.asyncio
async def test_scoped_config_override_list_for_path_preserves_path_order_and_skips_missing_scopes() -> None:
    product_row = SimpleNamespace(
        id="override-product",
        provider="external",
        scope_type="product",
        scope_id="product-a",
        display_name="Fabrikam Fitness",
        override_document={"theme": {"density": "comfortable"}},
        created_by_user_id=None,
        updated_by_user_id=None,
        created_at=None,
        updated_at=None,
        lock_version=1,
    )
    user_row = SimpleNamespace(
        id="override-user",
        provider="external",
        scope_type="user",
        scope_id="avery",
        display_name="Avery",
        override_document={"theme": {"accent": "green"}},
        created_by_user_id=None,
        updated_by_user_id=None,
        created_at=None,
        updated_at=None,
        lock_version=1,
    )
    session = _RecordingSession(_Result(rows=[user_row, product_row]))
    service = ScopedConfigOverrideService(database_provider=_database_provider(session))

    overrides = await service.list_overrides_for_path(
        provider="external",
        path=[
            ScopeRef(provider="external", scope_type="product", scope_id="product-a"),
            ScopeRef(provider="external", scope_type="account", scope_id="missing"),
            ScopeRef(provider="external", scope_type="user", scope_id="avery"),
        ],
    )

    assert [override.scope_id for override in overrides] == ["product-a", "avery"]
    assert "scoped_config_overrides" in _postgres_sql(session.statements[0])


@pytest.mark.asyncio
async def test_scoped_resource_binding_list_for_path_preserves_path_order() -> None:
    user_row = SimpleNamespace(
        id="binding-user",
        provider="external",
        scope_type="user",
        scope_id="avery",
        resource_type="knowledge_base",
        resource_id="kb-user",
        binding_action="add",
        binding_document={},
        inheritance_policy="inherit",
        included_external_scope_ids=[],
        excluded_external_scope_ids=[],
        created_at=None,
        updated_at=None,
    )
    team_row = SimpleNamespace(
        id="binding-team",
        provider="external",
        scope_type="team",
        scope_id="engineering",
        resource_type="knowledge_base",
        resource_id="kb-team",
        binding_action="add",
        binding_document={},
        inheritance_policy="inherit",
        included_external_scope_ids=[],
        excluded_external_scope_ids=[],
        created_at=None,
        updated_at=None,
    )
    session = _RecordingSession(_Result(rows=[user_row, team_row]))
    service = ScopedResourceBindingService(database_provider=_database_provider(session))

    bindings = await service.list_bindings_for_path(
        provider="external",
        path=[
            ScopeRef(provider="external", scope_type="team", scope_id="engineering"),
            ScopeRef(provider="external", scope_type="user", scope_id="avery"),
        ],
    )

    assert [binding.resource_id for binding in bindings] == ["kb-team", "kb-user"]
    assert "scoped_resource_bindings" in _postgres_sql(session.statements[0])


@pytest.mark.asyncio
async def test_scoped_resource_binding_clear_scope_returns_deleted_count() -> None:
    session = _RecordingSession(
        _Result(rows=[SimpleNamespace(state="inactive", revision=0)]),
        _Result(),
        _Result(rows=["binding-1", "binding-2"]),
        _Result(),
    )
    service = ScopedResourceBindingService(database_provider=_database_provider(session))

    deleted_count = await service.clear_scope_bindings(provider="external", scope_type="account", scope_id="acct-1")

    assert deleted_count == 2
    assert "SELECT scoped_resource_bindings.id" in _postgres_sql(session.statements[1])
    assert "DELETE FROM scoped_resource_bindings" in _postgres_sql(session.statements[2])
    assert "UPDATE runtime_session_snapshots" in _postgres_sql(session.statements[3])
    assert session.commits == 1
