import asyncio
import base64
from datetime import datetime, timezone
from decimal import Decimal
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from artifacts.podcast_episode import audio as podcast_audio
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from framework.exceptions import ToolError
from framework.llm import litellm_service
from framework.llm.litellm_service import LLMUsageAccountingError
from framework.observability.usage_context import LLMUsageContext
from framework.services import xai_tts_service
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials


def _tts_rate_card() -> ProviderRateCard:
    return ProviderRateCard(
        rate_card_id="provider-rate-card:catalog:test:xai",
        billing_scope_id=None,
        provider="xai",
        source="model_catalog",
        source_version="catalog:test",
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=(
            ProviderRateEntry(
                model="xai/tts",
                operation="tts",
                meter="input_characters",
                unit="character",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("15"),
                dimensions={},
            ),
        ),
    )


def _tts_execution_plan() -> xai_tts_service.XAITTSExecutionPlan:
    return xai_tts_service.XAITTSExecutionPlan(
        api_key="xai-key",
        installation_id="00000000-0000-4000-8000-000000000001",
        billing_scope_id="billing-scope-xai",
        credential_version_id="credential-version-xai",
        effective_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
        rate_card=_tts_rate_card(),
    )


def _tts_response(*, audio: bytes, graph_chars: list[str], status_code: int = 200):
    return SimpleNamespace(
        status_code=status_code,
        json=lambda: {
            "audio": base64.b64encode(audio).decode(),
            "audio_timestamps": {"graph_chars": graph_chars},
        },
    )


@pytest.fixture(autouse=True)
def _stub_tts_provider_dispatch_accounting(monkeypatch):
    monkeypatch.setattr(xai_tts_service, "arm_provider_dispatch_accounting", AsyncMock(return_value=None))
    monkeypatch.setattr(xai_tts_service, "cancel_provider_dispatch_attempt", AsyncMock())


@pytest.mark.asyncio
async def test_xai_tts_capture_rejects_missing_billing_identity_before_rate_card_lookup(monkeypatch):
    get_rate_card = MagicMock()
    monkeypatch.setattr(
        xai_tts_service,
        "resolve_tenant_litellm_credentials",
        AsyncMock(return_value=ResolvedLiteLLMCredentials(params={"api_key": "xai-key"})),
    )
    monkeypatch.setattr(xai_tts_service, "code_catalog_rate_card", get_rate_card)

    with pytest.raises(ToolError, match="billing identity"):
        await xai_tts_service.resolve_xai_tts_execution_plan("tenant-a")

    get_rate_card.assert_not_called()


@pytest.mark.asyncio
async def test_xai_tts_capture_rejects_unreadable_rate_card_before_provider_request(monkeypatch):
    from framework.billing.provider_rate_cards import ProviderRateCardStoreError

    get_rate_card = MagicMock(side_effect=ProviderRateCardStoreError("xAI rate card could not be loaded"))
    monkeypatch.setattr(
        xai_tts_service,
        "resolve_tenant_litellm_credentials",
        AsyncMock(
            return_value=ResolvedLiteLLMCredentials(
                params={"api_key": "xai-key"},
                billing_scope_id="billing-scope-xai",
                credential_version_id="credential-version-xai",
                pricing_authorization="standard_list",
            )
        ),
    )
    monkeypatch.setattr(xai_tts_service, "code_catalog_rate_card", get_rate_card)

    with pytest.raises(ToolError, match="pricing is unavailable"):
        await xai_tts_service.resolve_xai_tts_execution_plan("tenant-a")

    get_rate_card.assert_called_once()


@pytest.mark.asyncio
async def test_xai_tts_credential_resolution_errors_redact_secrets(monkeypatch):
    secret = "sk-xai-secret-1234567890"  # pragma: allowlist secret
    monkeypatch.setattr(
        xai_tts_service,
        "resolve_tenant_litellm_credentials",
        AsyncMock(side_effect=RuntimeError(f"credential lookup failed api_key={secret}")),
    )

    with pytest.raises(ToolError) as exc:
        await xai_tts_service.resolve_xai_tts_execution_plan("tenant-a")

    assert secret not in str(exc.value)
    assert "api_key=[REDACTED]" in str(exc.value)


