"""Catalog-selected image generation using tenant credentials and normal provider accounting."""

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import io
from typing import Any

import httpx
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.attachment_policy import MAX_ATTACHMENT_FILE_SIZE_BYTES
from agentflow_core.budget.provider_dispatch_attempt import cancel_provider_dispatch_attempt
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database.migration_models import LLMConfigurationModel
from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
from agentflow_core.llm.billing.dispatch_admission import arm_provider_dispatch_accounting
from agentflow_core.llm.billing.errors import LLMUsageAccountingError
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_rate_cards import price_provider_rate_card
from agentflow_core.llm.billing.provider_usage_recording import provider_usage_metadata
from agentflow_core.llm.billing.usage_recording import record_llm_usage_event
from agentflow_core.llm.image_generation import ImageGenerationError, ImageGenerationOptions, ImageModelUnavailableError
from agentflow_core.llm.model_registry import (
    ModelSpec,
    get_image_generation_model_ids,
    get_model_spec,
    validate_image_generation_model_id,
)
from agentflow_core.llm.tenant_default_models import TenantProviderConfigurationSnapshot
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import resolve_tenant_litellm_credentials
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.utils.async_tasks import await_cancellation_safe
from agentflow_core.utils.http_client import create_http_client

IMAGE_OPERATION = "image_generation"


@dataclass(frozen=True)
class GeneratedImage:
    data: bytes
    content_type: str
    extension: str
    width: int
    height: int
    model: str


def enabled_image_generation_models(policy: TenantModelPolicy) -> list[str]:
    """The image-generation models the tenant's model settings enable, without checking provider credentials."""
    return [model for model in get_image_generation_model_ids() if policy.is_model_enabled(model)]


async def available_image_generation_models(
    tenant_id: str, *, policy: TenantModelPolicy, configurations: list[LLMConfigurationModel]
) -> list[str]:
    """The enabled image-generation models whose provider credentials resolve for the tenant."""
    service = get_tenant_llm_service()
    snapshot = TenantProviderConfigurationSnapshot(tenant_id, tuple(configurations))
    available = []
    for model in enabled_image_generation_models(policy):
        credentials = await service.resolve_litellm_credentials(
            tenant_id, model, credential_mode=policy.mode, provider_snapshot=snapshot
        )
        if credentials.params.get("api_key"):
            available.append(model)
    return available


async def resolve_image_generation_model(tenant_id: str, model: str | None) -> str:
    """The image-generation model one call runs on: ``model`` when given, else the workspace default image model.

    Raises:
        ImageGenerationError: No model is given and the workspace has no default image model, or the model is
            disabled for the tenant or its provider credentials are unavailable. An unavailable model's message lists
            the image models the tenant can run.
    """
    configurations, policy, _ = await get_tenant_llm_service().get_model_configuration_snapshot(tenant_id)
    requested = model if model is not None else policy.default_image_generation_model
    if requested is None:
        raise ImageGenerationError(
            "No default image model is set for this workspace. A workspace admin must choose one in LLM settings."
        )
    validate_image_generation_model_id(requested)
    available = await available_image_generation_models(tenant_id, policy=policy, configurations=configurations)
    if requested in available:
        return requested
    available_label = f"Available image models: {', '.join(available) or '(none)'}."
    if not policy.is_model_enabled(requested):
        raise ImageGenerationError(
            f"Image model {requested!r} is disabled or not allowed for this tenant. {available_label}"
        )
    raise ImageGenerationError(f"Credentials for image model {requested!r} are unavailable. {available_label}")


def _catalog_spec(model: str) -> ModelSpec:
    spec = get_model_spec(model)
    if spec is None:
        # Callers only reach here with a model ImageGenerationOptions.for_model() validated; the old
        # attribute access on None failed the same way, with an AttributeError.
        raise RuntimeError(f"Image model {model!r} has no catalog spec")
    return spec


def _request(model: str, prompt: str, options: ImageGenerationOptions, safety_identifier: str):
    spec = _catalog_spec(model)
    if spec.provider == "openai":
        params = {
            "model": model.split("/", 1)[1],
            "prompt": prompt,
            "n": 1,
            "size": options.size,
            "quality": options.quality,
            "output_format": options.output_format,
            "safety_identifier": safety_identifier,
        }
        if options.background is not None:
            params["background"] = options.background
        return "https://api.openai.com/v1/images/generations", params
    if spec.provider == "google":
        image_config = {"imageSize": options.size}
        if options.aspect_ratio is not None:
            image_config["aspectRatio"] = options.aspect_ratio
        return f"https://generativelanguage.googleapis.com/v1beta/models/{model.split('/', 1)[1]}:generateContent", {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseModalities": ["IMAGE"],
                "imageConfig": image_config,
                "maxOutputTokens": spec.max_tokens,
            },
        }
    raise ImageGenerationError(f"Image provider {spec.provider!r} is not supported.")


