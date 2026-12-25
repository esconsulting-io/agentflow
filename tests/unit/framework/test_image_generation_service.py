"""Image bytes are deliverable only after the paid request is durably accounted for."""

import base64
from decimal import Decimal
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from PIL import Image
import pytest

from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.llm.billing.attempt_price_snapshot import snapshot_provider_rate_card
from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
from agentflow_core.llm.billing.request_price_ceiling import price_request_reservation
from agentflow_core.tools import image_generation_service as images


@pytest.fixture
def image_provider(monkeypatch):
    png = io.BytesIO()
    Image.new("RGB", (1024, 1024), "blue").save(png, format="PNG")
    payload = {
        "data": [{"b64_json": base64.b64encode(png.getvalue()).decode()}],
        "usage": {
            "input_tokens": 10,
            "output_tokens": 1449,
            "total_tokens": 1459,
            "input_tokens_details": {"text_tokens": 10, "image_tokens": 0},
        },
    }
    dispatched = []

    async def respond(request):
        dispatched.append(request)
        return httpx.Response(200, json=payload)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        images, "create_http_client", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond))
    )
    credentials = SimpleNamespace(
        params={"api_key": "test-provider-key"},
        billing_scope_id="platform:test",
        credential_version_id="credential:test",
    )
    monkeypatch.setattr(images, "resolve_tenant_litellm_credentials", AsyncMock(return_value=credentials))
    admission = AsyncMock(return_value=None)
    settlement = AsyncMock(return_value=True)
    monkeypatch.setattr(images, "arm_provider_dispatch_accounting", admission)
    monkeypatch.setattr(images, "record_llm_usage_event", settlement)
    return payload, dispatched, admission, settlement, png.getvalue()


async def generate(model="openai/gpt-image-2.6-flare"):
    return await images.generate_image(
        model=model,
        options=images.ImageGenerationOptions(),
        prompt="a blue raccoon",
        tenant_id="tenant_a",
        principal_user_id="human",
        usage_context=LLMUsageContext(agent_name="ExampleAgent"),
        usage_event_key="image:test",
    )


@pytest.mark.parametrize("model", ["openai/gpt-image-2.6-flare", "openai/gpt-image-2.6-sunburst"])
async def test_image_request_is_admitted_then_settled_at_captured_rates(image_provider, model):
    _, dispatched, admission, settlement, png = image_provider
    assert (await generate(model)).data == png
    assert len(dispatched) == 1
    assert str(dispatched[0].url) == "https://api.openai.com/v1/images/generations"
    assert json.loads(dispatched[0].content)["model"] == model.removeprefix("openai/")
    admission.assert_awaited_once()
    receipt = settlement.call_args.kwargs
    assert receipt["usage_event_key"] == "image:test"
    assert receipt["total_cost_usd"] == Decimal("0.043520")
    assert receipt["input_cost_usd"] + receipt["output_cost_usd"] == receipt["execution_charge"].total
    assert receipt["metadata"]["operation"] == "image_generation"


async def test_no_provider_request_when_budget_admission_fails(image_provider):
    _, dispatched, admission, settlement, _ = image_provider
    admission.side_effect = RuntimeError("budget denied")
    with pytest.raises(RuntimeError, match="budget denied"):
        await generate()
    assert dispatched == []
    settlement.assert_not_awaited()


async def test_paid_invalid_media_is_settled_before_failure_and_never_retried(image_provider):
    payload, dispatched, _, settlement, _ = image_provider
    payload["data"] = []
    with pytest.raises(images.ImageGenerationError, match="exactly one supported image"):
        await generate()
    settlement.assert_awaited_once()
    assert len(dispatched) == 1


async def test_provider_rejecting_model_releases_admission_without_settlement_or_retry(image_provider, monkeypatch):
    _, dispatched, admission, settlement, _ = image_provider
    attempt = object()
    admission.return_value = attempt
    cancel = AsyncMock()
    monkeypatch.setattr(images, "cancel_provider_dispatch_attempt", cancel)

    async def refuse(request):
        dispatched.append(request)
        return httpx.Response(
            400,
            json={"error": {"param": "model", "code": "invalid_value", "message": "private provider details"}},
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        images, "create_http_client", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(refuse))
    )
    with pytest.raises(images.ImageModelUnavailableError, match="^The image provider no longer accepts this model\\.$"):
        await generate()
    cancel.assert_awaited_once_with(attempt, any_phase=True)
    settlement.assert_not_awaited()
    assert len(dispatched) == 1