@pytest.mark.asyncio
async def test_xai_tts_capture_failure_prevents_provider_dispatch(monkeypatch):
    client = SimpleNamespace(post=AsyncMock())
    record_usage = AsyncMock()
    monkeypatch.setattr(
        xai_tts_service,
        "resolve_xai_tts_execution_plan",
        AsyncMock(side_effect=ToolError("Authoritative xAI TTS pricing is unavailable.", tool_name="podcast_episode")),
    )
    monkeypatch.setattr(xai_tts_service, "record_llm_usage_event", record_usage)

    with pytest.raises(ToolError, match="Authoritative xAI TTS pricing is unavailable"):
        await xai_tts_service.synthesize_xai_tts_segment(
            client,
            api_key="xai-key",
            text="This must not be sent.",
            voice_id="ara",
            language="en",
            tenant_id="tenant-a",
        )

    client.post.assert_not_awaited()
    record_usage.assert_not_awaited()


@pytest.mark.asyncio
async def test_xai_tts_uses_provider_character_meter_and_persists_exact_charge(monkeypatch):
    events: list[str] = []
    posted: dict[str, object] = {}
    original_price = xai_tts_service.price_provider_rate_card
    text = "A🌊e\N{COMBINING ACUTE ACCENT}"

    def price(**kwargs):
        events.append("price")
        return original_price(**kwargs)

    async def post(_url, **kwargs):
        events.append("http")
        posted.update(kwargs)
        return _tts_response(audio=b"mp3-audio", graph_chars=["A", "🌊", "é"])

    recorded: LlmUsageOutboxPayload | None = None

    async def enqueue_usage(**kwargs):
        nonlocal recorded
        events.append("persist")
        recorded = LlmUsageOutboxPayload.decode(kwargs["payload"])
        return True

    monkeypatch.setattr(xai_tts_service, "price_provider_rate_card", price)
    monkeypatch.setattr(litellm_service, "_enqueue_llm_usage_event_payload", enqueue_usage)
    usage_context = LLMUsageContext(
        agent_id="agent-a",
        conversation_id="conv-a",
        call_id="call-a",
    )

    audio = await xai_tts_service.synthesize_xai_tts_segment(
        SimpleNamespace(post=post),
        api_key="xai-key",
        text=text,
        voice_id="ara",
        language="en",
        tenant_id="tenant-a",
        usage_context=usage_context,
        usage_event_key="xai_tts:test:segment:0:dispatch-a",
        execution_plan=_tts_execution_plan(),
    )

    assert audio == b"mp3-audio"
    assert events == ["http", "price", "persist"]
    assert posted["json"]["text"] == text
    assert posted["json"]["with_timestamps"] is True
    assert recorded is not None
    charge = recorded.execution_charge
    assert charge is not None
    assert len(text) == 4
    assert charge.lines[0].quantity == Decimal("3")
    assert charge.lines[0].meter == "input_characters"
    assert charge.total == Decimal("0.000045")
    assert recorded.input_cost_usd == Decimal("0.000045")
    assert recorded.total_cost_usd == Decimal("0.000045")
    assert recorded.installation_id == "00000000-0000-4000-8000-000000000001"
    assert recorded.billing_scope_id == "billing-scope-xai"
    assert recorded.credential_version_id == "credential-version-xai"
    assert recorded.rate_card_id == "provider-rate-card:catalog:test:xai"
    assert recorded.usage_event_key == "xai_tts:test:segment:0:dispatch-a"
    assert recorded.agent_id == usage_context.agent_id
    assert recorded.conversation_id == usage_context.conversation_id
    assert recorded.call_id == usage_context.call_id


