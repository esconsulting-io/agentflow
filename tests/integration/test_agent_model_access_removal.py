"""Real PostgreSQL policy transitions and selection/removal serialization."""

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.database.base import DatabaseConfig
from framework.database.migration_models import Agent, Base, LLMConfigurationModel, TenantConfigModel
from framework.database.postgresql import PostgreSQLDatabase
from framework.models.agent_models import AgentConfig
from framework.services import subagent_service, tenant_llm_service
from framework.services.tenant_llm_service import ModelAccessReferenced, TenantLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

SELECTED = "openai/gpt-5.4"
RETAINED = "openai/gpt-5.4-mini"


@pytest_asyncio.fixture
async def model_access_database(requires_database, monkeypatch):
    # Own all state in a disposable schema; never mutate the configured tenant.
    schema = f"model_access_{uuid.uuid4().hex}"
    admin_engine = create_async_engine(requires_database)
    async with admin_engine.begin() as connection:
        await connection.execute(sa.schema.CreateSchema(schema))
    engine = create_async_engine(requires_database, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync, tables=[Agent.__table__, TenantConfigModel.__table__, LLMConfigurationModel.__table__]
                )
            )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        db = PostgreSQLDatabase(DatabaseConfig(database_type="postgresql", connection_string=requires_database))
        db.install_session_factory(factory)
        service = TenantLLMService()

        @contextlib.asynccontextmanager
        async def database_for_tenant(_tenant):
            yield db

        monkeypatch.setattr(service, "_database_for_tenant", database_for_tenant)
        monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: service)
        monkeypatch.setattr(subagent_service, "get_database", AsyncMock(return_value=db))
        monkeypatch.setattr(service, "_get_encryption", lambda: SimpleNamespace(encrypt=lambda _key: "encrypted"))
        monkeypatch.setattr(service, "_validate_new_byo_model_pricing_for_scope", AsyncMock())
        monkeypatch.setattr(service, "_validate_new_model_pricing", AsyncMock())
        monkeypatch.setattr(service, "_invalidate_tenant_caches", lambda _tenant: None)
        async with factory() as session:
            await service._lock_model_policy_state_in_session(session)
            await session.execute(sa.update(TenantConfigModel).values(llm_enabled_models=[SELECTED, RETAINED]))
            await session.commit()
        yield db, service, factory
    finally:
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(sa.schema.DropSchema(schema, cascade=True))
        await admin_engine.dispose()


async def seed_agent(factory, *, model=SELECTED, active=True):
    agent_id = str(uuid.uuid4())
    async with factory() as session:
        session.add(
            Agent(
                id=agent_id,
                name=f"Model access {agent_id}",
                llm_config={"model": model},
                is_active=active,
                is_system_agent=False,
            )
        )
        await session.commit()
    return agent_id


