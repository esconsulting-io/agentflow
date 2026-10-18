"""Regression: targeted discovery must not deny unrelated chat/helper models."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from botocore.exceptions import ClientError
import pytest

from framework.llm import provider_model_access as access
from framework.services.bedrock_llm import BedrockDiscoveredModel
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials, TenantLLMService, TenantModelPolicyError

SONNET = "bedrock/us.anthropic.claude-sonnet-4-6"
HAIKU = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"


@pytest.mark.parametrize("error_code", ["AccessDeniedException", "ThrottlingException"])
def test_titan_discovery_preserves_other_models_when_foundation_access_is_denied(error_code):
    from framework.services.bedrock_llm import BedrockCredentialPayload, BedrockModelDiscovery

    chat = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
    titan = "bedrock/amazon.titan-embed-text-v2:0"
    client = MagicMock()

    def availability(*, modelId):
        if modelId == chat.removeprefix("bedrock/"):
            return {
                "authorizationStatus": "AUTHORIZED",
                "entitlementAvailability": "AVAILABLE",
                "regionAvailability": "AVAILABLE",
                "agreementAvailability": {"status": "AVAILABLE"},
            }
        raise ClientError(
            {"Error": {"Code": error_code, "Message": "Target unavailable"}}, "GetFoundationModelAvailability"
        )

    client.get_foundation_model_availability.side_effect = availability
    with patch("framework.services.bedrock_llm.boto3.client", return_value=client):
        discovery = BedrockModelDiscovery()
        credentials = BedrockCredentialPayload(auth_mode="aws", aws_region="us-west-2")
        if error_code == "AccessDeniedException":
            assert [
                model.id for model in discovery._discover_bedrock_model_targets_sync(credentials, [chat, titan])
            ] == [chat]
        else:
            with pytest.raises(ValueError, match="Bedrock model availability"):
                discovery._discover_bedrock_model_targets_sync(credentials, [chat, titan])
    if error_code == "AccessDeniedException":
        assert {call.kwargs["modelId"] for call in client.get_foundation_model_availability.call_args_list} == {
            chat.removeprefix("bedrock/"),
            titan.removeprefix("bedrock/"),
        }
        assert client.get_foundation_model_availability.call_count == 2


@pytest.fixture(autouse=True)
def clear_access_evidence():
    access._target_model_access_cache.clear()
    access._provider_model_access_cache.clear()
    yield
    access._target_model_access_cache.clear()
    access._provider_model_access_cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [(SONNET, HAIKU), (HAIKU, SONNET)])
async def test_targeted_discovery_preserves_other_model_dispatch(first: str, second: str) -> None:
    service = TenantLLMService()
    credentials = ResolvedLiteLLMCredentials(
        params={"aws_region_name": "us-west-2", "api_key": "test-key"},
        billing_scope_id="test-scope",
        credential_version_id="test-version",
        billing_scope_kind="platform",
    )

    async def discover(_credentials, *, target_model_ids):
        return [BedrockDiscoveredModel(id=model) for model in target_model_ids]

    access._provider_model_access_cache.clear()
    with (
        patch.object(service._bedrock_discovery, "discover_from_payload", side_effect=discover),
        patch.object(service, "resolve_litellm_credentials", AsyncMock(return_value=credentials)),
        patch.object(access, "resolve_tenant_litellm_credentials", AsyncMock(return_value=credentials)),
    ):
        await service.get_bedrock_accessible_model_ids("tenant", model_ids=[first], credential_mode="platform")
        # Same gate used by resolve_model and resolve_helper_model. The other model
        # has not been checked, so its absence must not become a policy rejection.
        await service._require_provider_model_entitlement("tenant", second, credential_mode="platform")
        await service.get_bedrock_accessible_model_ids("tenant", model_ids=[second], credential_mode="platform")
        await service._require_provider_model_entitlement("tenant", first, credential_mode="platform")


@pytest.mark.asyncio
async def test_target_evidence_denial_expiry_rotation_and_late_results(monkeypatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(access.time, "monotonic", lambda: clock[0])
    credentials = ResolvedLiteLLMCredentials(params={}, credential_version_id="v1")
    scope = {"tenant_id": "tenant", "provider": "bedrock", "credential_version_id": "v1", "credential_mode": "platform"}
    access.remember_target_model_access(
        **scope, checked_model_ids={SONNET}, available_model_ids=set(), observed_at=100, expires_at=130
    )
    access.remember_target_model_access(
        **scope, checked_model_ids={HAIKU}, available_model_ids={HAIKU}, observed_at=110, expires_at=140
    )
    with patch.object(access, "resolve_tenant_litellm_credentials", AsyncMock(return_value=credentials)) as resolve:

        async def read(tenant="tenant", mode="platform"):
            return await access.resolve_provider_model_access(
                tenant_id=tenant, model_ids=[SONNET, HAIKU], credential_mode=mode, cached_only=True
            )

        assert {k: v.accessible for k, v in (await read()).items()} == {SONNET: False, HAIKU: True}
        with pytest.raises(TenantModelPolicyError):
            await TenantLLMService._require_provider_model_entitlement("tenant", SONNET, credential_mode="platform")
        assert all(v.accessible is None for v in (await read("other")).values())
        assert all(v.accessible is None for v in (await read(mode="byo")).values())
        resolve.return_value = ResolvedLiteLLMCredentials(params={}, credential_version_id="v2")
        assert all(v.accessible is None for v in (await read()).values())
        resolve.return_value = credentials
        # New evidence replaces an explicit denial. A late older result must not restore it.
        access.remember_target_model_access(
            **scope, checked_model_ids={SONNET}, available_model_ids={SONNET}, observed_at=120, expires_at=150
        )
        access.remember_target_model_access(
            **scope, checked_model_ids={SONNET}, available_model_ids=set(), observed_at=105, expires_at=135
        )
        assert (await read())[SONNET].accessible is True
        clock[0] = 141
        assert {k: v.accessible for k, v in (await read()).items()} == {SONNET: True, HAIKU: None}
        clock[0] = 151
        assert all(v.accessible is None for v in (await read()).values())


@pytest.mark.asyncio
async def test_bedrock_cached_discovery_does_not_renew_evidence_and_coalesces_callers(monkeypatch) -> None:
    from framework.services.bedrock_llm import BedrockCredentialPayload, BedrockModelDiscovery

    clock = [100.0]
    monkeypatch.setattr(access.time, "monotonic", lambda: clock[0])
    discovery = BedrockModelDiscovery()
    credentials = BedrockCredentialPayload(auth_mode="api_key", aws_region="us-west-2", api_key="test")
    entered, release = asyncio.Event(), asyncio.Event()

    async def probe(*_args, **_kwargs):
        entered.set()
        await release.wait()
        return [BedrockDiscoveredModel(id=SONNET)]

    with patch.object(discovery, "discover_from_payload", side_effect=probe) as remote:
        first = asyncio.create_task(discovery.discover_evidence("tenant:v1", credentials, target_model_ids=[SONNET]))
        await entered.wait()
        second = asyncio.create_task(discovery.discover_evidence("tenant:v1", credentials, target_model_ids=[SONNET]))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        evidence = await second
        assert remote.await_count == 1
        clock[0] = 200
        cached = await discovery.discover_evidence("tenant:v1", credentials, target_model_ids=[SONNET])
        assert (cached.observed_at, cached.expires_at) == (100, 400)
        assert remote.await_count == 1
        clock[0] = 401
        refreshed = await discovery.discover_evidence("tenant:v1", credentials, target_model_ids=[SONNET])
        assert refreshed.observed_at == 401
        assert remote.await_count == 2
        assert evidence.models == refreshed.models


@pytest.mark.asyncio
async def test_discovery_failure_does_not_cache_denial_and_can_retry() -> None:
    from framework.services.bedrock_llm import BedrockCredentialPayload, BedrockModelDiscovery

    discovery = BedrockModelDiscovery()
    credentials = BedrockCredentialPayload(auth_mode="api_key", aws_region="us-west-2", api_key="test")
    with patch.object(
        discovery,
        "discover_from_payload",
        side_effect=[RuntimeError("provider unavailable"), [BedrockDiscoveredModel(id=HAIKU)]],
    ) as remote:
        with pytest.raises(RuntimeError, match="provider unavailable"):
            await discovery.discover_evidence("tenant:v1", credentials, target_model_ids=[HAIKU])
        recovered = await discovery.discover_evidence("tenant:v1", credentials, target_model_ids=[HAIKU])
        assert [model.id for model in recovered.models] == [HAIKU]
        assert remote.await_count == 2
