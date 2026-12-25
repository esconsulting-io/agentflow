"""Query reuse follows tenant, effective payer/credential version and model; misses retain admission."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.billing.provider_billing_identity import byo_billing_identity, platform_billing_identity
import agentflow_core.knowledge.embedders.litellm_embedder as module
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials

pytestmark = [pytest.mark.asyncio]


def _skip_usage_recording(monkeypatch) -> None:
    """These tests are about the query cache, so every usage record is a no-op."""
    for recorder in ("record_raw_embedding_usage", "record_llm_usage_event", "record_provider_attempt_failure"):
        monkeypatch.setattr(module, recorder, AsyncMock())


@pytest.mark.parametrize("batched", [False, True])
async def test_query_reuse_tracks_effective_identity_and_credential_rotation(
    monkeypatch, admitted_budget_context, batched
):
    state = {"tenant": "cache-a", "key": "fixture-provider-key-one", "kind": "platform"}
    wire = []

    async def resolve(tenant, _model):
        identity_args = {"tenant_id": tenant, "provider": "openai", "credential_components": {"api_key": state["key"]}}
        identity = (
            platform_billing_identity(**identity_args)
            if state["kind"] == "platform"
            else byo_billing_identity(configuration_id="fixture-configuration", **identity_args)
        )
        return ResolvedLiteLLMCredentials(
            params={"api_key": state["key"]},
            billing_scope_id=identity.billing_scope_id,
            credential_version_id=identity.credential_version_id,
            billing_scope_kind=state["kind"],
        )

    async def provider(**kwargs):
        wire.append(kwargs)
        return SimpleNamespace(
            data=[{"embedding": [float(len(wire)), float(i)]} for i, _ in enumerate(kwargs["input"])]
        )

    resolver = AsyncMock(side_effect=resolve)
    admission = AsyncMock(return_value=None)
    monkeypatch.setattr(module, "get_tenant_id", lambda: state["tenant"])
    monkeypatch.setattr(module, "resolve_tenant_litellm_credentials", resolver)
    monkeypatch.setattr(module, "admit_llm_request", admission)
    monkeypatch.setattr(module, "capture_provider_charge_plan", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt", provider
    )
    _skip_usage_recording(monkeypatch)
    embedder = module.LiteLLMEmbedder(enforce_tenant_model_policy=False)

    async def query():
        return (
            await embedder.embed_queries(["same question", "second question"])
            if batched
            else await embedder.embed_query("same question")
        )

    first = await query()
    assert await query() == first
    state["tenant"] = "cache-b"
    second_tenant = await query()
    assert second_tenant != first
    state["tenant"] = "cache-a"
    assert await query() == first
    state["key"] = "fixture-provider-key-two"
    rotated = await query()
    assert rotated != first
    state["kind"] = "byo"
    assert await query() != rotated
    embedder.model = "openai/text-embedding-3-large"
    await query()
    assert len(wire) == admission.await_count == 5
    assert resolver.await_count == 7  # One frozen resolution per public request, including hits.
    assert [call["api_key"] for call in wire] == ["fixture-provider-key-one"] * 2 + ["fixture-provider-key-two"] * 3
    assert wire[-1]["model"] == embedder.model
    assert all(
        state_key not in repr(tuple(embedder._query_cache))
        for state_key in ("fixture-provider-key-one", "fixture-provider-key-two")
    )

    # Revocation must be checked even when the query was cached for this payer.
    resolver.side_effect = RuntimeError("credential revoked")
    with pytest.raises(RuntimeError, match="credential revoked"):
        await query()
    assert len(wire) == 5

    # A new credential namespace is a miss and cannot bypass dispatch admission.
    resolver.side_effect = resolve
    state["key"] = "fixture-provider-key-three"
    gate = AsyncMock(side_effect=RuntimeError("budget denied"))
    monkeypatch.setattr(module, "arm_provider_dispatch_accounting", gate)
    with pytest.raises(RuntimeError, match="budget denied"):
        await query()
    gate.assert_awaited_once()
    assert len(wire) == 5


@pytest.mark.parametrize("unbound", [False, True])
async def test_unidentified_credential_context_does_not_cache(monkeypatch, admitted_budget_context, unbound):
    monkeypatch.setattr(module, "get_tenant_id", lambda: None if unbound else "cache-a")
    resolver = AsyncMock(return_value=ResolvedLiteLLMCredentials())
    monkeypatch.setattr(module, "resolve_tenant_litellm_credentials", resolver)
    monkeypatch.setattr(module, "capture_provider_charge_plan", AsyncMock(return_value=None))
    monkeypatch.setattr(module, "admit_llm_request", AsyncMock())
    _skip_usage_recording(monkeypatch)
    provider = AsyncMock(return_value=SimpleNamespace(data=[{"embedding": [0.1, 0.2]}]))
    monkeypatch.setattr(
        "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt", provider
    )
    embedder = module.LiteLLMEmbedder(enforce_tenant_model_policy=False)
    assert await embedder.embed_queries(["", "  "]) == [None, None]
    resolver.assert_not_awaited()
    await embedder.embed_query("same question")
    await embedder.embed_query("same question")
    assert provider.await_count == 2
    assert embedder._query_cache == {}
