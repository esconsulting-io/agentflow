"""Provider catalog reads reuse rows without carrying credentials into another request."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import LLMConfigurationModel
from agentflow_core.llm import model_dispatch, tenant_resolution
from agentflow_core.llm.tenant_default_models import TenantProviderConfigurationSnapshot
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_provider_snapshots_reuse_one_read_and_refresh_rotation(processing_tenant, monkeypatch):
    db = await get_database()
    tenant = get_current_tenant()
    service = TenantLLMService()
    monkeypatch.setattr(service, "_get_encryption", lambda: SimpleNamespace(decrypt=lambda value, **_kwargs: value))
    config_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(
            LLMConfigurationModel(
                uuid=config_id,
                provider="openai",
                encrypted_api_key="owned-key-one",
                key_source="tenant",
                created_by_user_id="owned",
                updated_by_user_id="owned",
                pricing_authorization="standard_list",
                allowed_models=[],
            )
        )
        await session.commit()
    statements, checkouts = [], []
    engine = db.engine.sync_engine

    def query(_connection, _cursor, statement, *_args):
        statements.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        snapshot = TenantProviderConfigurationSnapshot(tenant, tuple(await service.get_tenant_configurations(tenant)))
        first = await service.resolve_litellm_credentials(
            tenant, "openai/gpt-5.4-mini", credential_mode="byo", provider_snapshot=snapshot
        )
        second = await service.resolve_litellm_credentials(
            tenant, "openai/gpt-5.4-mini", credential_mode="byo", provider_snapshot=snapshot
        )
        missing = await service.get_tenant_bedrock_discovered_model_ids(tenant, provider_snapshot=snapshot)
        with pytest.raises(ValueError, match="Stored Bedrock credentials"):
            await service.discover_tenant_bedrock_models(tenant, refresh=True, provider_snapshot=snapshot)
        assert first.credential_version_id == second.credential_version_id and missing == frozenset()
        assert first.params == {"api_key": "owned-key-one"}
        assert len(statements) == 1 and len(checkouts) == 1 and engine.pool.checkedout() == 0
        with pytest.raises(RuntimeError, match="does not match the bound execution identity"):
            await model_dispatch._resolve_dispatch_credentials(
                "different-tenant", target_model="openai/gpt-5.4-mini", credential_mode="byo"
            )
        foreign_snapshot = TenantProviderConfigurationSnapshot("different-tenant", snapshot.configurations)
        with pytest.raises(ValueError, match="another tenant"):
            await service.resolve_litellm_credentials(
                tenant, "openai/gpt-5.4-mini", credential_mode="byo", provider_snapshot=foreign_snapshot
            )
        assert len(statements) == len(checkouts) == 1
        assert engine.pool.checkedout() == 0
        async with db.async_session_factory() as writer:
            await writer.execute(
                text("UPDATE llm_configurations SET encrypted_api_key='owned-key-two' WHERE uuid=:id"),
                {"id": config_id},
            )
            await writer.commit()
        next_snapshot = TenantProviderConfigurationSnapshot(
            tenant, tuple(await service.get_tenant_configurations(tenant))
        )
        rotated = await service.resolve_litellm_credentials(
            tenant, "openai/gpt-5.4-mini", credential_mode="byo", provider_snapshot=next_snapshot
        )
        assert rotated.params == {"api_key": "owned-key-two"}
        assert rotated.credential_version_id != first.credential_version_id
        async with db.async_session_factory() as writer:
            await writer.execute(
                text("UPDATE llm_configurations SET archived_at=now() WHERE uuid=:id"),
                {"id": config_id},
            )
            await writer.commit()
        disabled_snapshot = TenantProviderConfigurationSnapshot(
            tenant, tuple(await service.get_tenant_configurations(tenant))
        )
        with pytest.raises(RuntimeError, match="no key was found"):
            await service.resolve_litellm_credentials(
                tenant, "openai/gpt-5.4-mini", credential_mode="byo", provider_snapshot=disabled_snapshot
            )
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)


async def test_bedrock_target_access_evidence_reuses_the_provider_snapshot(processing_tenant, monkeypatch):
    """Cached Bedrock target evidence is scoped by credential version; the snapshot supplies that row."""
    import json
    import time

    from agentflow_core.llm import provider_model_access as access
    from agentflow_core.tenant_models import tenant_llm_service as llm_module

    db = await get_database()
    tenant = get_current_tenant()
    service = TenantLLMService()
    monkeypatch.setattr(service, "_get_encryption", lambda: SimpleNamespace(decrypt=lambda value, **_kwargs: value))
    monkeypatch.setattr(llm_module, "get_tenant_llm_service", lambda: service)
    monkeypatch.setattr(access._access_caches, "targets", type(access._access_caches.targets)())
    model_id = "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    async with db.async_session_factory() as session:
        session.add(
            LLMConfigurationModel(
                uuid=str(uuid4()),
                provider="bedrock",
                encrypted_api_key=json.dumps(
                    {"auth_mode": "api_key", "aws_region": "us-west-2", "api_key": "owned-bedrock-key"}
                ),
                key_source="tenant",
                created_by_user_id="owned",
                updated_by_user_id="owned",
                pricing_authorization="standard_list",
                allowed_models=[],
            )
        )
        await session.commit()
    snapshot = TenantProviderConfigurationSnapshot(tenant, tuple(await service.get_tenant_configurations(tenant)))
    resolved = await service.resolve_litellm_credentials(
        tenant, "bedrock/probe", credential_mode="byo", provider_snapshot=snapshot
    )
    now = time.monotonic()
    access.remember_target_model_access(
        tenant_id=tenant,
        provider="bedrock",
        credential_version_id=resolved.credential_version_id,
        credential_mode="byo",
        checked_model_ids={model_id},
        available_model_ids=set(),
        observed_at=now,
        expires_at=now + 300,
    )
    statements, checkouts = [], []
    engine = db.engine.sync_engine

    def query(_connection, _cursor, statement, *_args):
        statements.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        with_snapshot = await tenant_resolution.resolve_provider_model_access(
            tenant_id=tenant, model_ids=[model_id], credential_mode="byo", provider_snapshot=snapshot
        )
        assert with_snapshot[model_id].accessible is False
        assert statements == [] and checkouts == [] and engine.pool.checkedout() == 0
        without_snapshot = await tenant_resolution.resolve_provider_model_access(
            tenant_id=tenant, model_ids=[model_id], credential_mode="byo"
        )
        assert without_snapshot == with_snapshot
        assert len(statements) == 1 and len(checkouts) == 1 and engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
