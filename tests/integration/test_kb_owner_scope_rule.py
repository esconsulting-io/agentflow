"""PostgreSQL proof that KBs follow the catalog owner-scope rule and that its migration keeps every existing read.

Each caller kind (no selection, a tenant-level runtime token, the root, a descendant, a sibling) reads the KBs it read
before the migration, plus root-owned KBs, which become tenant-wide. Reads run through the real catalog listing, the
batched chat-turn/assignment projection and the execution authorizer against a migrated database.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request
from starlette.responses import Response

from agentflow_core.app.endpoints.knowledge_bases import authorization as kb_authorization, list_get as kb_catalog
from agentflow_core.context.tool_context import clear_context, set_auth_principal
from agentflow_core.database import connection as database_connection
from agentflow_core.execution.runtime_session_tokens import RUNTIME_SESSION_TOKEN_USE
from agentflow_core.knowledge import knowledge_base_scope_service
from agentflow_core.plugins.contracts import ScopeRef
from tests.fixtures.migration_operations import apply_revision_operation
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_scoped_kb_ownership_migration import _alembic, _disposable_migration_database

# The revision immediately before the root-owned KB migration.
_BEFORE_MIGRATION = "0362_root_owned_knowledge_bases_tenant_wide-1"

pytestmark = [pytest.mark.integration, pytest.mark.database]

PRODUCT = ScopeRef(provider="fabrikam", scope_type="product", scope_id="fabrikam-suite")
HQ = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="national-hq")
DOWNTOWN = ScopeRef(provider="fabrikam", scope_type="account", scope_id="downtown")
AIRPORT = ScopeRef(provider="fabrikam", scope_type="account", scope_id="airport")

TENANT_KB, ROOT_KB, HQ_KB, DOWNTOWN_KB, AIRPORT_KB, ROOT_DRAFT_KB = (str(uuid4()) for _ in range(6))
_OWNERS = {
    TENANT_KB: None,
    ROOT_KB: PRODUCT,
    HQ_KB: HQ,
    DOWNTOWN_KB: DOWNTOWN,
    AIRPORT_KB: AIRPORT,
    ROOT_DRAFT_KB: PRODUCT,
}
_ACTIVE = [TENANT_KB, ROOT_KB, HQ_KB, DOWNTOWN_KB, AIRPORT_KB]

# Caller -> selected path (None: no selection).
_CALLERS: dict[str, tuple[ScopeRef, ...] | None] = {
    "no selection": None,
    "tenant runtime token": (),
    "root": (PRODUCT,),
    "downtown account": (PRODUCT, HQ, DOWNTOWN),
    "airport sibling": (PRODUCT, HQ, AIRPORT),
}
# What each caller read under the previous rule: ownerless only with no selection, owned only along the path.
# The tenant-level runtime token read ownerless KBs through single-KB routes and through the execution authorizer.
_READ_BEFORE = {
    "no selection": {TENANT_KB},
    "tenant runtime token": {TENANT_KB},
    "root": {ROOT_KB},
    "downtown account": {ROOT_KB, HQ_KB, DOWNTOWN_KB},
    "airport sibling": {ROOT_KB, HQ_KB, AIRPORT_KB},
}
_READ_AFTER = {
    "no selection": {TENANT_KB, ROOT_KB},
    "tenant runtime token": {TENANT_KB, ROOT_KB},
    "root": {TENANT_KB, ROOT_KB},
    "downtown account": {TENANT_KB, ROOT_KB, HQ_KB, DOWNTOWN_KB},
    "airport sibling": {TENANT_KB, ROOT_KB, HQ_KB, AIRPORT_KB},
}


def _principal(path: tuple[ScopeRef, ...] | None):
    if path is None:
        return authenticated_principal_fixture(user_id="kb-owner-reader", tenant_name="kb-owner-rule")
    return authenticated_principal_fixture(
        user_id="kb-owner-reader",
        tenant_name="kb-owner-rule",
        token_use=RUNTIME_SESSION_TOKEN_USE,
        runtime_provider="fabrikam" if path else None,
        runtime_scope_path=tuple(
            {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id} for ref in path
        ),
    )


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "state": {}})


async def _seed(engine) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            sa.text("""
                INSERT INTO knowledge_bases (id, name, config, is_public, available, is_active, source_index_empty,
                    owner_provider, owner_scope_type, owner_scope_id)
                VALUES (CAST(:id AS uuid), :name, '{}'::jsonb, true, true, :active, false,
                    :provider, :scope_type, :scope_id)
            """),
            [
                {
                    "id": kb_id,
                    "name": f"kb-{kb_id[:8]}",
                    "active": kb_id != ROOT_DRAFT_KB,
                    "provider": owner.provider if owner else None,
                    "scope_type": owner.scope_type if owner else None,
                    "scope_id": owner.scope_id if owner else None,
                }
                for kb_id, owner in _OWNERS.items()
            ],
        )
        # Published scoped creations were bound to their owner when their creation job finished.
        await connection.execute(
            sa.text("""
                INSERT INTO scoped_resource_bindings (provider, scope_type, scope_id, resource_type, resource_id)
                VALUES (:provider, :scope_type, :scope_id, 'knowledge_base', :id)
            """),
            [
                {"provider": owner.provider, "scope_type": owner.scope_type, "scope_id": owner.scope_id, "id": kb_id}
                for kb_id, owner in _OWNERS.items()
                if owner is not None and kb_id != ROOT_DRAFT_KB
            ],
        )


async def test_root_owned_kbs_become_tenant_wide_and_every_caller_keeps_its_reads(monkeypatch) -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", _BEFORE_MIGRATION)
        engine = create_async_engine(database_url.replace("+psycopg", "+asyncpg"))
        try:
            await _seed(engine)
            await _alembic(database_url, "upgrade", "head")

            async with engine.connect() as connection:
                owners = {
                    str(row.id): row.owner_scope_id
                    for row in await connection.execute(sa.text("SELECT id, owner_scope_id FROM knowledge_bases"))
                }
                draft_bindings = (
                    await connection.execute(
                        sa.text(
                            "SELECT provider, scope_type, scope_id FROM scoped_resource_bindings "
                            "WHERE resource_type = 'knowledge_base' AND resource_id = :id"
                        ),
                        {"id": ROOT_DRAFT_KB},
                    )
                ).all()
            assert owners == {
                TENANT_KB: None,
                ROOT_KB: None,
                ROOT_DRAFT_KB: None,
                HQ_KB: HQ.scope_id,
                DOWNTOWN_KB: DOWNTOWN.scope_id,
                AIRPORT_KB: AIRPORT.scope_id,
            }
            assert [tuple(row) for row in draft_bindings] == [("fabrikam", "product", "fabrikam-suite")]

            async def agents_by_kb(ids):
                return {kb_id: [] for kb_id in ids}

            database = SimpleNamespace(
                async_session_factory=async_sessionmaker(engine), get_agent_refs_by_kb=agents_by_kb
            )
            monkeypatch.setattr(kb_catalog, "get_database", AsyncMock(return_value=database))
            monkeypatch.setattr(database_connection, "get_database", AsyncMock(return_value=database))
            monkeypatch.setattr(knowledge_base_scope_service, "get_database", AsyncMock(return_value=database))

            for caller, path in _CALLERS.items():
                principal = _principal(path)
                listed = await kb_catalog.list_knowledge_bases(
                    request=_request(),
                    response=Response(),
                    current_user=principal,
                    include_unavailable=False,
                    limit=100,
                    search=None,
                )
                batched = await kb_authorization.visible_knowledge_base_ids(_request(), principal, _ACTIVE)
                set_auth_principal(principal)
                try:
                    executed = await knowledge_base_scope_service.runtime_visible_knowledge_base_scope(_ACTIVE)
                finally:
                    clear_context()

                assert {item.id for item in listed} == _READ_AFTER[caller], caller
                assert set(batched) == _READ_AFTER[caller], caller
                assert set(executed) == _READ_AFTER[caller], caller
                assert _READ_BEFORE[caller] <= _READ_AFTER[caller], caller
                relations = {item.id: item.scope_relation for item in listed}
                assert relations[TENANT_KB] == relations[ROOT_KB] == "tenant", caller

            await asyncio.to_thread(
                apply_revision_operation, database_url, "0362_root_owned_knowledge_bases_tenant_wide", "downgrade"
            )
            async with engine.connect() as connection:
                root_owner = await connection.scalar(
                    sa.text("SELECT owner_provider FROM knowledge_bases WHERE id = CAST(:id AS uuid)"), {"id": ROOT_KB}
                )
            assert root_owner is None
        finally:
            await engine.dispose()


async def test_root_owned_kb_name_shared_with_a_tenant_wide_kb_stops_the_upgrade() -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", _BEFORE_MIGRATION)
        engine = create_async_engine(database_url.replace("+psycopg", "+asyncpg"))
        tenant_id, root_id = str(uuid4()), str(uuid4())
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text("""
                        INSERT INTO knowledge_bases (id, name, config, owner_provider, owner_scope_type, owner_scope_id)
                        VALUES (CAST(:id AS uuid), 'Handbook', '{}'::jsonb, :provider, :scope_type, :scope_id)
                    """),
                    [
                        {"id": tenant_id, "provider": None, "scope_type": None, "scope_id": None},
                        {"id": root_id, "provider": "fabrikam", "scope_type": "product", "scope_id": "fabrikam-suite"},
                    ],
                )
            output = await _alembic(database_url, "upgrade", "head", expected_returncode=1)
            assert root_id in output and tenant_id in output
            async with engine.connect() as connection:
                owner = await connection.scalar(
                    sa.text("SELECT owner_scope_id FROM knowledge_bases WHERE id = CAST(:id AS uuid)"), {"id": root_id}
                )
            assert owner == "fabrikam-suite"
        finally:
            await engine.dispose()
