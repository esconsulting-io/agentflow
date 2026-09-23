import asyncio
import base64
from datetime import datetime, timezone
from decimal import Decimal
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.artifacts.defaults import get_artifact_default
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from framework.exceptions import ToolError
from framework.llm import litellm_service
from framework.llm.litellm_service import LLMUsageAccountingError
from framework.observability.usage_context import LLMUsageContext
from framework.services import xai_tts_service
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import podcast_episode as podcast_module

_RUNTIME = build_tool_runtime_context(
    call_id="call_podcast_episode",
    conversation_id="conv_1",
    message_id="msg_1",
    agent_id="agent-a",
    tenant_id="tenant-a",
    user_id="auth0|user",
)


def _script_content(script_model: str = "xai/grok-4.3") -> dict[str, object]:
    return {
        "title": "Renewal Briefing",
        "description": "A quick account recap.",
        "source_summary": "Built from account notes.",
        "hosts": ["Maya", "Noah"],
        "script": [
            {"speaker": "A", "speaker_name": "Maya", "text": "Here is the setup.", "voice_id": "ara"},
            {"speaker": "B", "speaker_name": "Noah", "text": "Here is the next move.", "voice_id": "rex"},
        ],
        "ai_disclosure": "AI-generated audio.",
        "audio_file_id": None,
        "audio_filename": None,
        "audio_content_type": "audio/mpeg",
        "duration_seconds": None,
        "size_bytes": None,
        "script_model": script_model,
        "tts_provider": "xai",
        "voice_a_id": "ara",
        "voice_b_id": "rex",
    }


async def _collect(generator):
    return [item async for item in generator]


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


