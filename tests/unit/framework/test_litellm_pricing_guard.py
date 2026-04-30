from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


async def test_create_chat_completion_blocks_unpriced_models_before_provider_call():
    from framework.llm.litellm_service import LiteLLMService, ModelPricingMissingError

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "unpriced-model"
    svc.enable_cost_tracking = True

    async def _identity(_tenant_id, model, **_kwargs):
        return SimpleNamespace(model=model)

    with (
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new_callable=AsyncMock),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new_callable=AsyncMock,
            side_effect=_identity,
        ),
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="unpriced-model",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    # Pricing must be rejected before any provider traffic — the budget mock
    # is exercised first, but the LiteLLM call itself never fires.
    acompletion.assert_not_awaited()


async def test_create_chat_completion_blocks_byo_remap_to_unpriced_model():
    """BYO tenant policy can rewrite the requested model. The pricing guard
    must check the *resolved* model so a remap to an unpriced target is
    rejected at preflight, not after the provider call already spent money."""
    from framework.llm.litellm_service import LiteLLMService, ModelPricingMissingError

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o-mini"
    svc.enable_cost_tracking = True

    async def _byo_remap(_tenant_id, _model, **_kwargs):
        # Tenant policy rewrites a priced request to an unpriced BYO target.
        return SimpleNamespace(model="custom/byo-unpriced")

    with (
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new_callable=AsyncMock),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new_callable=AsyncMock,
            side_effect=_byo_remap,
        ),
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-4o-mini",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    acompletion.assert_not_awaited()


async def test_create_batch_completion_returns_success_when_provider_returns_drifted_model_name():
    """``create_batch_completion`` runs ``create_chat_completion`` per item,
    so the pricing preflight against the resolved model already passed by
    the time the batch's local ``compute_cost`` call runs. If the provider
    returns a versioned variant (e.g. ``gpt-4o-2024-08-06`` for a ``gpt-4o``
    request) that isn't in the local pricing table, the batch must still
    return ``success=True`` with ``cost=None`` — discarding a successful
    provider response just because of name drift would silently drop work
    for which the spend was already recorded inside ``create_chat_completion``."""
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    svc.enable_cost_tracking = True

    drifted_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        model="gpt-4o-2024-08-06",  # versioned variant the local pricing table doesn't know
    )

    async def _create_chat_completion(**_kwargs):
        return drifted_response

    with patch.object(svc, "create_chat_completion", side_effect=_create_chat_completion):
        results = await svc.create_batch_completion(
            message_sets=[[{"role": "user", "content": "hi"}]],
            model="openai/gpt-4o",
            temperature=0.7,
        )

    assert len(results) == 1
    result = results[0]
    assert result["success"] is True
    assert result["error"] is None
    assert result["content"] == "ok"
    assert result["cost"] is None  # graceful degradation for unknown model name
    assert result["model"] == "gpt-4o-2024-08-06"
