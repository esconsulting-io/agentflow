import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.artifacts.defaults import get_artifact_default
from framework.exceptions import ToolError
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import podcast_episode as podcast_module

_RUNTIME = build_tool_runtime_context(
    call_id="call_podcast_episode",
    conversation_id="conv_1",
    message_id="msg_1",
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
        patch.object(podcast_module, "_resolve_xai_api_key", new=AsyncMock(return_value="xai-key")),
        patch.object(podcast_module, "_synthesize_segments", new=AsyncMock(return_value=[b"mp3-a", b"mp3-b"])),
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
    assert schema["properties"]["voice_a_id"]["description"] == (
        "Host A xAI voice id; built-in enum values or an 8-character custom id."
    )
    assert schema["properties"]["voice_b_id"]["description"] == (
        "Host B xAI voice id; built-in enum values or an 8-character custom id."
    )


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
        patch.object(podcast_module, "_resolve_xai_api_key", new=AsyncMock(return_value="xai-key")),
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
        patch.object(podcast_module, "_resolve_xai_api_key", new=AsyncMock(return_value="xai-key")),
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
            "_resolve_xai_api_key",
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
        await podcast_module._synthesize_segments(content, api_key="xai-key", language="en")

    assert "fail" in started
    assert cancelled
