"""Core reference writers retain the provider's guard in their actual transaction."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from framework.database.connection import tenant_context
from framework.database.migration_models import (
    ManagedWikiPage,
    ScopedConfigOverrideModel,
    ScopedResourceBindingModel,
    TenantMappingModel,
)
from framework.plugins.contracts import (
    AuthPrincipal,
    PluginProviderUnavailableError,
    ScopePath,
    ScopeRef,
    ScopeWriteRequest,
)
from framework.plugins.registry import plugin_registry
from framework.services.scope_lifecycle import validate_scope_writes_in_session
from framework.services.scoped_config_override_service import ScopedConfigOverrideService
from framework.services.scoped_resource_binding_service import (
    ScopedResourceBindingService,
    upsert_scoped_resource_binding_in_session,
)
from framework.services.tenant_mapping_service import TenantMappingService
from framework.wiki import managed_wiki_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
_REFERENCE_WRITERS = ("override", "patch", "binding", "mapping", "wiki-draft", "wiki-published")


class _GuardedDirectory:
    def __init__(self, provider: str, state: sa.Table) -> None:
        self.provider, self.state = provider, state
        self.attempted, self.entered, self.release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.calls = 0
        self.release.set()

    async def resolve_scope_path(self, *, principal: AuthPrincipal, scope: ScopeRef) -> ScopePath | None:
        _ = principal, scope
        return None

    async def validate_scope_writes_in_session(
        self, *, session: AsyncSession, requests: tuple[ScopeWriteRequest, ...]
    ) -> None:
        ids = {value for request in requests for value in (request.scope.scope_id, *request.related_scope_ids)}
        self.calls += 1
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

    async def database(self) -> SimpleNamespace:
        return SimpleNamespace(async_session_factory=self.sessions)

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
        elif kind in {"wiki-draft", "wiki-published"}:
            await managed_wiki_service.upsert_managed_wiki_page(
                provider=self.provider,
                owner_scope_type=self.scope.scope_type,
                owner_scope_id=self.scope.scope_id,
                path=f"{self.scope.scope_id}.md",
                content="# Owned page",
                status="draft" if kind == "wiki-draft" else "published",
                actor_user_id=f"writer-{self.scope.scope_id}",
            )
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
                    sa.exists().where(ManagedWikiPage.provider == self.provider),
                )
            )
        )
        return result.scalar_one()


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch):
    url = os.getenv("BUDGET_TEST_DATABASE_URL")
    if not url:
        pytest.skip("BUDGET_TEST_DATABASE_URL is required for PostgreSQL integration")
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
        await connection.execute(state.insert().values(scope_id=scope.scope_id, archived=False))
    guard = _GuardedDirectory(provider, state)
    snapshot = plugin_registry.snapshot()
    plugin_registry.register_provider("scope_resolver", provider, guard)
    store = _Store(provider, scope, sessions, state, guard)
    monkeypatch.setattr(managed_wiki_service, "get_database", store.database)
    try:
        async with tenant_context("scope_guard"):
            yield store
    finally:
        plugin_registry.restore(snapshot)
        async with engine.begin() as connection:
            for model in (ScopedConfigOverrideModel, ScopedResourceBindingModel, TenantMappingModel, ManagedWikiPage):
                await connection.execute(sa.delete(model).where(model.provider == provider))
            await connection.run_sync(state.metadata.drop_all)
        await engine.dispose()


@pytest.mark.parametrize("kind", _REFERENCE_WRITERS)
async def test_archived_scope_rejects_each_reference_writer(store: _Store, kind: str) -> None:
    async with store.sessions.begin() as session:
        await session.execute(store.state.update().values(archived=True))
    with pytest.raises(ValueError, match="Scope is unavailable"):
        await store.write(kind)
    async with store.sessions() as session:
        assert await store.try_archive_lock(session)
        assert not await store.has_reference(session)


@pytest.mark.parametrize("kind", ["override", "patch", "binding", "mapping"])
async def test_writer_lock_lasts_until_reference_commit(store: _Store, kind: str) -> None:
    store.guard.release.clear()
    writer = asyncio.create_task(store.write(kind))
    try:
        await asyncio.wait_for(store.guard.entered.wait(), timeout=5)
        async with store.sessions.begin() as archive:
            assert not await store.try_archive_lock(archive)
        store.guard.release.set()
        await writer
        async with store.sessions.begin() as archive:
            assert await store.try_archive_lock(archive)
            assert await store.has_reference(archive)
    finally:
        store.guard.release.set()
        if not writer.done():
            writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


@pytest.mark.parametrize("kind", ["wiki-draft", "wiki-published"])
async def test_wiki_guard_remains_until_the_owning_write_commits(
    store: _Store, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    committing, commit_allowed = asyncio.Event(), asyncio.Event()

    class PendingWikiSession(AsyncSession):
        async def commit(self) -> None:
            owns_page = await self.scalar(sa.select(sa.exists().where(ManagedWikiPage.provider == store.provider)))
            if owns_page:
                committing.set()
                await commit_allowed.wait()
            await super().commit()

    database = SimpleNamespace(
        async_session_factory=async_sessionmaker(
            store.sessions.kw["bind"], class_=PendingWikiSession, expire_on_commit=False
        )
    )

    async def writing_database() -> SimpleNamespace:
        return database

    monkeypatch.setattr(managed_wiki_service, "get_database", writing_database)
    writer = asyncio.create_task(store.write(kind))
    try:
        await asyncio.wait_for(committing.wait(), timeout=5)
        async with store.sessions.begin() as archive:
            assert not await store.try_archive_lock(archive)
            assert not await store.has_reference(archive)
        commit_allowed.set()
        await writer
        async with store.sessions.begin() as archive:
            assert await store.try_archive_lock(archive)
            assert await store.has_reference(archive)
    finally:
        commit_allowed.set()
        if not writer.done():
            writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


@pytest.mark.parametrize("kind", _REFERENCE_WRITERS)
async def test_archive_commit_rejects_a_waiting_writer(store: _Store, kind: str) -> None:
    async with store.sessions.begin() as archive:
        assert await store.try_archive_lock(archive)
        await archive.execute(store.state.update().values(archived=True))
        writer = asyncio.create_task(store.write(kind))
        await asyncio.wait_for(store.guard.attempted.wait(), timeout=5)
    with pytest.raises(ValueError, match="Scope is unavailable"):
        await writer
    async with store.sessions() as session:
        assert not await store.has_reference(session)


@pytest.mark.parametrize("kind", ["binding", "wiki-draft"])
async def test_cancelled_writer_rolls_back_and_releases_guard(store: _Store, kind: str) -> None:
    store.guard.release.clear()
    writer = asyncio.create_task(store.write(kind))
    await asyncio.wait_for(store.guard.entered.wait(), timeout=5)
    writer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writer
    async with store.sessions.begin() as archive:
        assert await store.try_archive_lock(archive)
        assert not await store.has_reference(archive)


async def test_caller_owned_binding_does_not_commit_or_release_guard(store: _Store) -> None:
    async with store.sessions() as caller:
        await upsert_scoped_resource_binding_in_session(
            caller,
            provider=store.provider,
            scope_type=store.scope.scope_type,
            scope_id=store.scope.scope_id,
            resource_type="agent",
            resource_id=str(uuid.uuid4()),
        )
        async with store.sessions.begin() as archive:
            assert not await store.try_archive_lock(archive)
            assert not await store.has_reference(archive)
        await caller.rollback()
    async with store.sessions.begin() as archive:
        assert await store.try_archive_lock(archive)
        assert not await store.has_reference(archive)


@pytest.mark.parametrize("relation", ["included", "excluded"])
async def test_binding_guard_checks_related_scope_ids(store: _Store, relation: str) -> None:
    other = str(uuid.uuid4())
    async with store.sessions.begin() as session:
        await session.execute(store.state.insert().values(scope_id=other, archived=True))
    with pytest.raises(ValueError, match="Scope is unavailable"):
        await ScopedResourceBindingService(store.database).upsert_binding(
            provider=store.provider,
            scope_type=store.scope.scope_type,
            scope_id=store.scope.scope_id,
            resource_type="agent",
            resource_id=str(uuid.uuid4()),
            included_external_scope_ids=[other] if relation == "included" else [],
            excluded_external_scope_ids=[other] if relation == "excluded" else [],
        )
    async with store.sessions() as session:
        assert not await store.has_reference(session)


@pytest.mark.parametrize("kind", ["binding", "wiki-draft"])
async def test_unavailable_guard_cannot_allow_a_reference(
    store: _Store, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        store.guard,
        "validate_scope_writes_in_session",
        AsyncMock(side_effect=PluginProviderUnavailableError("provider offline")),
    )
    with pytest.raises(PluginProviderUnavailableError, match="provider offline"):
        await store.write(kind)
    async with store.sessions() as session:
        assert not await store.has_reference(session)


async def test_archived_owner_cannot_replace_an_existing_managed_wiki_page(store: _Store) -> None:
    await store.write("wiki-draft")
    async with store.sessions.begin() as archive:
        await archive.execute(store.state.update().values(archived=True))
    with pytest.raises(ValueError, match="Scope is unavailable"):
        await store.write("wiki-published")
    async with store.sessions() as observer:
        assert (
            await observer.scalar(sa.select(ManagedWikiPage.status).where(ManagedWikiPage.provider == store.provider))
            == "draft"
        )


async def test_batch_guard_receives_all_references_once(store: _Store) -> None:
    archived = ScopeRef(provider=store.provider, scope_type="node", scope_id=str(uuid.uuid4()))
    async with store.sessions.begin() as session:
        await session.execute(store.state.insert().values(scope_id=archived.scope_id, archived=True))
    async with store.sessions() as session:
        with pytest.raises(ValueError, match="Scope is unavailable"):
            await validate_scope_writes_in_session(
                session, (ScopeWriteRequest(scope=store.scope), ScopeWriteRequest(scope=archived)) * 32
            )
    assert store.guard.calls == 1
