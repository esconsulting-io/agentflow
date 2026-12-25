"""Real PostgreSQL policy transitions and selection/removal serialization."""

import asyncio
import contextlib
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentflow_core.agents import configuration_service as agent_configuration_service
from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.connection import require_current_tenant, tenant_context
from agentflow_core.database.migration_models import Agent, LLMConfigurationModel, TenantConfigModel
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.tenant_models import tenant_llm_service
from agentflow_core.tenant_models.model_settings import ModelAccessReferenced
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
from agentflow_core.tools.discovery import import_tool_modules

pytestmark = [pytest.mark.integration, pytest.mark.database]

SELECTED = "openai/gpt-5.4"
RETAINED = "openai/gpt-5.4-mini"


@pytest_asyncio.fixture
async def model_access_database(owned_database_url, monkeypatch):
    from tests.fixtures.tenant_model_policy import use_platform_provider_keys

    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY")
    # Configuration writes converge resource grants, so use the complete migrated schema.
    engine = create_async_engine(sa.engine.make_url(owned_database_url).set(drivername="postgresql+asyncpg"))
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        db = PostgreSQLSessionPool(DatabaseConfig(database_type="postgresql", connection_string=owned_database_url))
        db.async_session_factory = factory
        import_tool_modules()
        await create_tenant_tool_state().sync_system_tools_to_db(db)
        service = TenantLLMService()

        @contextlib.asynccontextmanager
        async def database_for_tenant(_tenant):
            yield db

        monkeypatch.setattr(service, "_database_for_tenant", database_for_tenant)
        monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: service)
        monkeypatch.setattr(agent_configuration_service, "get_database", AsyncMock(return_value=db))
        monkeypatch.setattr(
            service, "_get_encryption", lambda: SimpleNamespace(encrypt=lambda _key, **_kwargs: "encrypted")
        )
        monkeypatch.setattr(service, "_validate_new_byo_model_pricing_for_scope", AsyncMock())
        monkeypatch.setattr(service, "_validate_new_model_pricing", AsyncMock())
        monkeypatch.setattr(service, "_invalidate_tenant_caches", lambda _tenant: None)
        async with factory() as session:
            await service._lock_model_policy_state_in_session(session)
            await session.execute(
                sa.update(TenantConfigModel).values(
                    llm_enabled_models=[SELECTED, RETAINED],
                    # These tests remove model access; no default council model may block it.
                    default_council_models=[],
                )
            )
            await session.commit()
        async with tenant_context(sa.engine.make_url(owned_database_url).database):
            yield db, service, factory
    finally:
        await engine.dispose()


async def seed_agent(factory, *, model=SELECTED, active=True):
    agent_id = str(uuid.uuid4())
    async with factory() as session:
        session.add(
            Agent(
                id=agent_id,
                name=f"Model access {agent_id}",
                llm_config={"model": model},
                archived_at=None if active else datetime.now(UTC),
                is_system_agent=False,
            )
        )
        await session.commit()
    return agent_id


async def test_explicit_byo_activation_preserves_selected_model_and_saved_configuration(model_access_database):
    _db, service, factory = model_access_database
    tenant = require_current_tenant("Model access test requires its owned tenant")
    agent_id = await seed_agent(factory)
    saved = await service.save_tenant_key(
        tenant,
        "openai",
        "key",
        "admin",
        allowed_models=[RETAINED],
    )
    assert await service.get_llm_key_mode(tenant) == "platform"

    with pytest.raises(ModelAccessReferenced) as caught:
        await service.set_llm_key_mode(tenant, "byo", updated_by="admin")
    assert caught.value.agent_ids == [agent_id]
    assert caught.value.model_ids == [SELECTED]

    async with factory() as session:
        assert (await session.execute(sa.select(TenantConfigModel.llm_key_mode))).scalar_one() == "platform"
        config = (await session.scalars(sa.select(LLMConfigurationModel))).one()
        assert (config.uuid, config.encrypted_api_key, config.allowed_models) == (saved.uuid, "encrypted", [RETAINED])
        agent = await session.get(Agent, agent_id)
        assert agent.llm_config["model"] == SELECTED
        await session.execute(sa.update(Agent).where(Agent.id == agent_id).values(llm_config={"model": RETAINED}))
        await session.commit()

    await service.set_llm_key_mode(tenant, "byo", updated_by="admin")
    assert await service.get_llm_key_mode(tenant) == "byo"


async def wait_until_blocked(factory, blocker_pid, task):
    # PostgreSQL's wait graph establishes ordering; the timeout is only a hung-test watchdog.
    async with asyncio.timeout(10):
        while not task.done():
            async with factory() as observer:
                blocked = (
                    await observer.execute(
                        sa.text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))"
                        ),
                        {"pid": blocker_pid},
                    )
                ).scalar_one()
            if blocked:
                return
            await asyncio.sleep(0)
    pytest.fail(f"Concurrent operation completed without waiting for the policy transaction: {task.result()!r}")