def _tts_execution_plan() -> podcast_module._XAITTSExecutionPlan:
    return podcast_module._XAITTSExecutionPlan(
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
        await podcast_module._resolve_xai_tts_execution_plan("tenant-a")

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
    monkeypatch.setattr(xai_tts_service, "configured_installation_id", lambda: "installation-test")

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
        AsyncMock(
            side_effect=ToolError("Authoritative xAI TTS pricing is unavailable.", tool_name="create_podcast_episode")
        ),
    )
    monkeypatch.setattr(xai_tts_service, "record_llm_usage_event", record_usage)

    with pytest.raises(ToolError, match="Authoritative xAI TTS pricing is unavailable"):
        await podcast_module._synthesize_segment(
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

    audio = await podcast_module._synthesize_segment(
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

    await podcast_module._synthesize_segment(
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
        await podcast_module._synthesize_segment(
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
        await podcast_module._synthesize_segment(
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
        await podcast_module._synthesize_segment(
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
        podcast_module._synthesize_segment(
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
        podcast_module._synthesize_segment(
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
        await podcast_module._synthesize_segment(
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


def test_podcast_tool_progress_updates_match_artifact_contract():
    artifact_default = get_artifact_default("podcast_episode")

    assert artifact_default is not None
    assert artifact_default.progress_updates == podcast_module._PODCAST_EPISODE_PROGRESS_UPDATES


async def test_create_podcast_episode_streams_progress_and_saves_audio(monkeypatch):
    created_artifact = SimpleNamespace(id="art_podcast_1")
    captured_generate: dict[str, object] = {}

    async def generate_script(**kwargs):
        captured_generate.update(kwargs)
        return _script_content()

    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "get_user_id", lambda: "auth0|user")
    monkeypatch.setattr(podcast_module, "get_agent_id", lambda: "agent-a")
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")

    with (
        patch.object(
            podcast_module.ArtifactService,
            "create_artifact",
            new=AsyncMock(return_value=created_artifact),
        ) as create_artifact,
        patch.object(
            podcast_module.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=SimpleNamespace(id="art_podcast_1")),
        ) as update_state,
        patch.object(podcast_module.ArtifactService, "update_artifact_content", new=AsyncMock()) as update_content,
        patch.object(podcast_module.ArtifactService, "merge_artifact_content", new=AsyncMock()) as merge_content,
        patch.object(podcast_module, "_generate_script", new=generate_script),
        patch.object(
            podcast_module,
            "_resolve_xai_tts_execution_plan",
            new=AsyncMock(return_value=_tts_execution_plan()),
        ),
        patch.object(
            podcast_module,
            "_synthesize_segments",
            new=AsyncMock(return_value=[b"mp3-a", b"mp3-b"]),
        ) as synthesize_segments,
        patch.object(podcast_module, "_stitch_mp3_segments", return_value=(b"stitched-mp3", 143.2)),
        patch.object(
            podcast_module,
            "ingest_bytes",
            new=AsyncMock(
                return_value={
                    "file_id": "file-podcast",
                    "name": "Renewal-Briefing.mp3",
                    "size": 2048,
                    "content_type": "audio/mpeg",
                }
            ),
        ) as ingest_bytes,
    ):
        streamed = await _collect(
            podcast_module.create_podcast_episode(
                brief="Make a podcast",
                duration_minutes=2,
                runtime=_RUNTIME,
            )
        )

    progress_events = [item for item in streamed if item.get("type") == "artifact_progress"]
    assert [event["phase"] for event in progress_events] == [
        "script",
        "voiceover",
        "stitching",
        "saving",
        "ready",
    ]
    assert [event["status"] for event in progress_events] == [
        "Writing the episode script...",
        "Recording the voiceover...",
        "Stitching the audio...",
        "Saving the MP3...",
        "Podcast episode ready.",
    ]
    assert streamed[-1] == {
        "type": "podcast_episode_result",
        "artifact_ids": ["art_podcast_1"],
        "title": "Renewal Briefing",
        "audio_file_id": "file-podcast",
        "duration_seconds": 143.2,
    }
    assert captured_generate["script_model"] == "xai/grok-4.3"
    assert captured_generate["allow_model_policy_fallback"] is True
    assert captured_generate["duration_minutes"] == 2.0
    assert captured_generate["voice_a_id"] == "ara"
    assert captured_generate["voice_b_id"] == "rex"
    assert synthesize_segments.await_args.kwargs["execution_plan"] == _tts_execution_plan()
    assert synthesize_segments.await_args.kwargs["tenant_id"] == "tenant-a"
    usage_context = synthesize_segments.await_args.kwargs["usage_context"]
    assert usage_context.agent_id == "agent-a"
    assert usage_context.conversation_id == "conv_1"
    assert usage_context.call_id == "call_podcast_episode"
    assert synthesize_segments.await_args.kwargs["usage_event_key_prefix"] == (
        "xai_tts:art_podcast_1:call_podcast_episode"
    )

    create_state = create_artifact.await_args.kwargs["state"]
    assert create_state["stream_status"] == "in_progress"
    assert create_state["progress_phase"] == "script"
    assert create_state["status_label"] == "Writing the episode script..."
    assert create_artifact.await_args.kwargs["validate_content"] is False

    script_content = update_content.await_args_list[-1].args[1]
    audio_content_delta = merge_content.await_args_list[-1].args[1]
    assert audio_content_delta["audio_file_id"] == "file-podcast"
    assert audio_content_delta["size_bytes"] == 2048
    merge_content.assert_awaited_once_with(
        "art_podcast_1",
        audio_content_delta,
        "msg_1",
        base_content=script_content,
    )
    ingest_bytes.assert_awaited_once_with(
        content_bytes=b"stitched-mp3",
        filename="Renewal-Briefing.mp3",
        content_type="audio/mpeg",
        agent_id="agent-a",
        conversation_id="conv_1",
        tenant="tenant-a",
        source="podcast_audio",
        uploaded_by_user_id="auth0|user",
        max_size_bytes=25 * 1024 * 1024,
    )
    assert update_state.await_args_list[-1].args[1] == {
        "stream_status": "complete",
        "status_label": None,
        "progress_phase": None,
    }


@pytest.mark.asyncio
async def test_create_podcast_episode_rejects_out_of_range_duration(monkeypatch):
    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "_ensure_audio_backend_available", lambda: None)

    with pytest.raises(Exception, match="duration_minutes must be between 2 and 10"):
        await _collect(
            podcast_module.create_podcast_episode(
                brief="Make a podcast",
                duration_minutes=1,
                runtime=_RUNTIME,
            )
        )


def _schema_enum(schema: dict[str, object], field_name: str) -> list[str]:
    field = schema["properties"][field_name]
    assert isinstance(field, dict)
    if enum := field.get("enum"):
        assert isinstance(enum, list)
        return [str(value) for value in enum]
    for branch in field.get("anyOf", []):
        if isinstance(branch, dict) and branch.get("enum"):
            enum = branch["enum"]
            assert isinstance(enum, list)
            return [str(value) for value in enum]
    raise AssertionError(f"No enum found for {field_name}")


def test_create_podcast_episode_exposes_model_and_voice_dropdown_enums():
    schema = podcast_module.create_podcast_episode.get().input_schema_openai

    assert "xai/grok-4.3" in _schema_enum(schema, "script_model")
    assert _schema_enum(schema, "voice_a_id") == ["eve", "ara", "rex", "sal", "leo"]
    assert _schema_enum(schema, "voice_b_id") == ["eve", "ara", "rex", "sal", "leo"]


async def test_create_podcast_episode_respects_explicit_script_model(monkeypatch):
    captured_generate: dict[str, object] = {}

    async def generate_script(**kwargs):
        captured_generate.update(kwargs)
        return _script_content(script_model="openai/gpt-5.4-mini")

    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")

    with (
        patch.object(
            podcast_module.ArtifactService,
            "create_artifact",
            new=AsyncMock(return_value=SimpleNamespace(id="art_podcast_1")),
        ),
        patch.object(podcast_module.ArtifactService, "update_artifact_state", new=AsyncMock()),
        patch.object(podcast_module.ArtifactService, "update_artifact_content", new=AsyncMock()),
        patch.object(podcast_module.ArtifactService, "merge_artifact_content", new=AsyncMock()),
        patch.object(podcast_module, "_generate_script", new=generate_script),
        patch.object(
            podcast_module,
            "_resolve_xai_tts_execution_plan",
            new=AsyncMock(return_value=_tts_execution_plan()),
        ),
        patch.object(podcast_module, "_synthesize_segments", new=AsyncMock(return_value=[b"mp3-a", b"mp3-b"])),
        patch.object(podcast_module, "_stitch_mp3_segments", return_value=(b"stitched-mp3", 122.0)),
        patch.object(
            podcast_module,
            "ingest_bytes",
            new=AsyncMock(
                return_value={
                    "file_id": "file-podcast",
                    "name": "Renewal-Briefing.mp3",
                    "size": 2048,
                    "content_type": "audio/mpeg",
                }
            ),
        ),
    ):
        await _collect(
            podcast_module.create_podcast_episode(
                brief="Make a podcast",
                script_model="openai/gpt-5.4-mini",
                runtime=_RUNTIME,
            )
        )

    assert captured_generate["script_model"] == "openai/gpt-5.4-mini"
    assert captured_generate["allow_model_policy_fallback"] is False


async def test_generate_script_uses_long_tool_request_timeout(monkeypatch):
    captured_kwargs: dict[str, object] = {}
    script_payload = {
        "title": "Renewal Briefing",
        "description": "A quick account recap.",
        "source_summary": "Built from account notes.",
        "hosts": ["Maya", "Noah"],
        "script": [
            {"speaker": "A", "text": "Here is the setup."},
            {"speaker": "B", "text": "Here is the next move."},
        ],
        "ai_disclosure": "AI-generated audio.",
    }

    async def create_chat_completion(**kwargs):
        captured_kwargs.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(script_payload)))])

    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")

    with (
        patch.object(
            podcast_module.ServiceRegistry,
            "get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch.object(
            podcast_module,
            "resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="xai/grok-4.3")),
        ),
    ):
        generated = await podcast_module._generate_script(
            brief="Make a podcast",
            source_context=None,
            title=None,
            duration_minutes=2,
            style_instruction=None,
            script_model="xai/grok-4.3",
            allow_model_policy_fallback=False,
            voice_a_id="ara",
            voice_b_id="rex",
        )

    assert generated["title"] == "Renewal Briefing"
    assert captured_kwargs["request_timeout"] == podcast_module.LLM_LONG_TOOL_REQUEST_TIMEOUT


async def test_create_podcast_episode_respects_explicit_builtin_voices(monkeypatch):
    captured_generate: dict[str, object] = {}

    async def generate_script(**kwargs):
        captured_generate.update(kwargs)
        return _script_content()

    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")

    with (
        patch.object(
            podcast_module.ArtifactService,
            "create_artifact",
            new=AsyncMock(return_value=SimpleNamespace(id="art_podcast_1")),
        ),
        patch.object(podcast_module.ArtifactService, "update_artifact_state", new=AsyncMock()),
        patch.object(podcast_module.ArtifactService, "update_artifact_content", new=AsyncMock()),
        patch.object(podcast_module.ArtifactService, "merge_artifact_content", new=AsyncMock()),
        patch.object(podcast_module, "_generate_script", new=generate_script),
        patch.object(
            podcast_module,
            "_resolve_xai_tts_execution_plan",
            new=AsyncMock(return_value=_tts_execution_plan()),
        ),
        patch.object(podcast_module, "_synthesize_segments", new=AsyncMock(return_value=[b"mp3-a", b"mp3-b"])),
        patch.object(podcast_module, "_stitch_mp3_segments", return_value=(b"stitched-mp3", 122.0)),
        patch.object(
            podcast_module,
            "ingest_bytes",
            new=AsyncMock(
                return_value={
                    "file_id": "file-podcast",
                    "name": "Renewal-Briefing.mp3",
                    "size": 2048,
                    "content_type": "audio/mpeg",
                }
            ),
        ),
    ):
        await _collect(
            podcast_module.create_podcast_episode(
                brief="Make a podcast",
                voice_a_id="eve",
                voice_b_id="leo",
                runtime=_RUNTIME,
            )
        )

    assert captured_generate["voice_a_id"] == "eve"
    assert captured_generate["voice_b_id"] == "leo"


async def test_create_podcast_episode_rejects_non_exact_voice_id(monkeypatch):
    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")

    with pytest.raises(ToolError, match="Unsupported xAI voice id"):
        await _collect(
            podcast_module.create_podcast_episode(
                brief="Make a podcast",
                voice_a_id="EVE",
                runtime=_RUNTIME,
            )
        )


async def test_create_podcast_episode_rejects_unsupported_script_model(monkeypatch):
    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")

    with pytest.raises(ToolError, match="Unsupported script_model"):
        await _collect(
            podcast_module.create_podcast_episode(
                brief="Make a podcast",
                script_model="grok-4.3",
                runtime=_RUNTIME,
            )
        )


async def test_create_podcast_episode_rejects_unsupported_voice(monkeypatch):
    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")

    with pytest.raises(ToolError, match="Unsupported xAI voice id"):
        await _collect(
            podcast_module.create_podcast_episode(
                brief="Make a podcast",
                voice_a_id="not-a-voice",
                runtime=_RUNTIME,
            )
        )


async def test_create_podcast_episode_marks_partial_artifact_error_when_tts_key_missing(monkeypatch):
    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")

    with (
        patch.object(
            podcast_module.ArtifactService,
            "create_artifact",
            new=AsyncMock(return_value=SimpleNamespace(id="art_podcast_1")),
        ),
        patch.object(
            podcast_module.ArtifactService,
            "update_artifact_state",
            new=AsyncMock(return_value=SimpleNamespace(id="art_podcast_1")),
        ) as update_state,
        patch.object(
            podcast_module.ArtifactService,
            "update_artifact_content",
            new=AsyncMock(return_value=SimpleNamespace(id="art_podcast_1")),
        ),
        patch.object(podcast_module, "_generate_script", new=AsyncMock(return_value=_script_content())),
        patch.object(
            podcast_module,
            "_resolve_xai_tts_execution_plan",
            new=AsyncMock(side_effect=ToolError("xAI API key is required", tool_name="create_podcast_episode")),
        ),
        pytest.raises(ToolError, match="xAI API key is required"),
    ):
        await _collect(
            podcast_module.create_podcast_episode(
                brief="Make a podcast",
                runtime=_RUNTIME,
            )
        )

    assert update_state.await_args_list[-1].args == (
        "art_podcast_1",
        {"stream_status": "error", "status_label": "Podcast generation failed"},
    )


async def test_create_podcast_episode_rejects_missing_ffmpeg_before_artifact(monkeypatch):
    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: None)

    with (
        patch.object(podcast_module.ArtifactService, "create_artifact", new=AsyncMock()) as create_artifact,
        pytest.raises(ToolError, match="requires FFmpeg"),
    ):
        await _collect(
            podcast_module.create_podcast_episode(
                brief="Make a podcast",
                runtime=_RUNTIME,
            )
        )

    create_artifact.assert_not_awaited()


async def test_create_podcast_episode_generator_close_marks_artifact_cancelled(monkeypatch):
    monkeypatch.setattr(podcast_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")
    update_state = AsyncMock()

    with (
        patch.object(
            podcast_module.ArtifactService,
            "create_artifact",
            new=AsyncMock(return_value=SimpleNamespace(id="art_podcast_1")),
        ),
        patch.object(podcast_module.ArtifactService, "update_artifact_state", new=update_state),
    ):
        generator = podcast_module.create_podcast_episode(
            brief="Make a podcast",
            runtime=_RUNTIME,
        )
        first = await generator.__anext__()
        assert first["type"] == "artifact_progress"
        await generator.aclose()

    assert update_state.await_args_list[-1].args[1]["stream_status"] == "cancelled"


def test_script_response_payload_rejects_overlong_tts_turn():
    payload = {
        "title": "Long Episode",
        "description": "Too long.",
        "source_summary": "",
        "hosts": ["A", "B"],
        "ai_disclosure": "AI-generated audio.",
        "script": [{"speaker": "A", "text": "x" * 15001}, {"speaker": "B", "text": "short"}],
    }

    with pytest.raises(ToolError, match="longer than xAI TTS allows"):
        podcast_module._script_response_payload(
            payload,
            title_override=None,
            script_model="xai/grok-4.3",
            voice_a_id="ara",
            voice_b_id="rex",
        )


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
    monkeypatch.setattr(podcast_module, "_resolve_ffmpeg_command", lambda: "/usr/bin/ffmpeg")

    audio, duration_seconds = podcast_module._stitch_mp3_segments([b"first", b"second"])

    assert audio == b"stitched"
    assert duration_seconds == 2.35
    assert FakeAudioSegment.fade_out_calls == [(2350, 220)]


async def test_synthesize_segments_cancels_siblings_on_first_failure(monkeypatch):
    started: list[str] = []
    cancelled: list[str] = []

    async def fake_synthesize(_client, *, text: str, **_kwargs):
        started.append(text)
        if text == "fail":
            raise ToolError("xAI TTS request failed", tool_name="create_podcast_episode")
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(text)
            raise
        return b"late"

    monkeypatch.setattr(podcast_module, "_synthesize_segment", fake_synthesize)

    content = {
        "script": [
            {"text": "fail", "voice_id": "ara"},
            {"text": "slow-1", "voice_id": "rex"},
            {"text": "slow-2", "voice_id": "ara"},
        ]
    }

    with pytest.raises(ToolError, match="xAI TTS request failed"):
        await podcast_module._synthesize_segments(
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

    monkeypatch.setattr(podcast_module, "_synthesize_segment", fake_synthesize)

    content = {
        "script": [
            {"text": "first", "voice_id": "ara"},
            {"text": "second", "voice_id": "rex"},
        ]
    }

    chunks = await podcast_module._synthesize_segments(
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
        await podcast_module._synthesize_segment(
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
