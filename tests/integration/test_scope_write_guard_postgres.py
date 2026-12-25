"""Core reference writers retain the provider's guard in their actual transaction."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import os
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.asyncio.session import AsyncSessionTransaction

from agentflow_core.catalog_authoring.catalog_ownership_activation import change_catalog_ownership_activation
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.connection import tenant_context
from agentflow_core.database.migration_models import (
    Agent,
    ArtifactModel,
    KnowledgeBaseModel,
    PromptBlock,
    PromptConfig,
    ScopedConfigOverrideModel,
    ScopedResourceBindingModel,
    SkillModel,
    TenantMappingModel,
)
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.prompt_store import PromptBlockSnapshot, PromptStore
from agentflow_core.knowledge import knowledge_base
from agentflow_core.plugins.contracts import (
    AuthPrincipal,
    PluginProviderUnavailableError,
    ScopePath,
    ScopeRef,
    ScopeWriteRequest,
)
from agentflow_core.plugins.registry import plugin_registry
from agentflow_core.plugins.scope_lifecycle import validate_scope_writes_in_session
from agentflow_core.scoping.resource_binding_writes import upsert_scoped_resource_binding_in_session
from agentflow_core.scoping.scoped_config_override_service import ScopedConfigOverrideService
from agentflow_core.scoping.scoped_resource_binding_service import ScopedResourceBindingService
from agentflow_core.scoping.tenant_mapping_service import TenantMappingService
from tests.fixtures.catalog_ownership import drain_receipt
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.prerequisites import require_env

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
_REFERENCE_WRITERS = (
    "override",
    "patch",
    "binding",
    "mapping",
    "kb-save",
    "prompt-create",
    "prompt-seed",
    "prompt-publish",
    "catalog-artifact",
    "catalog-receipt",
)


class _GuardedDirectory:
    def __init__(self, provider: str, state: sa.Table) -> None:
        self.provider, self.state = provider, state
        self.attempted, self.entered, self.release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.calls = 0
        self.batches: list[tuple[ScopeWriteRequest, ...]] = []
        self.release.set()

    async def resolve_scope_path(self, *, principal: AuthPrincipal, scope: ScopeRef) -> ScopePath | None:
        _ = principal, scope
        return None

    async def validate_scope_writes_in_session(
        self, *, session: AsyncSession, requests: tuple[ScopeWriteRequest, ...]
    ) -> None:
        ids = {value for request in requests for value in (request.scope.scope_id, *request.related_scope_ids)}
        self.calls += 1
        self.batches.append(requests)
        self.attempted.set()
        await session.execute(
            sa.text(
                "SELECT pg_advisory_xact_lock_shared(hashtextextended(key, 0)) "
                "FROM unnest(CAST(:keys AS text[])) AS locks(key) ORDER BY key"
            ),
            {"keys": sorted(f"{self.provider}:{value}" for value in ids)},
        )
        self.entered.set()
        await self.release.wait()
        active = await session.scalars(
            sa.select(self.state.c.scope_id).where(self.state.c.scope_id.in_(ids), self.state.c.archived.is_(False))
        )
        if set(active) != ids:
            raise ValueError("Scope is unavailable")


@dataclass
class _Store:
    provider: str
    scope: ScopeRef
    sessions: async_sessionmaker
    state: sa.Table
    guard: _GuardedDirectory
    catalog_prepared: bool = False

    async def database(self) -> SimpleNamespace:
        return SimpleNamespace(async_session_factory=self.sessions)

    def prompt_database(self) -> PostgreSQLSessionPool:
        database = PostgreSQLSessionPool.__new__(PostgreSQLSessionPool)
        database.async_session_factory = self.sessions
        return database

    async def prepare_catalog(self) -> None:
        async with self.sessions.begin() as session:
            await self.activate_catalog(session)

    async def activate_catalog(self, session: AsyncSession, *, apply: bool = True) -> dict:
        if apply:
            self.catalog_prepared = True
        receipt = json.dumps(drain_receipt("scope_guard")).encode()
        revision = await session.scalar(sa.text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        return await change_catalog_ownership_activation(
            session,
            tenant="scope_guard",
            expected_revision=revision,
            receipt_raw=receipt,
            receipt_sha256=hashlib.sha256(receipt).hexdigest(),
            apply=apply,
        )

    async def artifact(self, owner: ScopeRef | None) -> dict:
        if owner is not None:
            await self.prepare_catalog()
        return await ContentCatalogStore(self.prompt_database()).create_db_artifact(
            name=f"guard_{self.scope.scope_id.replace('-', '')}",
            description="Owned artifact",
            label="Guard",
            body="Use facts.",
            icon="ui-card",
            available=True,
            created_by_user_id="writer",
            owner_scope=owner,
        )

    async def legacy_catalog(self, kind: str) -> dict:
        if kind == "artifact_type":
            return await self.artifact(None)
        return await ContentCatalogStore(self.prompt_database()).create_db_skill(
            name=f"guard_{self.scope.scope_id.replace('-', '')}",
            description="Legacy skill",
            body="Use facts.",
            created_by_user_id="writer",
        )

    async def receipt(self, kind: str, **document_changes) -> dict:
        catalog = await self.legacy_catalog(kind)
        async with self.sessions() as session:
            await upsert_scoped_resource_binding_in_session(
                session,
                provider=self.provider,
                scope_type="workspace",
                scope_id="root",
                resource_type=kind,
                resource_id=catalog["id"],
                binding_document={
                    "scoped_creation": True,
                    "scoped_creation_scope_type": self.scope.scope_type,
                    "scoped_creation_scope_id": self.scope.scope_id,
                    "enabled": False,
                    **document_changes,
                },
            )
            await session.commit()
        return catalog

    async def prepare_prompt(self, kind: str) -> None:
        async with self.sessions.begin() as session:
            if await session.get(Agent, self.scope.scope_id) is None:
                session.add(Agent(id=self.scope.scope_id, name=f"Guard{uuid.uuid4().hex}", is_system_agent=False))
                await session.flush()
            if kind == "prompt-publish" and not await session.scalar(
                sa.select(sa.exists().where(PromptConfig.agent_id == self.scope.scope_id))
            ):
                session.add(PromptConfig(agent_id=self.scope.scope_id, block_ids=[], revision=1))

    def prompt_snapshots(self, owners: list[dict[str, str] | None]) -> list[PromptBlockSnapshot]:
        return [
            {
                "block_id": f"guard_{index}",
                "owner_scope": owner,
                "description": "Owned prompt",
                "body": "Instructions",
                "message": "system",
                "type": "static",
                "mode": "cached",
                "scope": "conversation",
                "tags": [],
                "order": index,
                "ttl": None,
            }
            for index, owner in enumerate(owners)
        ]

    async def prompt_batch(self, kind: str, owners: list[dict | None]) -> None:
        snapshots = self.prompt_snapshots(owners)
        database = self.prompt_database()
        if kind == "prompt-seed":
            async with self.sessions() as session:
                await PromptStore(database).seed_agent_prompt_snapshot_in_session(
                    session,
                    agent_id=self.scope.scope_id,
                    block_ids=[block["block_id"] for block in snapshots],
                    snapshot_blocks=snapshots,
                    actor_user_id="writer",
                )
                await session.commit()
        else:
            await PromptStore(database).publish_tenant_prompt_config(
                agent_id=self.scope.scope_id,
                agent_name="Guard",
                block_ids=[block["block_id"] for block in snapshots],
                actor_user_id="writer",
                expected_revision=1,
                block_mutations=[{**block, "action": "upsert", "available": False} for block in snapshots],
                db_backed_block_ids=[],
            )

    async def write(self, kind: str) -> None:
        scope = {"provider": self.provider, "scope_type": self.scope.scope_type, "scope_id": self.scope.scope_id}
        if kind == "override":
            await ScopedConfigOverrideService(self.database).upsert_override(
                **scope, override_document={"enabled": True}
            )
        elif kind == "patch":
            await ScopedConfigOverrideService(self.database).patch_override_section(
                **scope, section="appearance", fields={"enabled": True}, expected_lock_version=0
            )
        elif kind == "binding":
            await ScopedResourceBindingService(self.database).upsert_binding(
                **scope, resource_type="agent", resource_id=str(uuid.uuid4())
            )
        elif kind == "mapping":
            await TenantMappingService(self.database).upsert_mapping(
                provider=self.provider,
                external_scope_type=self.scope.scope_type,
                external_scope_id=self.scope.scope_id,
                agentflow_tenant="scope_guard",
            )
        elif kind == "kb-save":
            kb = make_knowledge_base(
                name=f"guard-{self.scope.scope_id}",
                description="Owned KB",
                tenant="scope_guard",
                owner_scope=self.scope,
            )
            try:
                await kb.save_to_database(published=False)
            finally:
                await kb.close()
        elif kind == "prompt-create":
            await PromptStore(self.prompt_database()).create_prompt_block(
                name=f"guard_{self.scope.scope_id.replace('-', '')}",
                owner_scope=scope,
                description="Owned prompt",
                body="Instructions",
                message="system",
                block_type="static",
                mode="cached",
                scope="conversation",
                tags=[],
                order=None,
                ttl=None,
                agents=[],
                available=False,
                created_by_user_id="writer",
            )
        elif kind in {"prompt-seed", "prompt-publish"}:
            await self.prepare_prompt(kind)
            await self.prompt_batch(kind, [scope])
        elif kind == "catalog-artifact":
            await self.artifact(self.scope)
        elif kind == "catalog-receipt":
            await self.receipt("artifact_type")
        else:
            raise AssertionError(kind)

    async def try_archive_lock(self, session: AsyncSession) -> bool:
        result = await session.execute(
            sa.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"{self.provider}:{self.scope.scope_id}"},
        )
        return result.scalar_one()

    async def has_reference(self, session: AsyncSession) -> bool:
        result = await session.execute(
            sa.select(
                sa.or_(
                    sa.exists().where(ScopedConfigOverrideModel.provider == self.provider),
                    sa.exists().where(ScopedResourceBindingModel.provider == self.provider),
                    sa.exists().where(TenantMappingModel.provider == self.provider),
                    sa.exists().where(KnowledgeBaseModel.owner_provider == self.provider),
                    sa.exists().where(PromptBlock.owner_scope["provider"].astext == self.provider),
                    sa.exists().where(ArtifactModel.owner_scope["provider"].astext == self.provider),
                )
            )
        )
        return result.scalar_one()


@pytest.fixture
async def guard_store(monkeypatch: pytest.MonkeyPatch):
    url = require_env("BUDGET_TEST_DATABASE_URL", "scope storage runs against PostgreSQL")
    engine = create_async_engine(url.replace("postgresql://", "postgresql+asyncpg://", 1))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    provider = f"guard-{uuid.uuid4().hex}"
    scope = ScopeRef(provider=provider, scope_type="node", scope_id=str(uuid.uuid4()))
    state = sa.Table(
        f"guard_state_{uuid.uuid4().hex}",
        sa.MetaData(),
        sa.Column("scope_id", sa.Text, primary_key=True),
        sa.Column("archived", sa.Boolean, nullable=False),
    )
    async with engine.begin() as connection:
        await connection.run_sync(state.metadata.create_all)
        await connection.execute(
            state.insert(), [{"scope_id": scope.scope_id, "archived": False}, {"scope_id": "root", "archived": False}]
        )
    guard = _GuardedDirectory(provider, state)
    snapshot = plugin_registry.snapshot()
    plugin_registry.register_provider("scope_resolver", provider, guard)
    store = _Store(provider, scope, sessions, state, guard)
    monkeypatch.setattr(knowledge_base, "get_database", store.database)
    try:
        async with tenant_context("scope_guard"):
            yield store
    finally:
        plugin_registry.restore(snapshot)
        async with engine.begin() as connection:
            for model in (ScopedConfigOverrideModel, ScopedResourceBindingModel, TenantMappingModel):
                await connection.execute(sa.delete(model).where(model.provider == provider))
            await connection.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.owner_provider == provider))
            await connection.execute(
                sa.delete(PromptBlock).where(
                    sa.or_(
                        PromptBlock.owner_scope["provider"].astext == provider,
                        PromptBlock.owner_agent_id == scope.scope_id,
                    )
                )
            )
            await connection.execute(sa.delete(PromptConfig).where(PromptConfig.agent_id == scope.scope_id))
            await connection.execute(sa.delete(Agent).where(Agent.id == scope.scope_id))
            await connection.execute(
                sa.delete(ArtifactModel).where(ArtifactModel.name == f"guard_{scope.scope_id.replace('-', '')}")
            )
            await connection.execute(
                sa.delete(SkillModel).where(SkillModel.name == f"guard_{scope.scope_id.replace('-', '')}")
            )
            await connection.run_sync(state.metadata.drop_all)
        if store.catalog_prepared:
            async with sessions.begin() as session:
                revision = await session.scalar(sa.text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
                await change_catalog_ownership_activation(
                    session, tenant="scope_guard", expected_revision=revision, deactivate=True, apply=True
                )
        await engine.dispose()


@pytest.mark.protected_behavior("security-0066")
@pytest.mark.parametrize("kind", _REFERENCE_WRITERS)
async def test_archived_scope_rejects_each_reference_writer(guard_store: _Store, kind: str) -> None:
    async with guard_store.sessions.begin() as session:
        await session.execute(
            guard_store.state.update()
            .where(guard_store.state.c.scope_id == guard_store.scope.scope_id)
            .values(archived=True)
        )
    with pytest.raises(ValueError, match="Scope is unavailable"):
        await guard_store.write(kind)
    async with guard_store.sessions() as session:
        assert await guard_store.try_archive_lock(session)
        assert not await guard_store.has_reference(session)


@pytest.mark.protected_behavior("security-0089")
@pytest.mark.parametrize("kind", ["override", "patch", "binding", "mapping"])
async def test_writer_lock_lasts_until_reference_commit(guard_store: _Store, kind: str) -> None:
    guard_store.guard.release.clear()
    writer = asyncio.create_task(guard_store.write(kind))
    try:
        await asyncio.wait_for(guard_store.guard.entered.wait(), timeout=5)
        async with guard_store.sessions.begin() as archive:
            assert not await guard_store.try_archive_lock(archive)
        guard_store.guard.release.set()
        await writer
        async with guard_store.sessions.begin() as archive:
            assert await guard_store.try_archive_lock(archive)
            assert await guard_store.has_reference(archive)
    finally:
        guard_store.guard.release.set()
        if not writer.done():
            writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


@pytest.mark.protected_behavior("security-0078")
@pytest.mark.parametrize(
    "kind",
    [
        "kb-save",
        "prompt-create",
        "prompt-seed",
        "prompt-publish",
        "catalog-artifact",
        "catalog-receipt",
    ],
)
async def test_guard_remains_until_the_owning_write_commits(
    guard_store: _Store, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    committing, commit_allowed = asyncio.Event(), asyncio.Event()

    async def hold_commit(session: AsyncSession) -> None:
        await session.flush()
        if await guard_store.has_reference(session):
            committing.set()
            await commit_allowed.wait()

    class PendingWriteTransaction(AsyncSessionTransaction):
        # write_scope's owned transaction commits by exiting session.begin(), not through session.commit().
        async def __aexit__(self, type_, value, traceback) -> None:
            if type_ is None:
                await hold_commit(self.session)
            await super().__aexit__(type_, value, traceback)

    class PendingWriteSession(AsyncSession):
        async def commit(self) -> None:
            await hold_commit(self)
            await super().commit()

        def begin(self) -> AsyncSessionTransaction:
            return PendingWriteTransaction(self)

    observer_sessions = guard_store.sessions
    monkeypatch.setattr(
        guard_store,
        "sessions",
        async_sessionmaker(observer_sessions.kw["bind"], class_=PendingWriteSession, expire_on_commit=False),
    )
    writer = asyncio.create_task(guard_store.write(kind))
    try:
        await asyncio.wait_for(committing.wait(), timeout=5)
        async with observer_sessions.begin() as archive:
            assert not await guard_store.try_archive_lock(archive)
            assert not await guard_store.has_reference(archive)
        commit_allowed.set()
        await writer
        async with observer_sessions.begin() as archive:
            assert await guard_store.try_archive_lock(archive)
            assert await guard_store.has_reference(archive)
    finally:
        commit_allowed.set()
        if not writer.done():
            writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


@pytest.mark.protected_behavior("security-0064")
@pytest.mark.parametrize("kind", _REFERENCE_WRITERS)
async def test_archive_commit_rejects_a_waiting_writer(guard_store: _Store, kind: str) -> None:
    async with guard_store.sessions.begin() as archive:
        assert await guard_store.try_archive_lock(archive)
        await archive.execute(
            guard_store.state.update()
            .where(guard_store.state.c.scope_id == guard_store.scope.scope_id)
            .values(archived=True)
        )
        writer = asyncio.create_task(guard_store.write(kind))
        await asyncio.wait_for(guard_store.guard.attempted.wait(), timeout=5)
    with pytest.raises(ValueError, match="Scope is unavailable"):
        await writer
    async with guard_store.sessions() as session:
        assert not await guard_store.has_reference(session)


@pytest.mark.protected_behavior("security-0073")
@pytest.mark.parametrize(
    "kind",
    [
        "binding",
        "kb-save",
        "prompt-create",
        "prompt-seed",
        "prompt-publish",
        "catalog-artifact",
        "catalog-receipt",
    ],
)
async def test_cancelled_writer_rolls_back_and_releases_guard(guard_store: _Store, kind: str) -> None:
    guard_store.guard.release.clear()
    writer = asyncio.create_task(guard_store.write(kind))
    await asyncio.wait_for(guard_store.guard.entered.wait(), timeout=5)
    writer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writer
    async with guard_store.sessions.begin() as archive:
        assert await guard_store.try_archive_lock(archive)
        assert not await guard_store.has_reference(archive)


@pytest.mark.protected_behavior("security-0071")
async def test_caller_owned_binding_does_not_commit_or_release_guard(guard_store: _Store) -> None:
    async with guard_store.sessions() as caller:
        await upsert_scoped_resource_binding_in_session(
            caller,
            provider=guard_store.provider,
            scope_type=guard_store.scope.scope_type,
            scope_id=guard_store.scope.scope_id,
            resource_type="agent",
            resource_id=str(uuid.uuid4()),
        )
        async with guard_store.sessions.begin() as archive:
            assert not await guard_store.try_archive_lock(archive)
            assert not await guard_store.has_reference(archive)
        await caller.rollback()
    async with guard_store.sessions.begin() as archive:
        assert await guard_store.try_archive_lock(archive)
        assert not await guard_store.has_reference(archive)


@pytest.mark.protected_behavior("security-0070")
@pytest.mark.parametrize("relation", ["included", "excluded"])
async def test_binding_guard_checks_related_scope_ids(guard_store: _Store, relation: str) -> None:
    other = str(uuid.uuid4())
    async with guard_store.sessions.begin() as session:
        await session.execute(guard_store.state.insert().values(scope_id=other, archived=True))
    with pytest.raises(ValueError, match="Scope is unavailable"):
        await ScopedResourceBindingService(guard_store.database).upsert_binding(
            provider=guard_store.provider,
            scope_type=guard_store.scope.scope_type,
            scope_id=guard_store.scope.scope_id,
            resource_type="agent",
            resource_id=str(uuid.uuid4()),
            included_external_scope_ids=[other] if relation == "included" else [],
            excluded_external_scope_ids=[other] if relation == "excluded" else [],
        )
    async with guard_store.sessions() as session:
        assert not await guard_store.has_reference(session)


@pytest.mark.protected_behavior("security-0087")
@pytest.mark.parametrize(
    "kind",
    [
        "binding",
        "kb-save",
        "prompt-create",
        "prompt-seed",
        "prompt-publish",
        "catalog-artifact",
        "catalog-receipt",
    ],
)
async def test_unavailable_guard_cannot_allow_a_reference(
    guard_store: _Store, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        guard_store.guard,
        "validate_scope_writes_in_session",
        AsyncMock(side_effect=PluginProviderUnavailableError("provider offline")),
    )
    with pytest.raises(PluginProviderUnavailableError):
        await guard_store.write(kind)
    async with guard_store.sessions() as session:
        assert not await guard_store.has_reference(session)


@pytest.mark.protected_behavior("security-0067")
@pytest.mark.parametrize("legacy_owner", [False, True])
async def test_artifact_creation_preserves_unscoped_and_optional_guard_providers(
    guard_store: _Store, legacy_owner: bool
) -> None:
    owner = None
    if legacy_owner:
        provider = f"legacy-{uuid.uuid4().hex}"
        plugin_registry.register_provider(
            "scope_resolver", provider, SimpleNamespace(resolve_scope_path=guard_store.guard.resolve_scope_path)
        )
        owner = ScopeRef(provider=provider, scope_type="node", scope_id=guard_store.scope.scope_id)
    artifact = await guard_store.artifact(owner)
    async with guard_store.sessions() as session:
        row = await session.get(ArtifactModel, artifact["id"])
        assert row is not None
        assert row.owner_scope == (owner.model_dump() if owner is not None else None)
    assert guard_store.guard.calls == 0


@pytest.mark.protected_behavior("security-0077")
@pytest.mark.parametrize("kind", ["skill", "artifact_type"])
async def test_catalog_receipt_guards_both_binding_and_definition_owner(guard_store: _Store, kind: str) -> None:
    await guard_store.receipt(kind)
    assert guard_store.guard.calls == 1
    assert {request.scope for request in guard_store.guard.batches[0]} == {
        ScopeRef(provider=guard_store.provider, scope_type="workspace", scope_id="root"),
        guard_store.scope,
    }


@pytest.mark.protected_behavior("security-0079")
@pytest.mark.parametrize(
    "changes",
    [{"scoped_creation_scope_type": None}, {"scoped_creation_scope_id": 17}, {"scoped_creation_scope_id": ""}],
)
async def test_malformed_catalog_receipt_cannot_persist_ownership(guard_store: _Store, changes: dict) -> None:
    with pytest.raises(ValueError):
        await guard_store.receipt("artifact_type", **changes)
    async with guard_store.sessions() as session:
        assert not await guard_store.has_reference(session)


@pytest.mark.protected_behavior("security-0088")
async def test_unrecognized_catalog_document_does_not_invent_an_owner(guard_store: _Store) -> None:
    async with guard_store.sessions.begin() as session:
        await session.execute(
            guard_store.state.update()
            .where(guard_store.state.c.scope_id == guard_store.scope.scope_id)
            .values(archived=True)
        )
    await guard_store.receipt("artifact_type", scoped_creation=False)
    assert {request.scope.scope_id for request in guard_store.guard.batches[0]} == {"root"}


@pytest.fixture
async def legacy_catalogs(guard_store: _Store):
    other = ScopeRef(provider=guard_store.provider, scope_type="node", scope_id=str(uuid.uuid4()))
    async with guard_store.sessions.begin() as session:
        await session.execute(guard_store.state.insert().values(scope_id=other.scope_id, archived=False))
    skill = await guard_store.receipt("skill")
    artifact = await guard_store.receipt("artifact_type", scoped_creation_scope_id=other.scope_id)
    guard_store.guard.calls = 0
    guard_store.guard.batches.clear()
    guard_store.guard.attempted.clear()
    guard_store.guard.entered.clear()
    return [(SkillModel, skill["id"], guard_store.scope), (ArtifactModel, artifact["id"], other)]


@pytest.mark.protected_behavior("security-0075")
@pytest.mark.parametrize("failure", ["archived", "unavailable"])
async def test_catalog_activation_rejection_preserves_every_owner_and_activation_state(
    guard_store: _Store, legacy_catalogs, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from unittest.mock import AsyncMock

    expected_error = ValueError
    if failure == "archived":
        async with guard_store.sessions.begin() as session:
            await session.execute(
                guard_store.state.update()
                .where(guard_store.state.c.scope_id == legacy_catalogs[1][2].scope_id)
                .values(archived=True)
            )
    else:
        expected_error = PluginProviderUnavailableError
        monkeypatch.setattr(
            guard_store.guard,
            "validate_scope_writes_in_session",
            AsyncMock(side_effect=expected_error("provider offline")),
        )
    async with guard_store.sessions.begin() as session:
        before = dict(
            (await session.execute(sa.text("SELECT * FROM catalog_ownership_activation WHERE id=1"))).mappings().one()
        )
        with pytest.raises(expected_error):
            await guard_store.activate_catalog(session)
        # Commit after catching rejection: a late guard must not hide partial writes behind an outer rollback.
    async with guard_store.sessions() as observer:
        after = dict(
            (await observer.execute(sa.text("SELECT * FROM catalog_ownership_activation WHERE id=1"))).mappings().one()
        )
        assert after == before
        for model, catalog_id, _owner in legacy_catalogs:
            assert await observer.scalar(sa.select(model.owner_scope).where(model.id == catalog_id)) is None


@pytest.mark.protected_behavior("security-0074")
async def test_catalog_activation_holds_all_owner_guards_until_caller_commit(
    guard_store: _Store, legacy_catalogs, monkeypatch: pytest.MonkeyPatch
) -> None:
    committing, commit_allowed = asyncio.Event(), asyncio.Event()
    model, catalog_id, _owner = legacy_catalogs[1]

    class PendingClassificationSession(AsyncSession):
        async def commit(self) -> None:
            if await self.scalar(sa.select(model.owner_scope).where(model.id == catalog_id)) is not None:
                committing.set()
                await commit_allowed.wait()
            await super().commit()

    observer_sessions = guard_store.sessions
    monkeypatch.setattr(
        guard_store,
        "sessions",
        async_sessionmaker(observer_sessions.kw["bind"], class_=PendingClassificationSession, expire_on_commit=False),
    )

    async def classify():
        async with guard_store.sessions() as session:
            await guard_store.activate_catalog(session)
            await session.commit()

    async def archive_locks(session):
        return (
            await session.scalars(
                sa.text(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(key, 0)) "
                    "FROM unnest(CAST(:keys AS text[])) AS locks(key) ORDER BY key"
                ),
                {"keys": [f"{guard_store.provider}:{owner.scope_id}" for _, _, owner in legacy_catalogs]},
            )
        ).all()

    writer = asyncio.create_task(classify())
    try:
        await asyncio.wait_for(committing.wait(), timeout=5)
        async with observer_sessions.begin() as archive:
            assert await archive_locks(archive) == [False, False]
            for row_model, row_id, _ in legacy_catalogs:
                assert await archive.scalar(sa.select(row_model.owner_scope).where(row_model.id == row_id)) is None
        assert guard_store.guard.calls == 1
        assert {request.scope for request in guard_store.guard.batches[0]} == {owner for _, _, owner in legacy_catalogs}
        commit_allowed.set()
        await writer
        async with observer_sessions.begin() as archive:
            assert await archive_locks(archive) == [True, True]
            for row_model, row_id, owner in legacy_catalogs:
                assert (
                    await archive.scalar(sa.select(row_model.owner_scope).where(row_model.id == row_id))
                    == owner.model_dump()
                )
    finally:
        commit_allowed.set()
        if not writer.done():
            writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


@pytest.mark.protected_behavior("security-0072")
async def test_cancelled_catalog_activation_releases_guard_without_backfill(
    guard_store: _Store, legacy_catalogs
) -> None:
    guard_store.guard.release.clear()

    async def classify():
        async with guard_store.sessions.begin() as session:
            await guard_store.activate_catalog(session)

    writer = asyncio.create_task(classify())
    try:
        await asyncio.wait_for(guard_store.guard.entered.wait(), timeout=5)
        writer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writer
        async with guard_store.sessions.begin() as observer:
            assert await guard_store.try_archive_lock(observer)
            for model, catalog_id, _ in legacy_catalogs:
                assert await observer.scalar(sa.select(model.owner_scope).where(model.id == catalog_id)) is None
    finally:
        if not writer.done():
            writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


@pytest.mark.protected_behavior("security-0076")
@pytest.mark.parametrize("action", ["dry-run", "deactivate"])
async def test_catalog_inspection_and_deactivation_do_not_require_owner_admission(
    guard_store: _Store, legacy_catalogs, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from unittest.mock import AsyncMock

    guard = AsyncMock(side_effect=AssertionError("Read-only inspection and release must not validate new ownership"))
    monkeypatch.setattr(guard_store.guard, "validate_scope_writes_in_session", guard)
    async with guard_store.sessions.begin() as session:
        if action == "dry-run":
            report = await guard_store.activate_catalog(session, apply=False)
            assert report["applied"] is False
        else:
            revision = await session.scalar(sa.text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
            report = await change_catalog_ownership_activation(
                session, tenant="scope_guard", expected_revision=revision, deactivate=True, apply=True
            )
            assert report["state"] == "inactive"
        for model, catalog_id, _ in legacy_catalogs:
            assert await session.scalar(sa.select(model.owner_scope).where(model.id == catalog_id)) is None
    guard.assert_not_awaited()


@pytest.mark.protected_behavior("security-0068")
@pytest.mark.parametrize(
    ("failure", "expected_status", "expected_code", "expected_message"),
    [
        (ValueError, 422, "catalog_scope_invalid", "The resource scope is unavailable."),
        (
            PluginProviderUnavailableError,
            503,
            "catalog_scope_unavailable",
            "The resource scope provider is unavailable.",
        ),
    ],
)
async def test_artifact_http_guard_errors_are_safe_and_write_nothing(
    guard_store: _Store,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    failure,
    expected_status,
    expected_code,
    expected_message,
) -> None:
    from unittest.mock import AsyncMock, Mock

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints import artifact_types, catalog_scope
    from agentflow_core.app.middleware.auth import get_current_user
    from agentflow_core.plugins.contracts import ScopeOption
    from tests.fixtures.principals import authenticated_principal_fixture

    await guard_store.prepare_catalog()
    guard = AsyncMock(side_effect=failure("private-provider-token"))
    monkeypatch.setattr(guard_store.guard, "validate_scope_writes_in_session", guard)
    monkeypatch.setattr(artifact_types, "get_database", AsyncMock(return_value=guard_store.prompt_database()))
    invalidate_types, invalidate_prompts = Mock(), Mock()
    monkeypatch.setattr(artifact_types, "invalidate_tenant_artifact_type_cache", invalidate_types)
    monkeypatch.setattr(artifact_types, "invalidate_tenant_prompt_block_cache", invalidate_prompts)
    principal = authenticated_principal_fixture(
        user_id="catalog-admin",
        tenant_name="scope_guard",
        token_scopes=("agentflow:admin",),
    )
    selection = ScopePath(
        segments=(
            ScopeOption(
                ref=ScopeRef(provider=guard_store.provider, scope_type="workspace", scope_id="root"),
                display_name="Root",
            ),
            ScopeOption(ref=guard_store.scope, display_name="Owner"),
        )
    )
    monkeypatch.setattr(
        catalog_scope, "resolve_verified_scope_selection", AsyncMock(return_value=(guard_store.provider, selection))
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(artifact_types.router)
    app.dependency_overrides[get_current_user] = lambda: principal
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.post(
            "/artifact-types",
            json={
                "name": f"guard_{guard_store.scope.scope_id.replace('-', '')}",
                "description": "Owned artifact",
                "label": "Guard",
                "body": "Use facts.",
                "icon": "ui-card",
            },
        )
    assert guard.await_count == 1, (response.status_code, response.text)
    assert response.status_code == expected_status, response.text
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": expected_code,
        "message": expected_message,
        "details": None,
        "detail": expected_message,
    }
    assert "private-provider-token" not in caplog.text
    invalidate_types.assert_not_called()
    invalidate_prompts.assert_not_called()
    async with guard_store.sessions() as session:
        assert not await guard_store.has_reference(session)


@pytest.mark.protected_behavior("security-0065")
async def test_archived_owner_cannot_update_a_saved_kb(guard_store: _Store) -> None:
    await guard_store.write("kb-save")
    async with guard_store.sessions.begin() as session:
        kb_id = await session.scalar(
            sa.select(KnowledgeBaseModel.id).where(KnowledgeBaseModel.owner_provider == guard_store.provider)
        )
        await session.execute(guard_store.state.update().values(archived=True))
    kb = make_knowledge_base(
        name=f"guard-{guard_store.scope.scope_id}",
        description="Forbidden replacement",
        tenant="scope_guard",
        owner_scope=guard_store.scope,
    )
    kb._id = str(kb_id)
    try:
        with pytest.raises(ValueError, match="Scope is unavailable"):
            await kb.save_to_database(published=False)
    finally:
        await kb.close()
    async with guard_store.sessions() as session:
        assert (
            await session.scalar(sa.select(KnowledgeBaseModel.description).where(KnowledgeBaseModel.id == kb_id))
            == "Owned KB"
        )


@pytest.mark.protected_behavior("security-0080")
async def test_offline_legacy_assignment_and_quarantine_preserve_unscoped_saves(guard_store: _Store) -> None:
    import psycopg
    from psycopg.rows import dict_row

    from agentflow_core.scripts.kb_owner_inventory import (
        ManifestApplyError,
        _canonical_manifest,
        apply_manifest,
        inventory_tenant,
    )

    ids = []
    try:
        for index in range(2):
            kb = make_knowledge_base(
                name=f"legacy-{guard_store.scope.scope_id}-{index}", description="Legacy KB", tenant="scope_guard"
            )
            try:
                ids.append(uuid.UUID(await kb.save_to_database(published=False)))
            finally:
                await kb.close()

        def inventory():
            with psycopg.connect(os.environ["BUDGET_TEST_DATABASE_URL"], row_factory=dict_row) as connection:
                report = inventory_tenant(connection, "scope_guard", declared_system_kb_ids=frozenset({str(ids[0])}))
            return {row["kb_id"]: row for row in report["knowledge_bases"]}

        rows = await asyncio.to_thread(inventory)
        manifest, digest = _canonical_manifest(
            {
                "version": 1,
                "reviewed_by": "reviewer",
                "change_id": "test",
                "classifications": [
                    {
                        "tenant": "scope_guard",
                        "kb_id": str(ids[0]),
                        "action": "assign",
                        "owner": {"provider": "legacy", "scope_type": "product", "scope_id": "legacy"},
                        "expected_updated_at": rows[str(ids[0])]["updated_at"],
                        "evidence": "Reviewed code declaration",
                    },
                    {
                        "tenant": "scope_guard",
                        "kb_id": str(ids[1]),
                        "action": "quarantine",
                        "expected_updated_at": rows[str(ids[1])]["updated_at"],
                        "evidence": "No ownership evidence",
                        "reason": "Reviewed quarantine",
                    },
                ],
            }
        )

        def apply(*, batch_size=1):
            return apply_manifest(
                manifest,
                digest,
                env={},
                connector=lambda _tenant, _env, _read_only: psycopg.connect(
                    os.environ["BUDGET_TEST_DATABASE_URL"], row_factory=dict_row
                ),
                batch_size=batch_size,
                declared_system_kb_ids_by_tenant={"scope_guard": frozenset({str(ids[0])})},
            )

        async with guard_store.sessions.begin() as session:
            await session.execute(
                sa.update(KnowledgeBaseModel)
                .where(KnowledgeBaseModel.id == ids[0])
                .values(description="Changed after inventory")
            )
        with pytest.raises(ManifestApplyError, match="KB changed after inventory"):
            await asyncio.to_thread(apply, batch_size=2)
        async with guard_store.sessions() as session:
            unchanged = await session.execute(
                sa.select(KnowledgeBaseModel.owner_provider, KnowledgeBaseModel.owner_quarantine_receipt).where(
                    KnowledgeBaseModel.id.in_(ids)
                )
            )
            assert unchanged.all() == [(None, None), (None, None)]
        rows = await asyncio.to_thread(inventory)
        for entry in manifest["classifications"]:
            entry["expected_updated_at"] = rows[entry["kb_id"]]["updated_at"]
        manifest, digest = _canonical_manifest(manifest)
        assert await asyncio.to_thread(apply) == [{"tenant": "scope_guard", "applied": 2, "already_applied": 0}]
        assert await asyncio.to_thread(apply) == [{"tenant": "scope_guard", "applied": 0, "already_applied": 2}]
        async with guard_store.sessions() as session:
            assigned, quarantined = [await session.get(KnowledgeBaseModel, kb_id) for kb_id in ids]
            assert (assigned.owner_provider, assigned.owner_scope_type, assigned.owner_scope_id) == (
                "legacy",
                "product",
                "legacy",
            )
            assert quarantined.available is False
            assert quarantined.owner_provider is None
            assert quarantined.owner_quarantine_receipt["manifest_digest"] == digest
    finally:
        async with guard_store.sessions.begin() as session:
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id.in_(ids)))


@pytest.mark.protected_behavior("security-0081")
@pytest.mark.parametrize("kind", ["prompt-seed", "prompt-publish"])
async def test_prompt_batch_checks_every_owner_before_any_mutation(guard_store: _Store, kind: str) -> None:
    other = ScopeRef(provider=guard_store.provider, scope_type="node", scope_id=str(uuid.uuid4()))
    async with guard_store.sessions.begin() as session:
        await session.execute(guard_store.state.insert().values(scope_id=other.scope_id, archived=True))
    await guard_store.prepare_prompt(kind)
    with pytest.raises(ValueError, match="Scope is unavailable"):
        await guard_store.prompt_batch(kind, [guard_store.scope.model_dump(), other.model_dump()])
    assert guard_store.guard.calls == 1
    assert {request.scope.scope_id for request in guard_store.guard.batches[0]} == {
        guard_store.scope.scope_id,
        other.scope_id,
    }
    async with guard_store.sessions() as session:
        assert not await guard_store.has_reference(session)
        config = await session.scalar(
            sa.select(PromptConfig).where(PromptConfig.agent_id == guard_store.scope.scope_id)
        )
        if kind == "prompt-seed":
            assert config is None
        else:
            assert (config.block_ids, config.revision) == ([], 1)


@pytest.mark.protected_behavior("security-0083")
@pytest.mark.parametrize("kind", ["prompt-create", "prompt-publish"])
async def test_prompt_legacy_none_owner_remains_usable(guard_store: _Store, kind: str) -> None:
    name = f"legacy_{uuid.uuid4().hex}"
    try:
        if kind == "prompt-create":
            await PromptStore(guard_store.prompt_database()).create_prompt_block(
                name=name,
                owner_scope=None,
                description="Legacy prompt",
                body="Instructions",
                message="system",
                block_type="static",
                mode="cached",
                scope="conversation",
                tags=[],
                order=None,
                ttl=None,
                agents=[],
                available=True,
                created_by_user_id="writer",
            )
        else:
            await guard_store.prepare_prompt(kind)
            await guard_store.prompt_batch(kind, [None])
        assert guard_store.guard.calls == 0
        async with guard_store.sessions() as session:
            query = sa.select(PromptBlock).where(
                PromptBlock.name == name
                if kind == "prompt-create"
                else PromptBlock.owner_agent_id == guard_store.scope.scope_id
            )
            block = await session.scalar(query)
            assert block is not None
            assert block.owner_scope is None
            assert block.archived_at is None
    finally:
        async with guard_store.sessions.begin() as session:
            await session.execute(sa.delete(PromptBlock).where(PromptBlock.name == name))


@pytest.mark.protected_behavior("security-0085")
async def test_prompt_seed_returns_with_guard_and_rows_owned_by_caller_transaction(guard_store: _Store) -> None:
    await guard_store.prepare_prompt("prompt-seed")
    snapshots = guard_store.prompt_snapshots([guard_store.scope.model_dump()])
    async with guard_store.sessions() as caller:
        await PromptStore(guard_store.prompt_database()).seed_agent_prompt_snapshot_in_session(
            caller,
            agent_id=guard_store.scope.scope_id,
            block_ids=["guard_0"],
            snapshot_blocks=snapshots,
            actor_user_id="writer",
        )
        async with guard_store.sessions.begin() as archive:
            assert not await guard_store.try_archive_lock(archive)
            assert not await guard_store.has_reference(archive)
        await caller.rollback()
    async with guard_store.sessions.begin() as archive:
        assert await guard_store.try_archive_lock(archive)
        assert not await guard_store.has_reference(archive)
        assert not await archive.scalar(
            sa.select(sa.exists().where(PromptConfig.agent_id == guard_store.scope.scope_id))
        )


@pytest.mark.protected_behavior("security-0086")
@pytest.mark.parametrize("kind", ["prompt-seed", "prompt-publish"])
async def test_prompt_upsert_guards_retained_owner_even_when_supplied_owner_is_none(
    guard_store: _Store, kind: str
) -> None:
    await guard_store.prepare_prompt("prompt-seed")
    await guard_store.prompt_batch("prompt-seed", [guard_store.scope.model_dump()])
    async with guard_store.sessions.begin() as session:
        await session.execute(guard_store.state.update().values(archived=True))
    snapshots = guard_store.prompt_snapshots([None])
    snapshots[0]["body"] = "Forbidden replacement"
    with pytest.raises(ValueError, match="Scope is unavailable"):
        if kind == "prompt-seed":
            async with guard_store.sessions() as session:
                await PromptStore(guard_store.prompt_database()).seed_agent_prompt_snapshot_in_session(
                    session,
                    agent_id=guard_store.scope.scope_id,
                    block_ids=["guard_0"],
                    snapshot_blocks=snapshots,
                    actor_user_id="writer",
                )
                await session.commit()
        else:
            await PromptStore(guard_store.prompt_database()).publish_tenant_prompt_config(
                agent_id=guard_store.scope.scope_id,
                agent_name="Guard",
                block_ids=["guard_0"],
                actor_user_id="writer",
                expected_revision=1,
                block_mutations=[{**snapshots[0], "action": "upsert", "expected_revision": 1, "available": False}],
                db_backed_block_ids=[],
            )
    async with guard_store.sessions() as session:
        block = await session.scalar(
            sa.select(PromptBlock).where(PromptBlock.owner_agent_id == guard_store.scope.scope_id)
        )
        assert (block.body, block.revision, block.available, block.owner_scope) == (
            "Instructions",
            1,
            True,
            guard_store.scope.model_dump(),
        )


@pytest.mark.protected_behavior("security-0082")
@pytest.mark.parametrize("kind", ["reset", "delete"])
async def test_prompt_history_release_does_not_require_an_active_owner(guard_store: _Store, kind: str) -> None:
    if kind == "reset":
        await guard_store.write("prompt-seed")
    else:
        await guard_store.write("prompt-create")
    guard_store.guard.calls = 0
    async with guard_store.sessions.begin() as session:
        await session.execute(guard_store.state.update().values(archived=True))
    if kind == "reset":
        await PromptStore(guard_store.prompt_database()).publish_tenant_prompt_config(
            agent_id=guard_store.scope.scope_id,
            agent_name="Guard",
            block_ids=[],
            actor_user_id="writer",
            expected_revision=1,
            block_mutations=[{"action": "reset", "block_id": "guard_0", "expected_revision": 1}],
            db_backed_block_ids=[],
        )
    else:
        assert await PromptStore(guard_store.prompt_database()).delete_prompt_block(
            f"guard_{guard_store.scope.scope_id.replace('-', '')}", expected_revision=1
        )
    assert guard_store.guard.calls == 0
    async with guard_store.sessions() as session:
        assert not await session.scalar(
            sa.select(
                sa.exists().where(
                    PromptBlock.owner_scope["provider"].astext == guard_store.provider, PromptBlock.live()
                )
            )
        )


@pytest.mark.protected_behavior("security-0084")
@pytest.mark.parametrize("kind", ["prompt-seed", "prompt-publish"])
@pytest.mark.parametrize("size", [1, 64])
async def test_prompt_owner_validation_has_bounded_queries_and_one_complete_provider_batch(
    guard_store: _Store, kind: str, size: int
) -> None:
    scopes = [guard_store.scope] + [
        ScopeRef(provider=guard_store.provider, scope_type="node", scope_id=str(uuid.uuid4())) for _ in range(size - 1)
    ]
    if size > 1:
        async with guard_store.sessions.begin() as session:
            await session.execute(
                guard_store.state.insert(), [{"scope_id": scope.scope_id, "archived": False} for scope in scopes[1:]]
            )
    await guard_store.prepare_prompt(kind)
    selects = []

    def capture(_connection, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    engine = guard_store.sessions.kw["bind"].sync_engine
    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        await guard_store.prompt_batch(kind, [scope.model_dump() for scope in scopes])
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)
    assert len(selects) <= 5
    assert guard_store.guard.calls == 1
    assert {request.scope.scope_id for request in guard_store.guard.batches[0]} == {scope.scope_id for scope in scopes}
    async with guard_store.sessions() as session:
        assert (
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(PromptBlock)
                .where(PromptBlock.owner_agent_id == guard_store.scope.scope_id)
            )
            == size
        )


@pytest.mark.protected_behavior("security-0069")
async def test_batch_guard_receives_all_references_once(guard_store: _Store) -> None:
    archived = ScopeRef(provider=guard_store.provider, scope_type="node", scope_id=str(uuid.uuid4()))
    async with guard_store.sessions.begin() as session:
        await session.execute(guard_store.state.insert().values(scope_id=archived.scope_id, archived=True))
    async with guard_store.sessions() as session:
        with pytest.raises(ValueError, match="Scope is unavailable"):
            await validate_scope_writes_in_session(
                session, (ScopeWriteRequest(scope=guard_store.scope), ScopeWriteRequest(scope=archived)) * 32
            )
    assert guard_store.guard.calls == 1
