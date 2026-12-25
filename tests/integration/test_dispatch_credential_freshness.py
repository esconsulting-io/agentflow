"""A separately committed Admin write takes effect without local cache invalidation."""

from uuid import uuid4

import pytest
from sqlalchemy import delete, func, update

from agentflow_core.credential_binding import secret_associated_data
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import LLMConfigurationModel
from agentflow_core.llm import model_dispatch
from agentflow_core.tenant_models import tenant_llm_service
from agentflow_core.utils.encryption import EncryptionService

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_other_process_key_rotation_and_disable_reach_next_dispatch(monkeypatch, processing_tenant):
    tenant = processing_tenant
    service = tenant_llm_service.TenantLLMService()
    monkeypatch.setenv("ENCRYPTION_KEY", "31" * 32)
    service._encryption = EncryptionService()
    monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: service)
    ident = str(uuid4())
    async with tenant_context(tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            session.add(
                LLMConfigurationModel(
                    uuid=ident,
                    provider="openai",
                    key_source="tenant",
                    encrypted_api_key=service._encryption.encrypt(
                        "local-key-before", associated_data=secret_associated_data("llm_configuration", ident, "openai")
                    ),
                    created_by_user_id="local-test",
                    updated_by_user_id="local-test",
                    pricing_authorization="standard_list",
                )
            )
            await session.commit()
        try:
            kwargs = {"target_model": "openai/gpt-5.4", "credential_mode": "byo"}
            first = await model_dispatch._resolve_dispatch_credentials(tenant, **kwargs)
            # Separate transaction, no service save/invalidation call: another API process.
            async with db.async_session_factory() as writer:
                await writer.execute(
                    update(LLMConfigurationModel)
                    .where(LLMConfigurationModel.uuid == ident)
                    .values(
                        encrypted_api_key=service._encryption.encrypt(
                            "local-key-after",
                            associated_data=secret_associated_data("llm_configuration", ident, "openai"),
                        )
                    )
                )
                await writer.commit()
            second = await model_dispatch._resolve_dispatch_credentials(tenant, **kwargs)
            assert first.params["api_key"] == "local-key-before"
            assert second.params["api_key"] == "local-key-after"
            assert second.billing_scope_id == first.billing_scope_id
            assert second.credential_version_id != first.credential_version_id
            second.params["api_key"] = "mutated-caller-copy"
            assert (await model_dispatch._resolve_dispatch_credentials(tenant, **kwargs)).params[
                "api_key"
            ] == "local-key-after"
            async with db.async_session_factory() as writer:
                await writer.execute(
                    update(LLMConfigurationModel)
                    .where(LLMConfigurationModel.uuid == ident)
                    .values(archived_at=func.now())
                )
                await writer.commit()
            with pytest.raises(RuntimeError, match="no key was found"):
                await model_dispatch._resolve_dispatch_credentials(tenant, **kwargs)
        finally:
            async with db.async_session_factory() as session:
                await session.execute(delete(LLMConfigurationModel).where(LLMConfigurationModel.uuid == ident))
                await session.commit()