@pytest.mark.parametrize("model", ["openai/gpt-image-2.6-flare", "openai/gpt-image-2.6-sunburst"])
@pytest.mark.parametrize(
    "size,quality,expected",
    [
        ("1024x1024", "low", "0.02474000"),
        ("1024x1024", "medium", "0.04349000"),
        ("1024x1024", "high", "0.05270000"),
        ("1024x1024", "xhigh", "0.09368000"),
        ("1024x1024", "max", "0.21074000"),
        ("1536x1024", "low", "0.01994000"),
        ("1536x1024", "medium", "0.03398000"),
        ("1536x1024", "high", "0.04118000"),
        ("1536x1024", "xhigh", "0.07379000"),
        ("1536x1024", "max", "0.16466000"),
        ("1024x1536", "low", "0.01994000"),
        ("1024x1536", "medium", "0.03398000"),
        ("1024x1536", "high", "0.04118000"),
        ("1024x1536", "xhigh", "0.07379000"),
        ("1024x1536", "max", "0.16466000"),
    ],
)
def test_image_admission_estimate_uses_captured_prices_without_claiming_a_cost_ceiling(model, size, quality, expected):
    """Matches OpenAI's published 2.6 calculator for every quality and raster size our tool exposes."""
    snapshot = snapshot_provider_rate_card(
        rate_card=code_catalog_rate_card(model=model, provider="openai", operation="image_generation"),
        model_name=model,
        operation=images.IMAGE_OPERATION,
        request_dimensions={},
        ceiling_usd=Decimal(0),
        conservative=False,
    )
    estimate = price_request_reservation(
        snapshot,
        context_window=None,
        request_params={
            "model": model,
            "prompt": "blue",
            "n": 1,
            "quality": quality,
            "size": size,
        },
    )
    assert estimate.operation == "image_generation"
    assert estimate.ceiling_usd == Decimal(expected)
    assert estimate.conservative is False


async def test_google_image_uses_its_provider_and_prices_image_and_thinking_tokens(image_provider):
    payload, dispatched, admission, settlement, png = image_provider
    payload.clear()
    payload.update(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(png).decode()}}]
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 10,
                "candidatesTokenCount": 1120,
                "thoughtsTokenCount": 8,
                "totalTokenCount": 1138,
                "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1120}],
            },
        }
    )
    result = await images.generate_image(
        model="gemini/gemini-3.1-flash-image",
        options=images.ImageGenerationOptions(size="1K", aspect_ratio="1:1"),
        prompt="A blue raccoon",
        tenant_id="tenant_a",
        principal_user_id="human",
        usage_context=LLMUsageContext(agent_name="ExampleAgent"),
        usage_event_key="image:google",
    )
    assert result.data == png
    assert (result.width, result.height, result.model) == (1024, 1024, "gemini/gemini-3.1-flash-image")
    assert len(dispatched) == 1
    request = dispatched[0]
    assert (
        str(request.url)
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-image:generateContent"
    )
    assert request.headers["x-goog-api-key"] == "test-provider-key"
    assert "authorization" not in request.headers
    assert json.loads(request.content)["generationConfig"] == {
        "responseModalities": ["IMAGE"],
        "imageConfig": {"imageSize": "1K", "aspectRatio": "1:1"},
        "maxOutputTokens": 32768,
    }
    assert settlement.call_args.kwargs["total_cost_usd"] == Decimal("0.067229")
    assert admission.call_args.kwargs["model"] == "gemini/gemini-3.1-flash-image"


@pytest.mark.parametrize(
    "model,options",
    [
        ("openai/gpt-image-2.6-flare", {"size": "4K"}),
        ("openai/gpt-image-2.6-flare", {"background": "transparent", "output_format": "jpeg"}),
        ("gemini/gemini-3.1-flash-image", {"quality": "high"}),
        ("gemini/gemini-3.1-flash-image", {"aspect_ratio": "bad"}),
    ],
)
async def test_unsupported_image_options_fail_before_admission_or_provider_dispatch(image_provider, model, options):
    _, dispatched, admission, settlement, _ = image_provider
    with pytest.raises(images.ImageGenerationError):
        await images.generate_image(
            model=model,
            options=images.ImageGenerationOptions(**options),
            prompt="A raccoon",
            tenant_id="tenant_a",
            principal_user_id="human",
            usage_context=LLMUsageContext(agent_name="ExampleAgent"),
            usage_event_key="image:invalid",
        )
    assert dispatched == []
    admission.assert_not_awaited()
    settlement.assert_not_awaited()