@pytest.mark.parametrize("operation", ["save_key", "set_mode"])
async def test_byo_transition_preserves_selected_model_and_original_configuration(model_access_database, operation):
    _db, service, factory = model_access_database
    agent_id = await seed_agent(factory)
    config_id = str(uuid.uuid4())
    if operation == "set_mode":
        async with factory() as session:
            session.add(
                LLMConfigurationModel(
                    uuid=config_id,
                    provider="openai",
                    key_source="tenant",
                    encrypted_api_key="original",
                    allowed_models=[RETAINED],
                    is_active=True,
                    created_by_user_id="admin",
                    updated_by_user_id="admin",
                )
            )
            await session.commit()
    with pytest.raises(ModelAccessReferenced) as caught:
        if operation == "save_key":
            await service.save_tenant_key("owned-test", "openai", "key", "admin", allowed_models=[RETAINED])
        else:
            await service.set_llm_key_mode("owned-test", "byo", updated_by="admin")
    assert caught.value.agent_ids == [agent_id]
    assert caught.value.model_ids == [SELECTED]
    async with factory() as session:
        assert (await session.execute(sa.select(TenantConfigModel.llm_key_mode))).scalar_one() == "platform"
        configs = (await session.execute(sa.select(LLMConfigurationModel))).scalars().all()
        assert [(config.uuid, config.encrypted_api_key) for config in configs] == (
            [(config_id, "original")] if operation == "set_mode" else []
        )
        await session.execute(sa.update(Agent).where(Agent.id == agent_id).values(llm_config={"model": RETAINED}))
        await session.commit()
    # The transition succeeds once the reference has actually been changed.
    if operation == "save_key":
        await service.save_tenant_key("owned-test", "openai", "key", "admin", allowed_models=[RETAINED])
    else:
        await service.set_llm_key_mode("owned-test", "byo", updated_by="admin")
    async with factory() as session:
        assert (await session.execute(sa.select(TenantConfigModel.llm_key_mode))).scalar_one() == "byo"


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
    agent_id = await seed_agent(
        factory, model=RETAINED if writer != "reactivate" else SELECTED, active=writer != "reactivate"
    )
    removal = None
    async with factory() as selection:
        blocker_pid = (await selection.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one()
        if writer == "create":
            agent_id = str(uuid.uuid4())
            await db.create_agent_in_session(
                selection,
                AgentConfig(
                    id=agent_id,
                    name=f"Created {agent_id}",
                    llm_config={"model": SELECTED},
                    is_system_agent=False,
                ),
            )
        else:
            await db.update_agent_configuration_in_session(
                selection,
                agent_id,
                {"is_active": True} if writer == "reactivate" else {"llm_config": {"model": SELECTED}},
            )
        try:
            removal = asyncio.create_task(
                service.set_model_availability(
                    "owned-test",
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
    agent_id = await seed_agent(
        factory, model=RETAINED if writer != "reactivate" else SELECTED, active=writer != "reactivate"
    )
    before_commit = asyncio.Future()
    release_commit = asyncio.Event()

    @contextlib.asynccontextmanager
    async def held_removal_session():
        async with factory() as session:
            commit = session.commit

            async def hold_commit():
                before_commit.set_result((await session.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one())
                await release_commit.wait()
                await commit()

            session.commit = hold_commit
            yield session

    async def write_selection():
        if writer == "create":
            return await db.create_agent(
                AgentConfig(
                    id=str(uuid.uuid4()),
                    name=f"Created {uuid.uuid4()}",
                    llm_config={"model": SELECTED},
                    is_system_agent=False,
                )
            )
        if writer == "update":
            return await subagent_service.SubAgentService.update_sub_agent(
                agent_id, {"llm_config": {"model": SELECTED}}
            )
        return await db.update_agent(
            agent_id, {"is_active": True} if writer == "reactivate" else {"llm_config": {"model": SELECTED}}
        )

    # Only the removal transaction pauses at commit; the competing writer uses the ordinary factory.
    @contextlib.asynccontextmanager
    async def removal_database(_tenant):
        yield SimpleNamespace(async_session_factory=held_removal_session)

    monkeypatch.setattr(service, "_database_for_tenant", removal_database)
    removal = asyncio.create_task(
        service.set_model_availability(
            "owned-test",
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
        assert (agent.llm_config["model"], agent.is_active) == (
            (SELECTED, False) if writer == "reactivate" else (RETAINED, True)
        )


async def test_system_bootstrap_defaults_retain_runtime_fallback(model_access_database):
    db, service, factory = model_access_database
    async with factory() as session:
        await session.execute(sa.update(TenantConfigModel).values(llm_enabled_models=[RETAINED]))
        await session.commit()
    agent_id = str(uuid.uuid4())
    # Production bootstrap is the sole upsert caller. Its code-owned default is
    # not an admin selection and must be seedable on restricted installations.
    for _ in range(2):
        await db.upsert_agent(
            {
                "agent_id": agent_id,
                "name": f"System default {agent_id}",
                "is_system_agent": True,
                "llm_config": {"model": SELECTED},
            }
        )
    agent = await db.get_agent(agent_id)
    assert agent.llm_config["model"] == SELECTED
    resolved = await service._resolve_policy_model("owned-test", agent.llm_config["model"], allow_fallback=True)
    assert resolved.model == RETAINED
    # An admin's explicit edit on that same system agent still cannot select a
    # different unavailable model; this is a bootstrap-only default contract.
    with pytest.raises(ValueError, match="not available"):
        await db.update_agent(agent_id, {"llm_config": {"model": "openai/gpt-5.4-nano"}})
