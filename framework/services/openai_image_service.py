"""One text-to-image request with captured prices, admission, and durable settlement."""

import base64
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import io

import httpx
from httpx import AsyncClient
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from framework.billing.provider_dispatch_attempt import cancel_provider_dispatch_attempt
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry, price_provider_rate_card
from framework.llm.litellm_service import (
    LLMUsageAccountingError,
    ProviderChargePlan,
    arm_provider_dispatch_accounting,
    record_llm_usage_event,
)
from framework.observability.usage_context import LLMUsageContext
from framework.services.tenant_llm_service import resolve_tenant_litellm_credentials
from framework.utils.async_tasks import await_cancellation_safe

IMAGE_MODEL = "openai/gpt-image-1.5"
IMAGE_OPERATION = "image_generation"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
_PRICING_SOURCE = "https://developers.openai.com/api/docs/pricing#image-generation"


class ImageGenerationError(RuntimeError):
    """A generation did not produce a usable image; never automatically redispatch."""


class _Usage(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)


def image_rate_card() -> ProviderRateCard:
    """Reviewed 2026-10-30: text input $5/M, image output $32/M tokens.

    Only text-to-image is supported; edits/image inputs need distinct meters.
    """
    return ProviderRateCard(
        rate_card_id="code-image:gpt-image-1.5:2026-10-30",
        billing_scope_id=None,
        provider="openai",
        source=_PRICING_SOURCE,
        source_version="2026-10-30",
        currency="USD",
        effective_from=datetime(2026, 10, 30, tzinfo=timezone.utc),
        entries=tuple(
            ProviderRateEntry(
                model=IMAGE_MODEL,
                operation=IMAGE_OPERATION,
                meter=meter,
                unit="token",
                unit_size=Decimal(1000000),
                unit_price=Decimal(price),
            )
            for meter, price in (("input_tokens", "5"), ("output_tokens", "32"))
        ),
    )


async def generate_image(
    *,
    prompt: str,
    tenant_id: str,
    principal_user_id: str,
    usage_context: LLMUsageContext,
    usage_event_key: str,
) -> bytes:
    credentials = await resolve_tenant_litellm_credentials(tenant_id, IMAGE_MODEL)
    api_key = credentials.params.get("api_key")
    if (
        not isinstance(api_key, str)
        or not api_key
        or not credentials.billing_scope_id
        or not credentials.credential_version_id
    ):
        raise ImageGenerationError("OpenAI image credentials or billing identity are unavailable.")
    card = image_rate_card()
    params = {
        "model": "gpt-image-1.5",
        "prompt": prompt,
        "n": 1,
        "size": "1024x1024",
        "quality": "medium",
        "output_format": "png",
        "safety_identifier": hashlib.sha256(f"{tenant_id}:{principal_user_id}".encode()).hexdigest(),
    }
    attempt = await arm_provider_dispatch_accounting(
        tenant_id=tenant_id,
        model=IMAGE_MODEL,
        usage_event_key=usage_event_key,
        context=usage_context,
        budget_reservations=None,
        operation=IMAGE_OPERATION,
        request_params=params,
        charge_plan=ProviderChargePlan(
            installation_id=None,
            billing_scope_id=credentials.billing_scope_id,
            credential_version_id=credentials.credential_version_id,
            provider="openai",
            operation=IMAGE_OPERATION,
            effective_at=datetime.now(timezone.utc),
            request_dimensions={},
            rate_card=card,
        ),
    )

    async def dispatch_and_settle() -> bytes:
        # httpx has no automatic retries. A network timeout may already have incurred cost.
        async with AsyncClient(timeout=httpx.Timeout(180, connect=10)) as client:
            response = await client.post(
                "https://api.openai.com/v1/images/generations",
                headers={"Authorization": f"Bearer {api_key}"},
                json=params,
            )
        if response.status_code != 200:
            if attempt is not None and response.status_code in {401, 403, 404, 429}:
                await cancel_provider_dispatch_attempt(attempt, any_phase=True)
            # Do not expose provider response bodies (which can contain prompts and credentials).
            raise ImageGenerationError(f"Image generation was declined or unavailable (HTTP {response.status_code}).")
        payload = response.json()
        usage = _Usage.model_validate(payload["usage"])
        details = payload["usage"]["input_tokens_details"]
        if (
            type(details.get("image_tokens")) is not int
            or details["image_tokens"] != 0
            or type(details.get("text_tokens")) is not int
            or details["text_tokens"] != usage.input_tokens
            or usage.total_tokens != usage.input_tokens + usage.output_tokens
        ):
            raise ImageGenerationError("Image response did not contain supported authoritative token metering.")
        charge = price_provider_rate_card(
            rate_card=card,
            model=IMAGE_MODEL,
            operation=IMAGE_OPERATION,
            request_dimensions={},
            meter_quantities={
                "input_tokens": Decimal(usage.input_tokens),
                "output_tokens": Decimal(usage.output_tokens),
            },
        )
        costs = {line.meter: line.amount for line in charge.lines}
        recorded = await record_llm_usage_event(
            tenant_id=tenant_id,
            context=usage_context,
            model=IMAGE_MODEL,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=0,
            cache_write_tokens=0,
            input_cost_usd=costs["input_tokens"],
            output_cost_usd=costs["output_tokens"],
            total_cost_usd=charge.total,
            pricing_version=card.source_version,
            pricing_basis={
                "provider": "openai",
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
            metadata={"operation": IMAGE_OPERATION, "provider_request_id": response.headers.get("x-request-id")},
        )
        if not recorded:
            raise LLMUsageAccountingError("Image generation spend could not be durably recorded")
        # Land the paid usage before decoding or persisting media; invalid media is still paid.
        data = payload["data"]
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            raise ImageGenerationError("Image provider did not return exactly one image.")
        encoded = data[0]["b64_json"]
        if not isinstance(encoded, str) or len(encoded) > (MAX_IMAGE_BYTES * 4 // 3 + 4):
            raise ImageGenerationError("Image provider returned oversized or invalid media.")
        image = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(image)) as decoded:
            if decoded.format != "PNG" or decoded.size != (1024, 1024):
                raise ImageGenerationError("Image provider returned an unexpected image format or size.")
            decoded.verify()
        return image

    return await await_cancellation_safe(dispatch_and_settle())
