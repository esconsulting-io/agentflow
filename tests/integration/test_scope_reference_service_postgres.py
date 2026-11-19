"""Formal ownership blocks archival without opening or committing a transaction."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from framework.database.migration_models import (
    ArtifactModel,
    KBCreationOperationModel,
    KnowledgeBaseModel,
    ManagedWikiPage,
    PromptBlock,
    ScopedConfigOverrideModel,
    ScopedResourceBindingModel,
    SkillModel,
    TenantMappingModel,
)
from framework.plugins.contracts import ScopeRef
from framework.services.scope_reference_service import has_scope_references_in_session

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_SOURCES = {
    "override": (ScopedConfigOverrideModel, ("provider", "scope_type", "scope_id")),
    "binding": (ScopedResourceBindingModel, ("provider", "scope_type", "scope_id")),
    "mapping": (TenantMappingModel, ("provider", "external_scope_type", "external_scope_id")),
    "wiki": (ManagedWikiPage, ("provider", "owner_scope_type", "owner_scope_id")),
    "kb": (KnowledgeBaseModel, ("owner_provider", "owner_scope_type", "owner_scope_id")),
    "operation": (KBCreationOperationModel, ("owner_provider", "owner_scope_type", "owner_scope_id")),
    "prompt": (PromptBlock, None),
    "skill": (SkillModel, None),
    "artifact": (ArtifactModel, None),
}


@dataclass
class _Store:
    scope: ScopeRef
    session: AsyncSession
    sessions: async_sessionmaker
    legacy_ids: list[uuid.UUID] = field(default_factory=list)

    async def seed_catalog_receipt(self, kind: str, *, definition_exists: bool = True, **changes) -> None:
        catalog_id = uuid.uuid4()
        self.legacy_ids.append(catalog_id)
        if definition_exists:
            model = SkillModel if kind == "skill" else ArtifactModel
            await self.session.execute(
                sa.insert(model).values(
                    id=catalog_id,
                    name=f"legacy_{catalog_id.hex}",
                    description="Preclassification definition",
                    body="Use facts.",
                    owner_scope=None,
                    available=False,
                    is_active=False,
                    **({"label": "Legacy"} if kind == "artifact_type" else {}),
                )
            )
        await self.session.execute(
            sa.insert(ScopedResourceBindingModel).values(
                provider=self.scope.provider,
                scope_type="workspace",
                scope_id="different-root",
                resource_type=kind,
                resource_id=str(catalog_id),
                binding_document={
                    "enabled": False,
                    "scoped_creation": True,
                    "scoped_creation_scope_type": self.scope.scope_type,
                    "scoped_creation_scope_id": self.scope.scope_id,
                    **changes,
                },
            )
        )

    async def seed(self, source: str, **changes) -> None:
        model, fields = _SOURCES[source]
        unique = uuid.uuid4().hex
        values = {
            "override": {"override_document": {}},
            "binding": {"resource_type": "agent", "resource_id": unique},
            "mapping": {"agentflow_tenant": "scope_guard"},
            "wiki": {"path": f"{unique}.md", "content": "owned", "created_by_user_id": unique},
            "kb": {"id": uuid.uuid4(), "name": unique, "config": {}, "is_active": False},
            "operation": {
                "tenant_id": "scope_guard",
                "target_kb_id": uuid.uuid4(),
                "name": unique,
                "normalized_name": unique,
                "source_type": "url",
                "created_by_user_id": unique,
                "idempotency_key": unique,
                "request_fingerprint": unique,
                "owner_protocol_version": 1,
            },
            "prompt": {"name": unique, "body": "owned", "is_active": True, "available": False},
            "skill": {
                "id": uuid.uuid4(),
                "name": unique,
                "description": "owned",
                "is_active": False,
                "available": False,
            },
            "artifact": {
                "id": uuid.uuid4(),
                "name": unique,
                "label": unique,
                "description": "owned",
                "is_active": False,
                "available": False,
            },
        }[source]
        if fields is None:
            values["owner_scope"] = self.scope.model_dump()
        else:
            values.update(zip(fields, (self.scope.provider, self.scope.scope_type, self.scope.scope_id), strict=True))
        await self.session.execute(sa.insert(model).values(**(values | changes)))


@pytest.fixture
async def store():
    url = os.getenv("BUDGET_TEST_DATABASE_URL")
    if not url:
        pytest.skip("BUDGET_TEST_DATABASE_URL is required for PostgreSQL integration")
    engine = create_async_engine(url.replace("postgresql://", "postgresql+asyncpg://", 1))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    scope = ScopeRef(provider=f"refs-{uuid.uuid4().hex}", scope_type="node", scope_id=str(uuid.uuid4()))
    store = None
    try:
        async with sessions() as session:
            store = _Store(scope, session, sessions)
            yield store
            await session.rollback()
    finally:
        # Also clean up if a broken query unexpectedly commits its caller.
        async with engine.begin() as connection:
            for model, fields in _SOURCES.values():
                provider = getattr(model, fields[0]) if fields else model.owner_scope["provider"].astext
                await connection.execute(sa.delete(model).where(provider == scope.provider))
            if store is not None:
                for model in (SkillModel, ArtifactModel):
                    await connection.execute(sa.delete(model).where(model.id.in_(store.legacy_ids)))
        await engine.dispose()


@pytest.mark.parametrize("source", _SOURCES)
async def test_each_formal_owner_blocks_archive_and_preserves_exact_namespace(store: _Store, source: str) -> None:
    await store.seed(source)
    assert await has_scope_references_in_session(store.session, scopes=[store.scope])
    unrelated = []
    for key in ("provider", "scope_type", "scope_id"):
        different = ScopeRef(**(store.scope.model_dump() | {key: f"other-{uuid.uuid4().hex}"}))
        unrelated.append(different)
        assert not await has_scope_references_in_session(store.session, scopes=[different])
    assert not await has_scope_references_in_session(store.session, scopes=unrelated)


@pytest.mark.parametrize("kind", ["skill", "artifact_type"])
async def test_root_only_catalog_receipt_retains_its_exact_owner(store: _Store, kind: str) -> None:
    await store.seed_catalog_receipt(kind)
    assert await has_scope_references_in_session(store.session, scopes=[store.scope])
    for key in ("provider", "scope_type", "scope_id"):
        other = ScopeRef(**(store.scope.model_dump() | {key: f"other-{uuid.uuid4().hex}"}))
        assert not await has_scope_references_in_session(store.session, scopes=[other])
    async with store.sessions() as observer:
        assert not await has_scope_references_in_session(observer, scopes=[store.scope])


@pytest.mark.parametrize("kind", ["skill", "artifact_type"])
@pytest.mark.parametrize(
    "case", ["missing-definition", "ordinary-document", "wrong-type", "wrong-id", "non-text-type", "non-text-id"]
)
async def test_unrelated_receipt_metadata_does_not_claim_a_catalog_owner(store: _Store, kind: str, case: str) -> None:
    changes = {
        "ordinary-document": {"scoped_creation": False},
        "wrong-type": {"scoped_creation_scope_type": "other-type"},
        "wrong-id": {"scoped_creation_scope_id": "other-id"},
    }.get(case, {})
    if case == "non-text-type":
        store.scope = ScopeRef(**(store.scope.model_dump() | {"scope_type": "17"}))
        changes = {"scoped_creation_scope_type": 17}
    elif case == "non-text-id":
        store.scope = ScopeRef(**(store.scope.model_dump() | {"scope_id": "17"}))
        changes = {"scoped_creation_scope_id": 17}
    await store.seed_catalog_receipt(kind, definition_exists=case != "missing-definition", **changes)
    assert not await has_scope_references_in_session(store.session, scopes=[store.scope])


@pytest.mark.parametrize("relation", ["included_external_scope_ids", "excluded_external_scope_ids"])
async def test_related_binding_ids_match_their_provider_independently_of_owner_type(
    store: _Store, relation: str
) -> None:
    await store.seed("binding", scope_id="different-owner", **{relation: [store.scope.scope_id]})
    assert await has_scope_references_in_session(store.session, scopes=[store.scope])
    other_type = ScopeRef(**(store.scope.model_dump() | {"scope_type": "product"}))
    assert await has_scope_references_in_session(store.session, scopes=[other_type])
    other_provider = ScopeRef(**(store.scope.model_dump() | {"provider": "different-provider"}))
    assert not await has_scope_references_in_session(store.session, scopes=[other_provider])


@pytest.mark.parametrize("status", ["draft", "published"])
async def test_both_wiki_states_retain_ownership(store: _Store, status: str) -> None:
    await store.seed("wiki", status=status)
    assert await has_scope_references_in_session(store.session, scopes=[store.scope])


@pytest.mark.parametrize("is_active", [True, False])
async def test_prompt_tombstone_releases_ownership_but_unavailable_active_block_retains_it(
    store: _Store, is_active: bool
) -> None:
    await store.seed("prompt", is_active=is_active, available=False)
    assert await has_scope_references_in_session(store.session, scopes=[store.scope]) is is_active


@pytest.mark.parametrize(
    "status",
    [
        "staging",
        "queued",
        "processing",
        "validating",
        "publishing",
        "cleanup_pending",
        "failed_clean",
        "escalated",
        "ready",
        "expired",
    ],
)
async def test_retained_operation_ownership_only_ends_after_ready_or_expiry(store: _Store, status: str) -> None:
    await store.seed("operation", status=status, dismissed_at=datetime.now(UTC) if status == "failed_clean" else None)
    assert await has_scope_references_in_session(store.session, scopes=[store.scope]) is (
        status not in {"ready", "expired"}
    )


async def test_query_sees_caller_uncommitted_ownership_without_committing_it(store: _Store) -> None:
    await store.seed("wiki")
    assert await has_scope_references_in_session(store.session, scopes=[store.scope])
    async with store.sessions() as observer:
        assert not await has_scope_references_in_session(observer, scopes=[store.scope])
    await store.session.rollback()
    assert not await has_scope_references_in_session(store.session, scopes=[store.scope])


async def test_statement_count_stays_bounded_for_empty_single_duplicate_and_large_batches(store: _Store) -> None:
    await store.seed_catalog_receipt("artifact_type")
    statements = []

    def record_statement(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    engine = store.session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record_statement)
    try:
        assert not await has_scope_references_in_session(store.session, scopes=[])
        assert statements == []
        for scopes in (
            [store.scope],
            [store.scope] * 64,
            [ScopeRef(provider=store.scope.provider, scope_type="node", scope_id=str(uuid.uuid4())) for _ in range(63)]
            + [store.scope],
        ):
            statements.clear()
            assert await has_scope_references_in_session(store.session, scopes=scopes)
            assert len(statements) == 1
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_statement)
