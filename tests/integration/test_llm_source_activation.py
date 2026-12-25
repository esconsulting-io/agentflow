"""Provider configuration persists independently from the tenant's active source."""

from __future__ import annotations

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import LLMConfigurationModel, TenantConfigModel
from agentflow_core.llm.providers.bedrock_access import BedrockDiscoveredModel
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
from agentflow_core.utils.encryption import EncryptionService
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

CHAT = "openai/gpt-5.4"
OTHER_CHAT = "openai/gpt-5.4-mini"
EMBEDDING = "openai/text-embedding-3-small"


async def test_provider_mutations_require_explicit_source_activation(processing_tenant, monkeypatch):
    """Real committed writes stay Platform until mode activation, with BYO rollback intact."""
    tenant = processing_tenant
    actor = RealTestDataFactory.create_unique_id("source-activation")
    monkeypatch.setenv("ENCRYPTION_KEY", "ab" * 32)
    service = TenantLLMService()
    service._encryption = EncryptionService()
    database = await get_database()

    async with database.async_session_factory() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(LLMConfigurationModel)) == 0
        baseline = (await session.scalars(sa.select(TenantConfigModel))).one_or_none()
        previous = (
            {column.key: deepcopy(getattr(baseline, column.key)) for column in TenantConfigModel.__table__.columns}
            if baseline is not None
            else None
        )

    try:
        await service.set_llm_key_mode(tenant, "platform", updated_by=actor)
        async with database.async_session_factory() as session:
            await session.execute(
                sa.update(TenantConfigModel).values(
                    llm_enabled_models=[CHAT, OTHER_CHAT],
                    llm_disabled_models=[],
                    llm_disabled_providers=[],
                    llm_enabled_embedding_models=[EMBEDDING],
                )
            )
            await session.commit()

        with pytest.raises(ValueError, match="^Save at least one tenant LLM provider key before enabling BYO mode.$"):
            await service.set_llm_key_mode(tenant, "byo", updated_by=actor)
        assert await service.get_llm_key_mode(tenant) == "platform"

        created = await service.save_tenant_key(tenant, "openai", "owned-source-key-K001", actor, allowed_models=[CHAT])
        assert await service.get_llm_key_mode(tenant) == "platform"
        saved = {config.provider: config for config in await service.get_tenant_configurations(tenant)}
        assert saved["openai"].uuid == created.uuid
        assert saved["openai"].allowed_models == [CHAT]
        assert saved["openai"].key_last_four == "K001"

        await service.save_tenant_key(tenant, "openai", "owned-source-key-K002", actor, allowed_models=[CHAT])
        assert await service.get_llm_key_mode(tenant) == "platform"
        saved = {config.provider: config for config in await service.get_tenant_configurations(tenant)}
        assert saved["openai"].key_last_four == "K002"

        monkeypatch.setattr(
            service._bedrock_discovery,
            "discover_from_payload",
            AsyncMock(return_value=[BedrockDiscoveredModel(id="bedrock/anthropic.claude-sonnet-5-5")]),
        )
        bedrock_test_key = RealTestDataFactory.create_unique_id("bedrock-fixture")
        await service.save_bedrock_credentials(
            tenant,
            auth_mode="api_key",
            aws_region="us-east-1",
            api_key=bedrock_test_key,
            user_id=actor,
            allowed_models=[],
        )
        assert await service.get_llm_key_mode(tenant) == "platform"
        saved = {config.provider: config for config in await service.get_tenant_configurations(tenant)}
        assert saved["bedrock"].key_last_four == bedrock_test_key[-4:]

        await service.update_model_preferences(tenant, "openai", None, actor, allowed_models=[CHAT, OTHER_CHAT])
        assert await service.get_llm_key_mode(tenant) == "platform"
        saved = {config.provider: config for config in await service.get_tenant_configurations(tenant)}
        assert saved["openai"].allowed_models == [CHAT, OTHER_CHAT]

        await service.set_llm_key_mode(tenant, "byo", updated_by=actor)
        assert await service.get_llm_key_mode(tenant) == "byo"
        with pytest.raises(
            ValueError, match="^BYO mode requires at least one chat model in the tenant model allowlist.$"
        ):
            await service.update_model_preferences(tenant, "openai", None, actor, allowed_models=[])
        saved = {config.provider: config for config in await service.get_tenant_configurations(tenant)}
        assert saved["openai"].allowed_models == [CHAT, OTHER_CHAT]
        assert await service.get_llm_key_mode(tenant) == "byo"

        await service.save_tenant_key(tenant, "openai", "owned-source-key-K003", actor, allowed_models=[CHAT])
        saved = {config.provider: config for config in await service.get_tenant_configurations(tenant)}
        assert saved["openai"].key_last_four == "K003"
        assert await service.get_llm_key_mode(tenant) == "byo"
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                sa.delete(LLMConfigurationModel).where(LLMConfigurationModel.created_by_user_id == actor)
            )
            if previous is None:
                await session.execute(sa.delete(TenantConfigModel))
            else:
                await session.execute(
                    sa.update(TenantConfigModel).where(TenantConfigModel.id == previous["id"]).values(**previous)
                )
            await session.commit()
