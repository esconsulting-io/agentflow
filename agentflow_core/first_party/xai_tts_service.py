"""Exact-pricing dispatch and settlement for xAI text-to-speech."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import uuid

import httpx

from agentflow_core.budget.provider_dispatch_attempt import (
    cancel_provider_dispatch_attempt,
    record_provider_dispatch_unknown,
)
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.exceptions import ToolError
from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
from agentflow_core.llm.billing.dispatch_admission import arm_provider_dispatch_accounting
from agentflow_core.llm.billing.errors import LLMUsageAccountingError
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateCardStoreError,
    price_provider_rate_card,
)
from agentflow_core.llm.billing.usage_recording import record_llm_usage_event
from agentflow_core.llm.tenant_resolution import resolve_tenant_litellm_credentials
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import SYSTEM_USAGE_AGENT_NAME
from agentflow_core.security.redaction import redact_text
from agentflow_core.usage_contracts.execution_charges import ExecutionCharge
from agentflow_core.utils.async_tasks import await_cancellation_safe

logger = get_logger()

XAI_TTS_URL = "https://api.x.ai/v1/tts"
XAI_TTS_MODEL = "xai/tts"
XAI_TTS_OPERATION = "tts"
XAI_TTS_METER = "input_characters"
_TOOL_NAME = "podcast_episode"


@dataclass(frozen=True, slots=True)
class XAITTSExecutionPlan:
    """Immutable billing identity and rate card captured before xAI dispatch."""

    api_key: str = field(repr=False)
    installation_id: str | None
    billing_scope_id: str
    credential_version_id: str
    effective_at: datetime
    rate_card: ProviderRateCard

    def price_character_count(self, character_count: int) -> ExecutionCharge:
        return price_provider_rate_card(
            rate_card=self.rate_card,
            model=XAI_TTS_MODEL,
            operation=XAI_TTS_OPERATION,
            request_dimensions={},
            meter_quantities={XAI_TTS_METER: Decimal(character_count)},
        )


def _metered_audio_payload(response: httpx.Response) -> tuple[object, int]:
    try:
        payload = response.json()
        graph_chars = payload["audio_timestamps"]["graph_chars"]
        if not isinstance(graph_chars, list) or not all(isinstance(character, str) for character in graph_chars):
            raise TypeError
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolError("xAI TTS response omitted authoritative character metering.", tool_name=_TOOL_NAME) from exc
    return payload.get("audio"), len(graph_chars)


async def resolve_xai_tts_execution_plan(tenant_id: str | None) -> XAITTSExecutionPlan:
    """Capture exact xAI billing identity and pricing before provider dispatch."""
    if not tenant_id:
        raise ToolError("Tenant context is required to attribute xAI TTS spend.", tool_name=_TOOL_NAME)
    try:
        credentials = await resolve_tenant_litellm_credentials(tenant_id, XAI_TTS_MODEL)
    except RuntimeError as exc:
        raise ToolError(redact_text(str(exc)), tool_name=_TOOL_NAME) from exc

    api_key = credentials.params.get("api_key")
    if not isinstance(api_key, str) or not api_key:
        raise ToolError("xAI API key is required to generate podcast audio.", tool_name=_TOOL_NAME)
    if not credentials.billing_scope_id or not credentials.credential_version_id:
        raise ToolError(
            "xAI TTS billing identity is unavailable; no provider request was sent.",
            tool_name=_TOOL_NAME,
        )
    effective_at = datetime.now(timezone.utc)
    try:
        rate_card = code_catalog_rate_card(model=XAI_TTS_MODEL, provider="xai", operation=XAI_TTS_OPERATION)
    except (ProviderRateCardStoreError, RuntimeError, ValueError) as exc:
        logger.error(
            "Authoritative xAI TTS pricing could not be captured",
            event="podcast_episode.tts_pricing_unavailable",
            data={"tenant_id": tenant_id, "error_type": type(exc).__name__},
        )
        raise ToolError(
            "Authoritative xAI TTS pricing is unavailable; no provider request was sent.",
            tool_name=_TOOL_NAME,
        ) from exc
    if rate_card is None:
        raise ToolError(
            "Authoritative xAI TTS pricing is unavailable; no provider request was sent.",
            tool_name=_TOOL_NAME,
        )

    return XAITTSExecutionPlan(
        api_key=api_key,
        installation_id=None,
        billing_scope_id=credentials.billing_scope_id,
        credential_version_id=credentials.credential_version_id,
        effective_at=effective_at,
        rate_card=rate_card,
    )


async def synthesize_xai_tts_segment(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    text: str,
    voice_id: str,
    language: str,
    tenant_id: str | None = None,
    usage_context: LLMUsageContext | None = None,
    usage_event_key: str | None = None,
    execution_plan: XAITTSExecutionPlan | None = None,
) -> bytes:
    """Send one paid xAI TTS request and durably settle its exact charge."""
    effective_tenant_id = tenant_id or get_tenant_id()
    if not effective_tenant_id:
        raise ToolError("Tenant context is required to attribute xAI TTS spend.", tool_name=_TOOL_NAME)
    plan = execution_plan or await resolve_xai_tts_execution_plan(effective_tenant_id)
    if api_key != plan.api_key:
        raise ToolError("xAI TTS credentials changed before provider dispatch.", tool_name=_TOOL_NAME)
    effective_usage_event_key = usage_event_key or f"xai_tts:{uuid.uuid4().hex}"
    request_body = {
        "text": text,
        "voice_id": voice_id,
        "language": language,
        "with_timestamps": True,
        "output_format": {"codec": "mp3", "sample_rate": 24000, "bit_rate": 128000},
    }
    provider_dispatch_attempt = await arm_provider_dispatch_accounting(
        context=usage_context,
        tenant_id=effective_tenant_id,
        model=XAI_TTS_MODEL,
        usage_event_key=effective_usage_event_key,
        operation=XAI_TTS_OPERATION,
        charge_plan=ProviderChargePlan(
            installation_id=plan.installation_id,
            billing_scope_id=plan.billing_scope_id,
            credential_version_id=plan.credential_version_id,
            provider="xai",
            operation=XAI_TTS_OPERATION,
            effective_at=plan.effective_at,
            request_dimensions={},
            rate_card=plan.rate_card,
        ),
        request_params={"model": XAI_TTS_MODEL, **request_body},
    )

    if provider_dispatch_attempt is None:
        raise LLMUsageAccountingError("xAI TTS requires an enrolled dispatch attempt")

    async def _dispatch_and_settle() -> bytes:
        try:
            response = await client.post(
                XAI_TTS_URL,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=request_body,
            )
        except httpx.RequestError as exc:
            await record_provider_dispatch_unknown(provider_dispatch_attempt, reason=type(exc).__name__)
            raise
        if response.status_code != 200:
            if response.status_code in {401, 403}:
                await cancel_provider_dispatch_attempt(provider_dispatch_attempt, any_phase=True)
            else:
                await record_provider_dispatch_unknown(provider_dispatch_attempt, reason=f"http_{response.status_code}")
            raise ToolError(
                f"xAI TTS request failed with status {response.status_code}.",
                tool_name=_TOOL_NAME,
                is_retryable=response.status_code in {429, 500, 503},
            )

        try:
            encoded_audio, character_count = _metered_audio_payload(response)
        except ToolError:
            await record_provider_dispatch_unknown(provider_dispatch_attempt, reason="tts_response_unmetered")
            raise

        charge = plan.price_character_count(character_count)
        recorded = await record_llm_usage_event(
            tenant_id=effective_tenant_id,
            context=usage_context or LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME),
            model=XAI_TTS_MODEL,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            input_cost_usd=charge.total,
            total_cost_usd=charge.total,
            pricing_version=plan.rate_card.source_version,
            pricing_basis={
                "model_name": XAI_TTS_MODEL,
                "provider": "xai",
                "operation": XAI_TTS_OPERATION,
                "pricing_source": "provider_rate_card",
                "rate_card_id": plan.rate_card.rate_card_id,
                "rate_card_source": plan.rate_card.source,
                "rate_card_digest": plan.rate_card.digest,
                "cost_source": "published_rate",
            },
            usage_event_key=effective_usage_event_key,
            success=True,
            metadata={"operation": XAI_TTS_OPERATION, XAI_TTS_METER: character_count},
            execution_charge=charge,
            installation_id=plan.installation_id,
            billing_scope_id=plan.billing_scope_id,
            credential_version_id=plan.credential_version_id,
            rate_card_id=plan.rate_card.rate_card_id,
            provider_dispatch_attempt=provider_dispatch_attempt,
        )
        if not recorded:
            raise LLMUsageAccountingError("xAI TTS execution spend could not be durably recorded")

        try:
            if not isinstance(encoded_audio, str):
                raise TypeError
            audio = base64.b64decode(encoded_audio, validate=True)
        except (TypeError, ValueError, binascii.Error) as exc:
            raise ToolError("xAI TTS returned invalid audio.", tool_name=_TOOL_NAME) from exc
        if not audio:
            raise ToolError("xAI TTS returned empty audio.", tool_name=_TOOL_NAME)
        return audio

    return await await_cancellation_safe(_dispatch_and_settle())