@pytest.mark.parametrize("writer", ["update", "create", "reactivate"])
async def test_selection_winning_race_prevents_removal(model_access_database, writer):
    db, service, factory = model_access_database
    tenant = require_current_tenant("Model access test requires its owned tenant")
    agent_id = await seed_agent(
        factory, model=RETAINED if writer != "reactivate" else SELECTED, active=writer != "reactivate"
    )
    removal = None
    async with factory() as selection:
        blocker_pid = (await selection.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one()
        if writer == "create":
            agent_id = str(uuid.uuid4())
            await AgentCatalogStore(db).create_agent_in_session(
                selection,
                AgentConfig(
                    id=agent_id,
                    name=f"Created {agent_id}",
                    llm_config={"model": SELECTED},
                    is_system_agent=False,
                ),
            )
        else:
            await AgentCatalogStore(db).update_agent_configuration_in_session(
                selection,
                agent_id,
                {"is_active": True} if writer == "reactivate" else {"llm_config": {"model": SELECTED}},
            )
        try:
            removal = asyncio.create_task(
                service.set_model_availability(
                    tenant,
                    disabled_providers=[],
                    enabled_models=[RETAINED],
                    updated_by="admin",
                )
            )
            await wait_until_blocked(factory, blocker_pid, removal)
            await selection.commit()
            with pytest.raises(ModelAccessReferenced) as caught:
                await removal
            assert caught.value.agent_ids == [agent_id]
        finally:
            if removal is not None and not removal.done():
                removal.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await removal
    async with factory() as session:
        assert SELECTED in (await session.execute(sa.select(TenantConfigModel.llm_enabled_models))).scalar_one()


@pytest.mark.parametrize("writer", ["update", "create", "reactivate"])
async def test_removal_winning_race_rejects_unavailable_selection(model_access_database, monkeypatch, writer):
    db, service, factory = model_access_database
    tenant = require_current_tenant("Model access test requires its owned tenant")
    agent_id = await seed_agent(
        factory, model=RETAINED if writer != "reactivate" else SELECTED, active=writer != "reactivate"
    )
    before_commit = asyncio.Future()
    release_commit = asyncio.Event()

    @contextlib.asynccontextmanager
    async def held_removal_session():
        async with factory() as session:
            begin = session.begin

            # The removal owns its transaction through write_scope, which commits when session.begin() exits
            # cleanly; pause there, after every statement and before the commit releases the policy lock.
            @contextlib.asynccontextmanager
            async def held_begin():
                async with begin():
                    yield
                    before_commit.set_result((await session.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one())
                    await release_commit.wait()

            session.begin = held_begin
            yield session

    async def write_selection():
        if writer == "create":
            return await AgentCatalogStore(db).create_agent(
                AgentConfig(
                    id=str(uuid.uuid4()),
                    name=f"Created {uuid.uuid4()}",
                    llm_config={"model": SELECTED},
                    is_system_agent=False,
                )
            )
        if writer == "update":
            return await agent_configuration_service.AgentConfigurationService.update_agent(
                agent_id, {"llm_config": {"model": SELECTED}}
            )
        return await AgentCatalogStore(db).update_agent(
            agent_id, {"is_active": True} if writer == "reactivate" else {"llm_config": {"model": SELECTED}}
        )

    # Only the removal transaction pauses at commit; the competing writer uses the ordinary factory.
    @contextlib.asynccontextmanager
    async def removal_database(_tenant):
        yield SimpleNamespace(async_session_factory=held_removal_session)

    monkeypatch.setattr(service, "_database_for_tenant", removal_database)
    removal = asyncio.create_task(
        service.set_model_availability(
            tenant,
            disabled_providers=[],
            enabled_models=[RETAINED],
            updated_by="admin",
        )
    )
    selection = None
    try:
        blocker_pid = await asyncio.wait_for(before_commit, 10)
        selection = asyncio.create_task(write_selection())
        await wait_until_blocked(factory, blocker_pid, selection)
        release_commit.set()
        await removal
        with pytest.raises(ValueError, match="not available"):
            await selection
    finally:
        release_commit.set()
        for task in (removal, selection):
            if task is not None:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError, ValueError):
                    await task
    async with factory() as session:
        assert (await session.execute(sa.select(TenantConfigModel.llm_enabled_models))).scalar_one() == [RETAINED]
        agent = await session.get(Agent, agent_id)
        assert (agent.llm_config["model"], agent.is_live) == (
            (SELECTED, False) if writer == "reactivate" else (RETAINED, True)
        )


async def test_system_bootstrap_defaults_retain_runtime_fallback(model_access_database):
    db, service, factory = model_access_database
    tenant = require_current_tenant("Model access test requires its owned tenant")
    async with factory() as session:
        await session.execute(sa.update(TenantConfigModel).values(llm_enabled_models=[RETAINED]))
        await session.commit()
    agent_id = str(uuid.uuid4())
    # Production bootstrap is the sole upsert caller. Its code-owned default is
    # not an admin selection and must be seedable on restricted installations.
    for _ in range(2):
        await AgentDefinitionStore(db).upsert_agent(
            {
                "agent_id": agent_id,
                "name": f"System default {agent_id}",
                "is_system_agent": True,
                "llm_config": {"model": SELECTED},
            }
        )
    agent = await AgentDefinitionStore(db).get_agent(agent_id)
    assert agent.llm_config["model"] == SELECTED
    resolved = await service.resolve_model(
        tenant,
        agent.llm_config["model"],
        allow_fallback=True,
    )
    assert resolved.model == RETAINED
    # An admin's explicit edit on that same system agent still cannot select a
    # different unavailable model; this is a bootstrap-only default contract.
    with pytest.raises(ValueError, match="not available"):
        await AgentCatalogStore(db).update_agent(agent_id, {"llm_config": {"model": "openai/gpt-5.4-nano"}})