class _TokenUsage(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)


class _ImageTokenDetails(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    text_tokens: int = Field(ge=0)
    image_tokens: int = Field(ge=0)


class _OpenAIUsage(_TokenUsage):
    input_tokens_details: _ImageTokenDetails


class _GeminiModalityTokens(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    modality: str
    tokenCount: int = Field(ge=0)


class _GeminiUsage(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    promptTokenCount: int = Field(gt=0)
    candidatesTokenCount: int = Field(gt=0)
    totalTokenCount: int = Field(gt=0)
    thoughtsTokenCount: int = Field(default=0, ge=0)
    cachedContentTokenCount: int = Field(default=0, ge=0)
    candidatesTokensDetails: list[_GeminiModalityTokens]


def _usage(model: str, payload: dict[str, Any]) -> tuple[dict[str, int], int]:
    if _catalog_spec(model).provider == "openai":
        usage = _OpenAIUsage.model_validate(payload["usage"])
        details = usage.input_tokens_details
        if (
            details.image_tokens != 0
            or details.text_tokens != usage.input_tokens
            or usage.total_tokens != usage.input_tokens + usage.output_tokens
        ):
            raise ImageGenerationError("Image response did not contain supported authoritative usage.")
        return {"input_tokens": usage.input_tokens, "output_tokens": 0, "output_image_tokens": usage.output_tokens}, 0
    usage = _GeminiUsage.model_validate(payload["usageMetadata"])
    image_tokens = sum(part.tokenCount for part in usage.candidatesTokensDetails if part.modality == "IMAGE")
    if (
        usage.cachedContentTokenCount != 0
        or any(part.modality not in {"TEXT", "IMAGE"} for part in usage.candidatesTokensDetails)
        or sum(part.tokenCount for part in usage.candidatesTokensDetails) != usage.candidatesTokenCount
        or image_tokens <= 0
        or usage.totalTokenCount != usage.promptTokenCount + usage.candidatesTokenCount + usage.thoughtsTokenCount
    ):
        raise ImageGenerationError("Image response did not contain supported authoritative usage.")
    return {
        "input_tokens": usage.promptTokenCount,
        "output_tokens": usage.candidatesTokenCount - image_tokens + usage.thoughtsTokenCount,
        "output_image_tokens": image_tokens,
    }, usage.thoughtsTokenCount


def _decode(model: str, payload: dict[str, Any], options: ImageGenerationOptions) -> GeneratedImage:
    if _catalog_spec(model).provider == "openai":
        encoded = [item["b64_json"] for item in payload["data"]]
    else:
        encoded = [
            part["inlineData"]["data"]
            for candidate in payload["candidates"]
            for part in candidate["content"]["parts"]
            if "inlineData" in part and not part.get("thought", False)
        ]
    if (
        len(encoded) != 1
        or not isinstance(encoded[0], str)
        or len(encoded[0]) > MAX_ATTACHMENT_FILE_SIZE_BYTES * 4 // 3 + 4
    ):
        raise ImageGenerationError("Image provider did not return exactly one supported image.")
    data = base64.b64decode(encoded[0], validate=True)
    formats = {"png": ("PNG", "image/png"), "jpeg": ("JPEG", "image/jpeg"), "webp": ("WEBP", "image/webp")}
    expected, content_type = formats[options.output_format]
    with Image.open(io.BytesIO(data)) as image:
        if image.format != expected or image.width * image.height > 32 * 1024 * 1024:
            raise ImageGenerationError("Image provider returned an unexpected format or size.")
        width, height = image.size
        if _catalog_spec(model).provider == "openai" and f"{width}x{height}" != options.size:
            raise ImageGenerationError("Image provider returned an unexpected size.")
        image.verify()
    return GeneratedImage(data, content_type, options.output_format, width, height, model)


async def generate_image(
    *,
    prompt: str,
    tenant_id: str,
    principal_user_id: str,
    usage_context: LLMUsageContext,
    usage_event_key: str,
    model: str,
    options: ImageGenerationOptions,
) -> GeneratedImage:
    options = options.for_model(model)
    credentials = await resolve_tenant_litellm_credentials(tenant_id, model)
    api_key = credentials.params.get("api_key")
    if (
        not isinstance(api_key, str)
        or not api_key
        or not credentials.billing_scope_id
        or not credentials.credential_version_id
    ):
        raise ImageGenerationError("Image provider credentials or billing identity are unavailable.")
    spec = get_model_spec(model)
    assert spec is not None  # options.for_model() already validated this catalog model.
    card = code_catalog_rate_card(model=model, provider=spec.provider, operation=IMAGE_OPERATION)
    request_params = {"model": model, "prompt": prompt, "n": 1, **options.model_dump()}
    attempt = await arm_provider_dispatch_accounting(
        tenant_id=tenant_id,
        model=model,
        usage_event_key=usage_event_key,
        context=usage_context,
        operation=IMAGE_OPERATION,
        request_params=request_params,
        charge_plan=ProviderChargePlan(
            installation_id=None,
            billing_scope_id=credentials.billing_scope_id,
            credential_version_id=credentials.credential_version_id,
            provider=spec.provider,
            operation=IMAGE_OPERATION,
            effective_at=datetime.now(timezone.utc),
            request_dimensions={},
            rate_card=card,
        ),
    )

    async def dispatch_and_settle():
        url, params = _request(
            model, prompt, options, hashlib.sha256(f"{tenant_id}:{principal_user_id}".encode()).hexdigest()
        )
        headers = {"Authorization": f"Bearer {api_key}"} if spec.provider == "openai" else {"x-goog-api-key": api_key}
        async with create_http_client(timeout=httpx.Timeout(180, connect=10)) as client:
            response = await client.post(url, headers=headers, json=params)
        if response.status_code != 200:
            if spec.provider == "openai" and response.status_code == 400:
                error = response.json().get("error")
                if isinstance(error, dict) and error.get("param") == "model" and error.get("code") == "invalid_value":
                    if attempt is not None:
                        await cancel_provider_dispatch_attempt(attempt, any_phase=True)
                    raise ImageModelUnavailableError("The image provider no longer accepts this model.")
            if attempt is not None and response.status_code in {401, 403, 404, 429}:
                await cancel_provider_dispatch_attempt(attempt, any_phase=True)
            raise ImageGenerationError(f"Image generation was declined or unavailable (HTTP {response.status_code}).")
        payload = response.json()
        quantities, reasoning_tokens = _usage(model, payload)
        charge = price_provider_rate_card(
            rate_card=card,
            model=model,
            operation=IMAGE_OPERATION,
            request_dimensions={},
            meter_quantities={key: Decimal(value) for key, value in quantities.items()},
        )
        input_cost = sum((line.amount for line in charge.lines if line.meter == "input_tokens"), Decimal(0))
        output_cost = sum(
            (line.amount for line in charge.lines if line.meter in {"output_tokens", "output_image_tokens"}), Decimal(0)
        )
        recorded = await record_llm_usage_event(
            tenant_id=tenant_id,
            context=usage_context,
            model=model,
            input_tokens=quantities["input_tokens"],
            output_tokens=quantities["output_tokens"] + quantities["output_image_tokens"],
            reasoning_tokens=reasoning_tokens,
            cached_tokens=0,
            cache_write_tokens=0,
            input_cost_usd=input_cost,
            output_cost_usd=output_cost,
            total_cost_usd=charge.total,
            pricing_version=card.source_version,
            pricing_basis={
                "provider": spec.provider,
                "operation": IMAGE_OPERATION,
                "pricing_source": card.source,
                "rate_card_id": card.rate_card_id,
                "rate_card_digest": card.digest,
            },
            usage_event_key=usage_event_key,
            success=True,
            execution_charge=charge,
            installation_id=None,
            billing_scope_id=credentials.billing_scope_id,
            credential_version_id=credentials.credential_version_id,
            rate_card_id=card.rate_card_id,
            provider_dispatch_attempt=attempt,
            metadata={
                "operation": IMAGE_OPERATION,
                "provider_request_id": response.headers.get("x-request-id"),
                **provider_usage_metadata(payload["usage"] if spec.provider == "openai" else payload["usageMetadata"]),
            },
        )
        if not recorded:
            raise LLMUsageAccountingError("Image generation spend could not be durably recorded")
        return _decode(model, payload, options)

    return await await_cancellation_safe(dispatch_and_settle())