@pytest.mark.asyncio
async def test_xai_tts_arms_durable_dispatch_before_paid_http_and_finalizes_with_usage(monkeypatch):
    events: list[str] = []
    attempt = SimpleNamespace(outbox_id="dispatch-attempt-a", tenant_id="tenant-a")

    async def arm(**_kwargs):
        events.append("arm")
        return attempt

    async def post(_url, **_kwargs):
        events.append("http")
        return _tts_response(audio=b"paid-audio", graph_chars=list("Paid request"))

    recorded: dict[str, object] = {}

    async def record_usage(**kwargs):
        events.append("persist")
        recorded.update(kwargs)
        return True

    monkeypatch.setattr(xai_tts_service, "arm_provider_dispatch_accounting", arm)
    monkeypatch.setattr(xai_tts_service, "record_llm_usage_event", record_usage)

    await xai_tts_service.synthesize_xai_tts_segment(
        SimpleNamespace(post=post),
        api_key="xai-key",
        text="Paid request",
        voice_id="ara",
        language="en",
        tenant_id="tenant-a",
        usage_event_key="xai_tts:test:dispatch-attempt",
        execution_plan=_tts_execution_plan(),
    )

    assert events == ["arm", "http", "persist"]
    assert recorded["provider_dispatch_attempt"] is attempt


@pytest.mark.asyncio
async def test_xai_tts_http_failure_records_no_successful_execution_spend(monkeypatch):
    record_usage = AsyncMock()
    attempt = SimpleNamespace(outbox_id="dispatch-1", tenant_id="tenant-a")
    cancel = AsyncMock()
    monkeypatch.setattr(xai_tts_service, "record_llm_usage_event", record_usage)
    monkeypatch.setattr(xai_tts_service, "arm_provider_dispatch_accounting", AsyncMock(return_value=attempt))
    monkeypatch.setattr(xai_tts_service, "cancel_provider_dispatch_attempt", cancel)
    client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(status_code=503, content=b"provider failure")))

    with pytest.raises(ToolError, match="xAI TTS request failed with status 503"):
        await xai_tts_service.synthesize_xai_tts_segment(
            client,
            api_key="xai-key",
            text="Provider failure",
            voice_id="ara",
            language="en",
            tenant_id="tenant-a",
            execution_plan=_tts_execution_plan(),
        )

    record_usage.assert_not_awaited()
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_xai_tts_authentication_rejection_removes_nonbillable_dispatch_attempt(monkeypatch):
    attempt = SimpleNamespace(outbox_id="dispatch-1", tenant_id="tenant-a")
    cancel = AsyncMock()
    monkeypatch.setattr(xai_tts_service, "arm_provider_dispatch_accounting", AsyncMock(return_value=attempt))
    monkeypatch.setattr(xai_tts_service, "cancel_provider_dispatch_attempt", cancel)
    client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(status_code=401, content=b"unauthorized")))

    with pytest.raises(ToolError, match="xAI TTS request failed with status 401"):
        await xai_tts_service.synthesize_xai_tts_segment(
            client,
            api_key="xai-key",
            text="Authentication failure",
            voice_id="ara",
            language="en",
            tenant_id="tenant-a",
            execution_plan=_tts_execution_plan(),
        )

    cancel.assert_awaited_once_with(attempt, any_phase=True)


@pytest.mark.asyncio
async def test_xai_tts_accounting_failure_after_http_fails_instead_of_returning_audio(monkeypatch):
    monkeypatch.setattr(
        xai_tts_service,
        "record_llm_usage_event",
        AsyncMock(side_effect=LLMUsageAccountingError("usage write failed")),
    )
    client = SimpleNamespace(
        post=AsyncMock(return_value=_tts_response(audio=b"paid-audio", graph_chars=list("Paid request")))
    )

    with pytest.raises(LLMUsageAccountingError, match="usage write failed"):
        await xai_tts_service.synthesize_xai_tts_segment(
            client,
            api_key="xai-key",
            text="Paid request",
            voice_id="ara",
            language="en",
            tenant_id="tenant-a",
            execution_plan=_tts_execution_plan(),
        )

    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_xai_tts_cancellation_during_http_waits_for_response_and_spend_persistence(monkeypatch):
    request_started = asyncio.Event()
    finish_request = asyncio.Event()
    request_interrupted = False
    record_usage = AsyncMock(return_value=True)

    async def post(*_args, **_kwargs):
        nonlocal request_interrupted
        request_started.set()
        try:
            await finish_request.wait()
        except asyncio.CancelledError:
            request_interrupted = True
            raise
        return _tts_response(audio=b"paid-audio", graph_chars=list("Paid request"))

    monkeypatch.setattr(xai_tts_service, "record_llm_usage_event", record_usage)
    task = asyncio.create_task(
        xai_tts_service.synthesize_xai_tts_segment(
            SimpleNamespace(post=post),
            api_key="xai-key",
            text="Paid request",
            voice_id="ara",
            language="en",
            tenant_id="tenant-a",
            execution_plan=_tts_execution_plan(),
        )
    )

    await request_started.wait()
    task.cancel()
    await asyncio.sleep(0)
    finish_request.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert request_interrupted is False
    record_usage.assert_awaited_once()


