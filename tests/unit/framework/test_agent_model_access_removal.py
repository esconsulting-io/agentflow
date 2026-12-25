"""Removing model access must preserve active agents' selected models."""

import contextlib
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa

from agentflow_core.database.migration_models import TenantConfigModel
from agentflow_core.tenant_models.model_settings import ModelAccessReferenced, _TenantModelPolicyState
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService

_RETIRED = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize("removal", ["model", "provider"])
@pytest.mark.parametrize("agent_count", [1, 50])
async def test_availability_removal_rejects_selected_models_without_writing(removal, agent_count):
    model = "openai/gpt-5.4"
    retained_model = "anthropic/claude-haiku-4-5-20251001"
    enabled_models = [retained_model, model] if removal == "provider" else [retained_model]
    service = TenantLLMService()
    # Execute the real ORM SELECT against a small relational fixture, including
    # the active filter; only the tenant policy lock/write boundary is stubbed.
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    agents = sa.Table(
        "agents",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("name", sa.String),
        sa.Column("llm_config", sa.JSON),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
    )
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            connection.execute(
                agents.insert(),
                [
                    {
                        "id": f"agent-{index:02}",
                        "name": f"Agent {index}",
                        "llm_config": {"model": model},
                        "archived_at": None,
                    }
                    for index in range(agent_count)
                ],
            )
            connection.execute(
                agents.insert(),
                [
                    {"id": "inactive", "name": "Inactive", "llm_config": {"model": model}, "archived_at": _RETIRED},
                    {
                        "id": "unaffected",
                        "name": "Unaffected",
                        "llm_config": {"model": "anthropic/claude-haiku-4-5-20251001"},
                        "archived_at": None,
                    },
                ],
            )
            session = MagicMock()

            async def execute(statement, *args):
                if isinstance(statement, sa.sql.Select) and TenantConfigModel.__table__ in statement.get_final_froms():
                    # No workspace default council model or default image model is removed by these writes.
                    return MagicMock(one=MagicMock(return_value=([], None, None)))
                if isinstance(statement, sa.sql.Select):
                    return connection.execute(statement, *args)
                return MagicMock()

            session.execute = AsyncMock(side_effect=execute)
            session.commit = AsyncMock()
            session.__aenter__ = AsyncMock(return_value=session)
            session.__aexit__ = AsyncMock(return_value=False)

            @contextlib.asynccontextmanager
            async def begin():
                # An owned write_scope transaction commits only when its block exits cleanly.
                yield
                await session.commit()

            session.begin = begin

            @contextlib.asynccontextmanager
            async def database_for_tenant(tenant_id):
                assert tenant_id == "tenant-a"
                yield SimpleNamespace(async_session_factory=lambda: session)

            service._database_for_tenant = database_for_tenant
            service._lock_model_policy_state_in_session = AsyncMock(
                return_value=_TenantModelPolicyState(
                    mode="platform",
                    disabled_providers=frozenset(),
                    enabled_models=frozenset({model, retained_model}),
                    disabled_models=frozenset(),
                )
            )
            with pytest.raises(ModelAccessReferenced) as caught:
                await service.set_model_availability(
                    "tenant-a",
                    disabled_providers=["openai"] if removal == "provider" else [],
                    enabled_models=enabled_models,
                    updated_by="admin",
                )

            assert caught.value.agent_ids == [f"agent-{index:02}" for index in range(agent_count)]
            assert caught.value.model_ids == [model]
            assert "Select a different model for these agents first." in str(caught.value)
            assert session.execute.await_count == 2
            session.commit.assert_not_awaited()

            # Once all references are inactive, removing access is permitted.
            connection.execute(agents.update().where(agents.c.id != "unaffected").values(archived_at=_RETIRED))
            await service.set_model_availability(
                "tenant-a",
                disabled_providers=["openai"] if removal == "provider" else [],
                enabled_models=enabled_models,
                updated_by="admin",
            )
            session.commit.assert_awaited_once()
    finally:
        engine.dispose()


@pytest.mark.parametrize("operation", ["replace_key", "update_models", "delete_key"])
async def test_byo_access_removal_keeps_referenced_configuration_intact(operation):
    model = "openai/gpt-5.4"
    retained_model = "openai/gpt-5.4-mini"
    service = TenantLLMService()
    config = SimpleNamespace(
        uuid="00000000-0000-4000-8000-000000000001",
        provider="openai",
        key_source="tenant",
        allowed_models=[model, retained_model],
        model_preferences=None,
        encrypted_api_key="encrypted",
        archived_at=None,
        updated_by_user_id="original-admin",
        pricing_authorization="standard_list",
    )
    config_result = MagicMock()
    config_result.scalar_one_or_none.return_value = config
    agent_result = MagicMock()
    agent_result.all.return_value = [("agent-a", "Support", {"model": model})]
    session = MagicMock()
    # No workspace default council model or default image model is removed by these writes.
    workspace_defaults_result = MagicMock(one=MagicMock(return_value=([], None, None)))
    session.execute = AsyncMock(side_effect=[config_result, agent_result, workspace_defaults_result])
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id):
        yield SimpleNamespace(async_session_factory=lambda: session)

    service._database_for_tenant = database_for_tenant
    service._lock_model_policy_state_in_session = AsyncMock(
        return_value=_TenantModelPolicyState(
            mode="byo",
            disabled_providers=frozenset(),
            enabled_models=frozenset({model, retained_model}),
            disabled_models=frozenset(),
        )
    )
    service._get_encryption = MagicMock(return_value=SimpleNamespace(encrypt=lambda _key, **_kwargs: "new-encrypted"))
    service._decrypt_tenant_api_key = MagicMock(return_value="key")
    service._register_byo_billing_scope = AsyncMock()
    service._validate_new_byo_model_pricing_for_scope = AsyncMock()

    with pytest.raises(ModelAccessReferenced) as caught:
        if operation == "delete_key":
            await service.delete_tenant_key("tenant-a", config.uuid, "admin")
        elif operation == "replace_key":
            await service.save_tenant_key("tenant-a", "openai", "new-key", "admin", allowed_models=[retained_model])
        else:
            await service.update_model_preferences("tenant-a", "openai", None, "admin", allowed_models=[retained_model])

    assert caught.value.agent_ids == ["agent-a"]
    assert caught.value.model_ids == [model]
    assert config.allowed_models == [model, retained_model]
    assert config.encrypted_api_key == "encrypted"
    assert config.updated_by_user_id == "original-admin"
    assert config.archived_at is None
    session.commit.assert_not_awaited()
