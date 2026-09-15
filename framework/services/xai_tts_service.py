"""Exact-pricing dispatch and settlement for xAI text-to-speech."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import uuid

import httpx

from framework.billing.execution_charges import ExecutionCharge, as_estimated_ceiling
from framework.billing.provider_dispatch_attempt import cancel_provider_dispatch_attempt
from framework.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateCardStoreError,
    get_effective_rate_card,
    price_provider_rate_card,
)
from framework.context.tool_context import get_tenant_id
from framework.control_database import ControlDatabaseError, configured_installation_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import (
    LLMUsageAccountingError,
    ProviderChargePlan,
    arm_provider_dispatch_accounting,
    record_llm_usage_event,
)
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext
from framework.security.redaction import redact_text
from framework.services.tenant_llm_service import resolve_tenant_litellm_credentials
from framework.utils.async_tasks import await_cancellation_safe

logger = get_logger()

XAI_TTS_URL = "https://api.x.ai/v1/tts"
XAI_TTS_MODEL = "xai/tts"
XAI_TTS_OPERATION = "tts"
XAI_TTS_METER = "input_characters"
_TOOL_NAME = "create_podcast_episode"


@dataclass(frozen=True, slots=True)
class XAITTSExecutionPlan:
    """Immutable billing identity and rate card captured before xAI dispatch."""

    api_key: str
    installation_id: str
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

    def price_ceiling_for_text(self, text: str) -> ExecutionCharge:
        """Bound a billed-but-unreadable response by the text we submitted.

        xAI meters ``input_characters``. The authoritative count is the
        provider's own grapheme list, but the request body is a conservative
        stand-in for it: a grapheme cluster never spans fewer code points than
        one, so ``len(text)`` cannot under-count what we sent.
        """
        return as_estimated_ceiling(self.price_character_count(len(text)))


def _timestamped_audio(response: httpx.Response) -> tuple[bytes, int]:
    try:
        payload = response.json()
        encoded_audio = payload["audio"]
        graph_chars = payload["audio_timestamps"]["graph_chars"]
        if (
            not isinstance(encoded_audio, str)
            or not isinstance(graph_chars, list)
            or not all(isinstance(character, str) for character in graph_chars)
        ):
            raise TypeError
        audio = base64.b64decode(encoded_audio, validate=True)
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise ToolError(
            "xAI TTS response omitted authoritative character metering.",
            tool_name=_TOOL_NAME,
        ) from exc
    return audio, len(graph_chars)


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
        installation_id = configured_installation_id()
        rate_card = await get_effective_rate_card(
            provider="xai",
            billing_scope_id=credentials.billing_scope_id,
            effective_at=effective_at,
        )
    except (ControlDatabaseError, ProviderRateCardStoreError, RuntimeError, ValueError) as exc:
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
        installation_id=installation_id,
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
    provider_dispatch_attempt = await arm_provider_dispatch_accounting(
        context=usage_context,
        tenant_id=effective_tenant_id,
        model=XAI_TTS_MODEL,
        usage_event_key=effective_usage_event_key,
        budget_reservations=None,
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
        request_params={
            "model": XAI_TTS_MODEL,
            "text": text,
            "voice_id": voice_id,
            "language": language,
            "with_timestamps": True,
            "output_format": {"codec": "mp3", "sample_rate": 24000, "bit_rate": 128000},
        },
    )

    async def _dispatch_and_settle() -> bytes:
        response = await client.post(
            XAI_TTS_URL,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "text": text,
                "voice_id": voice_id,
                "language": language,
                "with_timestamps": True,
                "output_format": {"codec": "mp3", "sample_rate": 24000, "bit_rate": 128000},
            },
        )
        if response.status_code != 200:
            if provider_dispatch_attempt is not None and response.status_code in {401, 403}:
                await cancel_provider_dispatch_attempt(provider_dispatch_attempt, any_phase=True)
            raise ToolError(
                f"xAI TTS request failed with status {response.status_code}.",
                tool_name=_TOOL_NAME,
                is_retryable=response.status_code in {429, 500, 503},
            )

        async def _settle(charge: ExecutionCharge, *, character_count: int) -> None:
            estimated = charge.source == "estimated_ceiling"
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
                    "cost_source": "submitted_text_ceiling" if estimated else "published_rate",
                },
                usage_event_key=effective_usage_event_key,
                success=not estimated,
                error_type="XAITTSResponseUnreadable" if estimated else None,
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
            audio, character_count = _timestamped_audio(response)
        except ToolError:
            # xAI answered 200 and has already been paid. Land the ceiling
            # before surfacing the unreadable response, or the spend is lost.
            logger.error(
                "xAI TTS returned a billed response we could not meter; recording a ceiling charge",
                event="podcast_episode.tts_response_unreadable",
                data={"tenant_id": effective_tenant_id, "usage_event_key": effective_usage_event_key},
            )
            await _settle(plan.price_ceiling_for_text(text), character_count=len(text))
            raise

        await _settle(plan.price_character_count(character_count), character_count=character_count)
        if not audio:
            raise ToolError("xAI TTS returned empty audio.", tool_name=_TOOL_NAME)
        return audio

    return await await_cancellation_safe(_dispatch_and_settle())