@pytest.mark.asyncio
async def test_xai_tts_cancellation_after_http_200_waits_for_spend_persistence(monkeypatch):
    accounting_started = asyncio.Event()
    finish_accounting = asyncio.Event()
    accounting_finished = asyncio.Event()
    accounting_interrupted = False

    async def record_usage(**_kwargs):
        nonlocal accounting_interrupted
        accounting_started.set()
        try:
            await finish_accounting.wait()
        except asyncio.CancelledError:
            accounting_interrupted = True
            raise
        accounting_finished.set()
        return True

    monkeypatch.setattr(xai_tts_service, "record_llm_usage_event", record_usage)
    task = asyncio.create_task(
        xai_tts_service.synthesize_xai_tts_segment(
            SimpleNamespace(
                post=AsyncMock(return_value=_tts_response(audio=b"paid-audio", graph_chars=list("Paid request")))
            ),
            api_key="xai-key",
            text="Paid request",
            voice_id="ara",
            language="en",
            tenant_id="tenant-a",
            execution_plan=_tts_execution_plan(),
        )
    )

    await accounting_started.wait()
    task.cancel()
    await asyncio.sleep(0)
    finish_accounting.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert accounting_finished.is_set()
    assert accounting_interrupted is False


@pytest.mark.asyncio
async def test_xai_tts_empty_http_200_records_spend_before_rejecting_audio(monkeypatch):
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(xai_tts_service, "record_llm_usage_event", record_usage)

    with pytest.raises(ToolError, match="xAI TTS returned empty audio"):
        await xai_tts_service.synthesize_xai_tts_segment(
            SimpleNamespace(
                post=AsyncMock(return_value=_tts_response(audio=b"", graph_chars=list("Billable empty response")))
            ),
            api_key="xai-key",
            text="Billable empty response",
            voice_id="ara",
            language="en",
            tenant_id="tenant-a",
            execution_plan=_tts_execution_plan(),
        )

    record_usage.assert_awaited_once()
    assert record_usage.await_args.kwargs["execution_charge"].total == Decimal("0.000345")


