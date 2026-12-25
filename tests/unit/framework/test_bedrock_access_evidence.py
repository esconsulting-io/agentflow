"""Regression: targeted discovery must not deny unrelated chat/helper models."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from botocore.exceptions import ClientError
import pytest

from agentflow_core.llm import provider_model_access as access, tenant_resolution
from agentflow_core.llm.providers.bedrock_access import BedrockDiscoveredModel
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService

SONNET = "bedrock/us.anthropic.claude-sonnet-4-6"
HAIKU = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"


_UNAVAILABLE_TARGET_ERROR_CODES = {"AccessDeniedException", "ResourceNotFoundException", "ValidationException"}


@pytest.mark.parametrize(
    "error_code",
    [
        "AccessDeniedException",
        "ResourceNotFoundException",
        "ValidationException",
        "ThrottlingException",
        "InternalServerException",
    ],
)
def test_titan_discovery_preserves_other_models_when_foundation_access_is_denied(error_code):
    from agentflow_core.llm.providers.bedrock_access import BedrockCredentialPayload, BedrockModelDiscovery

    chat = "bedrock/anthropic.claude-sonnet-5-5"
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
    with patch("boto3.client", return_value=client):
        discovery = BedrockModelDiscovery()
        credentials = BedrockCredentialPayload(auth_mode="aws", aws_region="us-west-2")
        if error_code in _UNAVAILABLE_TARGET_ERROR_CODES:
            assert [
                model.id for model in discovery._discover_bedrock_model_targets_sync(credentials, [chat, titan])
            ] == [chat]
        else:
            with pytest.raises(ValueError, match="Bedrock model availability"):
                discovery._discover_bedrock_model_targets_sync(credentials, [chat, titan])
        client.close.assert_called_once()
    if error_code in _UNAVAILABLE_TARGET_ERROR_CODES:
        assert {call.kwargs["modelId"] for call in client.get_foundation_model_availability.call_args_list} == {
            chat.removeprefix("bedrock/"),
            titan.removeprefix("bedrock/"),
        }
        assert client.get_foundation_model_availability.call_count == 2


@pytest.fixture(autouse=True)
def clear_access_evidence():
    access._access_caches.targets.clear()
    access._access_caches.probes.clear()
    yield
    access._access_caches.targets.clear()
    access._access_caches.probes.clear()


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

    access._access_caches.probes.clear()
    with (
        patch.object(service._bedrock_discovery, "discover_from_payload", side_effect=discover),
        patch.object(service, "resolve_litellm_credentials", AsyncMock(return_value=credentials)),
        patch.object(tenant_resolution, "resolve_tenant_litellm_credentials", AsyncMock(return_value=credentials)),
    ):
        await service.get_bedrock_accessible_model_ids("tenant", model_ids=[first], credential_mode="platform")
        # Same gate used by resolve_model and resolve_helper_model. The other model
        # has not been checked, so its absence must not become a policy rejection.
        await service._require_provider_model_entitlement("tenant", second, credential_mode="platform")
        await service.get_bedrock_accessible_model_ids("tenant", model_ids=[second], credential_mode="platform")
        await service._require_provider_model_entitlement("tenant", first, credential_mode="platform")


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
    with patch.object(
        tenant_resolution, "resolve_tenant_litellm_credentials", AsyncMock(return_value=credentials)
    ) as resolve:

        async def read(tenant="tenant", mode="platform"):
            return await tenant_resolution.resolve_provider_model_access(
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


async def test_bedrock_cached_discovery_does_not_renew_evidence_and_coalesces_callers(monkeypatch) -> None:
    from agentflow_core.llm.providers.bedrock_access import BedrockCredentialPayload, BedrockModelDiscovery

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


async def test_discovery_failure_does_not_cache_denial_and_can_retry() -> None:
    from agentflow_core.llm.providers.bedrock_access import BedrockCredentialPayload, BedrockModelDiscovery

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


async def test_unknown_foundation_target_is_cached_as_unavailable_without_repeat_aws_calls(monkeypatch) -> None:
    import boto3
    from botocore.stub import Stubber

    from agentflow_core.llm.providers.bedrock_access import BedrockCredentialPayload, BedrockModelDiscovery

    available = "bedrock/anthropic.claude-sonnet-5-5"
    unknown_in_region = "bedrock/amazon.titan-embed-text-v2:0"
    client = boto3.client(
        "bedrock",
        region_name="us-west-2",
        aws_access_key_id="AKIATESTSTUB",
        aws_secret_access_key="test-secret",
    )
    stubber = Stubber(client)
    stubber.add_client_error(
        "get_foundation_model_availability",
        service_error_code="ResourceNotFoundException",
        http_status_code=404,
        expected_params={"modelId": unknown_in_region.removeprefix("bedrock/")},
    )
    stubber.add_response(
        "get_foundation_model_availability",
        {
            "modelId": available.removeprefix("bedrock/"),
            "agreementAvailability": {"status": "AVAILABLE"},
            "authorizationStatus": "AUTHORIZED",
            "entitlementAvailability": "AVAILABLE",
            "regionAvailability": "AVAILABLE",
        },
        expected_params={"modelId": available.removeprefix("bedrock/")},
    )
    clients_created = 0

    def create_client(*_args, **_kwargs):
        nonlocal clients_created
        clients_created += 1
        return client

    monkeypatch.setattr("boto3.client", create_client)
    # Stubber serves responses in order, so check the targets one at a time.
    monkeypatch.setattr("agentflow_core.llm.providers.bedrock_access.BEDROCK_FOUNDATION_ACCESS_CONCURRENCY", 1)
    discovery = BedrockModelDiscovery()
    credentials = BedrockCredentialPayload(
        auth_mode="aws_credentials",
        aws_region="us-west-2",
        aws_access_key_id="AKIATESTSTUB",
        aws_secret_access_key="test-secret",
    )
    targets = [unknown_in_region, available]

    with stubber:
        first = await discovery.discover_evidence("tenant:v1", credentials, target_model_ids=targets)
        stubber.assert_no_pending_responses()
        second = await discovery.discover_evidence("tenant:v1", credentials, target_model_ids=targets)

    assert [model.id for model in first.models] == [available]
    assert second == first
    assert clients_created == 1


async def test_profile_inventory_reuses_different_targets_without_renewing_or_crossing_scope(monkeypatch):
    from agentflow_core.llm.providers.bedrock_access import BedrockCredentialPayload, BedrockModelDiscovery

    clock = [100.0]
    monkeypatch.setattr(access.time, "monotonic", lambda: clock[0])
    client = MagicMock()
    # Treat both inference profiles as catalogued models; nothing else is supported.
    monkeypatch.setattr(
        "agentflow_core.llm.providers.bedrock_access.get_model_spec",
        lambda model: SimpleNamespace(id=model) if model in {SONNET, HAIKU} else None,
    )
    client.list_inference_profiles.return_value = {
        "inferenceProfileSummaries": [
            {"inferenceProfileId": model.removeprefix("bedrock/"), "status": "ACTIVE"} for model in (SONNET, HAIKU)
        ]
    }
    monkeypatch.setattr("boto3.client", lambda *_a, **_k: client)
    discovery = BedrockModelDiscovery()
    credentials = BedrockCredentialPayload(
        auth_mode="aws_credentials",
        aws_region="us-west-2",
        aws_access_key_id="key",
        aws_secret_access_key="secret",
        aws_session_token="token",
    )

    async def read(model, *, owner="tenant:v1:platform", payload=credentials, refresh=False):
        return await discovery.discover_evidence(owner, payload, target_model_ids=[model], refresh=refresh)

    sonnet, haiku = await asyncio.gather(read(SONNET), read(HAIKU))
    assert sonnet.models == (BedrockDiscoveredModel(SONNET),)
    assert haiku.models == (BedrockDiscoveredModel(HAIKU),)
    assert client.list_inference_profiles.call_count == 1
    clock[0] = 200
    # A previously unchecked/absent profile must remain denied, with the original age.
    absent = await read("bedrock/us.anthropic.claude-absent")
    assert absent.models == ()
    assert (absent.observed_at, absent.expires_at) == (100, 400)
    assert client.list_inference_profiles.call_count == 1
    await read(SONNET, refresh=True)
    assert client.list_inference_profiles.call_count == 2
    for owner in ("other:v1:platform", "tenant:v2:platform", "tenant:v1:byo"):
        await read(SONNET, owner=owner)
    for payload in (
        replace(credentials, aws_region="us-east-1"),
        replace(credentials, aws_secret_access_key="rotated-secret"),
        replace(credentials, aws_session_token="rotated-token"),
    ):
        await read(SONNET, payload=payload)
    assert client.list_inference_profiles.call_count == 8
    clock[0] = 501
    await read(HAIKU)
    assert client.list_inference_profiles.call_count == 9


async def test_shared_profile_failure_retries_and_waiter_cancellation_does_not_cancel_peer(monkeypatch):
    from threading import Event

    from agentflow_core.llm.providers.bedrock_access import BedrockCredentialPayload, BedrockModelDiscovery

    entered, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    client = MagicMock()

    def profiles(**_kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "retry"}}, "ListInferenceProfiles")

    client.list_inference_profiles.side_effect = profiles
    monkeypatch.setattr("boto3.client", lambda *_a, **_k: client)
    discovery = BedrockModelDiscovery()
    credentials = BedrockCredentialPayload(auth_mode="aws_credentials", aws_region="us-west-2")
    first = asyncio.create_task(discovery.discover_evidence("tenant:v1", credentials, target_model_ids=[SONNET]))
    await entered.wait()
    second = asyncio.create_task(discovery.discover_evidence("tenant:v1", credentials, target_model_ids=[HAIKU]))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    with pytest.raises(ValueError, match="inference-profile discovery failed"):
        await second
    assert client.list_inference_profiles.call_count == 1
    client.list_inference_profiles.side_effect = None
    client.list_inference_profiles.return_value = {"inferenceProfileSummaries": []}
    assert (await discovery.discover_evidence("tenant:v1", credentials, target_model_ids=[SONNET])).models == ()
    assert client.list_inference_profiles.call_count == 2