def test_stitch_mp3_segments_adds_pause_between_segments_only(monkeypatch):
    class FakeAudioSegment:
        fade_out_calls: list[tuple[int, int]] = []

        def __init__(self, duration_ms: int):
            self.duration_ms = duration_ms

        @classmethod
        def empty(cls):
            return cls(0)

        @classmethod
        def silent(cls, *, duration: int):
            return cls(duration)

        @classmethod
        def from_file(cls, *_args, **_kwargs):
            return cls(1000)

        def __add__(self, other):
            return FakeAudioSegment(self.duration_ms + other.duration_ms)

        def __len__(self):
            return self.duration_ms

        def fade_in(self, _duration):
            return self

        def fade_out(self, duration):
            FakeAudioSegment.fade_out_calls.append((self.duration_ms, duration))
            return self

        def export(self, output, **_kwargs):
            output.write(b"stitched")
            return output

    monkeypatch.setitem(sys.modules, "pydub", SimpleNamespace(AudioSegment=FakeAudioSegment))
    monkeypatch.setattr(podcast_audio, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")

    audio, duration_seconds = podcast_audio.stitch_mp3_segments([b"first", b"second"])

    assert audio == b"stitched"
    assert duration_seconds == 2.35
    assert FakeAudioSegment.fade_out_calls == [(2350, 220)]


async def test_synthesize_segments_cancels_siblings_on_first_failure(monkeypatch):
    started: list[str] = []
    cancelled: list[str] = []

    async def fake_synthesize(_client, *, text: str, **_kwargs):
        started.append(text)
        if text == "fail":
            raise ToolError("xAI TTS request failed", tool_name="podcast_episode")
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(text)
            raise
        return b"late"

    monkeypatch.setattr(podcast_audio, "synthesize_xai_tts_segment", fake_synthesize)

    content = {
        "script": [
            {"text": "fail", "voice_id": "ara"},
            {"text": "slow-1", "voice_id": "rex"},
            {"text": "slow-2", "voice_id": "ara"},
        ]
    }

    with pytest.raises(ToolError, match="xAI TTS request failed"):
        await podcast_audio.synthesize_segments(
            content,
            execution_plan=_tts_execution_plan(),
            language="en",
            tenant_id="tenant-a",
            usage_context=LLMUsageContext(conversation_id="conv-a", call_id="call-a"),
            usage_event_key_prefix="xai_tts:artifact-a:call-a",
        )

    assert "fail" in started
    assert cancelled


async def test_synthesize_segments_assigns_unique_usage_event_key_per_dispatch(monkeypatch):
    usage_event_keys: list[str] = []

    async def fake_synthesize(_client, *, usage_event_key: str, **_kwargs):
        usage_event_keys.append(usage_event_key)
        return b"audio"

    monkeypatch.setattr(podcast_audio, "synthesize_xai_tts_segment", fake_synthesize)

    content = {
        "script": [
            {"text": "first", "voice_id": "ara"},
            {"text": "second", "voice_id": "rex"},
        ]
    }

    chunks = await podcast_audio.synthesize_segments(
        content,
        execution_plan=_tts_execution_plan(),
        language="en",
        tenant_id="tenant-a",
        usage_context=LLMUsageContext(conversation_id="conv-a", call_id="call-a"),
        usage_event_key_prefix="xai_tts:artifact-a:call-a",
    )

    assert chunks == [b"audio", b"audio"]
    assert len(set(usage_event_keys)) == 2
    assert any(key.startswith("xai_tts:artifact-a:call-a:segment:0:") for key in usage_event_keys)
    assert any(key.startswith("xai_tts:artifact-a:call-a:segment:1:") for key in usage_event_keys)


@pytest.mark.asyncio
async def test_xai_tts_malformed_but_billed_response_still_lands_a_ceiling_charge(monkeypatch):
    """xAI answered 200 and was paid; an unreadable body must not erase the spend."""
    events: list[str] = []
    text = "A🌊e\N{COMBINING ACUTE ACCENT}"

    async def post(_url, **_kwargs):
        events.append("http")
        return SimpleNamespace(status_code=200, json=lambda: {"audio": "not-base64!!", "audio_timestamps": {}})

    recorded: LlmUsageOutboxPayload | None = None

    async def enqueue_usage(**kwargs):
        nonlocal recorded
        events.append("persist")
        recorded = LlmUsageOutboxPayload.decode(kwargs["payload"])
        return True

    monkeypatch.setattr(litellm_service, "_enqueue_llm_usage_event_payload", enqueue_usage)

    with pytest.raises(ToolError, match="omitted authoritative character metering"):
        await xai_tts_service.synthesize_xai_tts_segment(
            SimpleNamespace(post=post),
            api_key="xai-key",
            text=text,
            voice_id="ara",
            language="en",
            tenant_id="tenant-a",
            usage_event_key="xai_tts:test:unreadable",
            execution_plan=_tts_execution_plan(),
        )

    assert events == ["http", "persist"]
    assert recorded is not None
    charge = recorded.execution_charge
    assert charge is not None
    assert charge.source == "estimated_ceiling"
    # Priced on the four code points we submitted, not the three graphemes we
    # never got to read back — the ceiling may over-report, never under-report.
    assert charge.lines[0].quantity == Decimal("4")
    assert charge.total == Decimal("0.00006")
    assert recorded.total_cost_usd == Decimal("0.00006")
    assert recorded.success is False
    assert recorded.error_type == "XAITTSResponseUnreadable"
    assert recorded.rate_card_id == "provider-rate-card:catalog:test:xai"
    assert recorded.pricing_basis["cost_source"] == "submitted_text_ceiling"
