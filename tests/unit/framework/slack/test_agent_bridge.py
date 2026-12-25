from __future__ import annotations

from dataclasses import replace
import json

import pytest

from agentflow_core.models.executable import Event, EventMetadata, EventType
from agentflow_core.slack.agent_bridge import (
    DEFAULT_SLACK_AGENT_REF,
    SLACK_CONVERSATION_ORIGIN_TYPE,
    SlackAgentBridge,
    _answer_delta_text,
    _assistant_status_text,
    build_runtime_request,
)
from agentflow_core.slack.events import normalize_slack_event


def test_build_runtime_request_uses_slack_turn_metadata_without_app_imports() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "Ev123",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U123",
                "text": "<@UAPP> analyze this thread",
                "thread_ts": "1737677000.000001",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None

    request = build_runtime_request(turn, agent_ref="MainAgent", conversation_id="conv-slack")

    assert request.agent_ref == "MainAgent"
    assert request.message == "analyze this thread"
    assert request.message_id == turn.message_id
    assert request.conversation_id == "conv-slack"
    assert SLACK_CONVERSATION_ORIGIN_TYPE == "slack_thread"
    assert request.origin_type == SLACK_CONVERSATION_ORIGIN_TYPE
    assert request.origin_id == "slack:T123:C123:1737677000.000001"
    assert request.origin_metadata["route"] == "app_mention"
    assert request.context_refs == turn.context_refs
    assert request.session_context is None
    assert len(request.prompt_blocks) == 1
    block = request.prompt_blocks[0]
    assert block.name == "slack_context"
    assert block.scope == "turn"
    assert block.message == "user"
    assert block.body == (
        "Request metadata, not authorization; tools must verify the originating message.\n"
        "  team_id: T123\n"
        "  channel_id: C123\n"
        "  message_ts: 1737678000.123456"
    )
    assert request.stream is True


def test_default_slack_runtime_agent_is_root_agent() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "hello",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None

    request = build_runtime_request(turn)

    assert DEFAULT_SLACK_AGENT_REF == "MainAgent"
    assert request.agent_ref == "MainAgent"


def test_build_runtime_request_keeps_assistant_active_context_in_origin_metadata() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "assistant_thread_context_changed",
                "assistant_thread": {
                    "channel_id": "D123",
                    "thread_ts": "1737678000.123456",
                    "context": {"channel_id": "C999", "team_id": "T123"},
                },
                "event_ts": "1737678001.000000",
                "user_id": "U123",
            },
        }
    )
    assert turn is not None
    verified_context = turn.assistant_context_candidate
    assert verified_context is not None
    turn = replace(
        turn,
        assistant_context=verified_context,
        assistant_context_candidate=None,
        origin_metadata={**turn.origin_metadata, "assistant_context": verified_context.to_metadata()},
    )

    request = build_runtime_request(turn)

    assert request.origin_metadata["assistant_context"] == {"channel_id": "C999", "team_id": "T123"}
    assert "channel_id: D123" in request.prompt_blocks[0].body
    assert "C999" not in request.prompt_blocks[0].body


def test_build_runtime_request_accepts_file_only_turns() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "",
                "ts": "1737678000.123456",
                "files": [{"id": "F123"}],
            },
        }
    )
    assert turn is not None

    request = build_runtime_request(turn, attachment_ids=["attachment-1"])

    assert request.message == "Please review the attached Slack file."
    assert request.attachment_ids == ["attachment-1"]
    assert request.context_refs[-1]["ref_type"] == "file"
    assert request.context_refs[-1]["ref_id"] == "F123"


def test_answer_delta_text_ignores_reasoning_for_event_and_serialized_event() -> None:
    assert (
        _answer_delta_text(
            Event.delta(
                call_id="call",
                content="private reasoning",
                metadata=EventMetadata(content_type="reasoning"),
            )
        )
        is None
    )
    assert (
        _answer_delta_text(
            {
                "type": EventType.DELTA.value,
                "content": "private reasoning",
                "metadata": {"content_type": "Reasoning"},
            }
        )
        is None
    )
    assert _answer_delta_text({"type": EventType.DELTA.value, "content": "visible"}) == "visible"
    assert _answer_delta_text("raw string is not an event") is None


def test_assistant_status_text_uses_live_progress_payload_status() -> None:
    assert (
        _assistant_status_text(
            Event.delta(
                call_id="call",
                content={"type": "tool_progress", "phase": "search", "status": "  Searching records  "},
                metadata=EventMetadata(content_type="tool_progress", additional_data={"live_output": True}),
            )
        )
        == "Searching records"
    )
    assert (
        _assistant_status_text(
            {
                "type": EventType.DELTA.value,
                "content": {"type": "artifact_progress", "phase": "render", "status": "Rendering chart"},
                "metadata": {"content_type": "artifact_progress"},
            }
        )
        == "Rendering chart"
    )
    assert (
        _assistant_status_text(
            {
                "type": EventType.DELTA.value,
                "content": {"type": "tool_result_delta", "text": "partial result"},
                "metadata": {"content_type": "tool_result_delta"},
            }
        )
        is None
    )


@pytest.mark.asyncio
async def test_bridge_reports_terminal_failures_with_fresh_post_message() -> None:
    class FailingRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            raise RuntimeError("boom")

    class SlackClient:
        def __init__(self) -> None:
            self.posts: list[dict] = []

        async def chat_postMessage(self, **kwargs):  # noqa: ANN003
            self.posts.append(kwargs)
            return {"ok": True}

    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "hello",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None
    client = SlackClient()

    await SlackAgentBridge(runtime_service=FailingRuntime(), slack_client=client).handle_turn(turn)

    assert client.posts == [
        {
            "channel": "D123",
            "thread_ts": "1737678000.123456",
            "markdown_text": "I hit an internal error while processing that request.",
        }
    ]


@pytest.mark.asyncio
async def test_bridge_finalizes_open_stream_after_mid_stream_failure() -> None:
    class StreamThenFailRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            yield {"type": EventType.DELTA.value, "content": "partial answer "}
            raise RuntimeError("boom mid-stream")

    class StreamingSlackClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        async def chat_startStream(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.startStream", kwargs))
            return {"ok": True, "ts": "1737679000.000001"}

        async def chat_appendStream(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.appendStream", kwargs))
            return {"ok": True}

        async def chat_stopStream(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.stopStream", kwargs))
            return {"ok": True}

        async def chat_postMessage(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.postMessage", kwargs))
            return {"ok": True}

    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "hello",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None
    client = StreamingSlackClient()

    await SlackAgentBridge(
        runtime_service=StreamThenFailRuntime(),
        slack_client=client,
        coalesce_chars=1,
    ).handle_turn(turn)

    methods = [name for name, _ in client.calls]
    assert "chat.startStream" in methods
    # The stream is finalized (stopStream) before the interrupted notice posts.
    assert "chat.stopStream" in methods
    assert methods.index("chat.stopStream") < methods.index("chat.postMessage")
    # The interrupted notice is the only postMessage, and it carries the Regenerate button.
    notice_posts = [kwargs for name, kwargs in client.calls if name == "chat.postMessage"]
    assert len(notice_posts) == 1
    notice = notice_posts[0]
    assert notice["text"] == "⚠️ This response was interrupted and may be incomplete."
    blocks = notice["blocks"]
    assert blocks[0]["type"] == "context"
    button = blocks[1]["elements"][0]
    assert button["action_id"] == "slack_regenerate"
    assert button["text"]["text"] == "🔄 Regenerate"
    value = json.loads(button["value"])
    assert value == {
        "t": "T123",
        "c": "D123",
        "h": "1737678000.123456",
        "u": turn.message_id,
    }


@pytest.mark.asyncio
async def test_bridge_streams_visible_deltas_without_final_text_duplication() -> None:
    class StreamingRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            yield {
                "type": EventType.DELTA.value,
                "content": "private reasoning",
                "metadata": {"content_type": "reasoning"},
            }
            yield {"type": EventType.DELTA.value, "content": "Hel"}
            yield {"type": EventType.DELTA.value, "content": "lo"}
            yield {"type": EventType.DELTA.value, "content": {"type": "tool_progress", "status": "running"}}
            yield {"type": EventType.END.value, "content": {"result": "Hello"}}

    class StreamingSlackClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        async def chat_startStream(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.startStream", kwargs))
            return {"ok": True, "ts": "1737679000.000001"}

        async def chat_appendStream(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.appendStream", kwargs))
            return {"ok": True}

        async def chat_stopStream(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.stopStream", kwargs))
            return {"ok": True}

        async def chat_postMessage(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.postMessage", kwargs))
            return {"ok": True}

    client = StreamingSlackClient()

    assistant_text = await SlackAgentBridge(
        runtime_service=StreamingRuntime(),
        slack_client=client,
        coalesce_chars=1,
    ).handle_turn(_im_turn())

    assert assistant_text == "Hello"
    assert client.calls == [
        (
            "chat.startStream",
            {
                "channel": "D123",
                "thread_ts": "1737678000.123456",
                "recipient_user_id": "U123",
                "recipient_team_id": "T123",
            },
        ),
        ("chat.appendStream", {"channel": "D123", "ts": "1737679000.000001", "markdown_text": "Hel"}),
        ("chat.appendStream", {"channel": "D123", "ts": "1737679000.000001", "markdown_text": "lo"}),
        ("chat.stopStream", {"channel": "D123", "ts": "1737679000.000001"}),
    ]


@pytest.mark.asyncio
async def test_bridge_renders_pure_block_kit_payload_without_streaming_json() -> None:
    payload = {
        "text": "Weekly status",
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "*Green*"}}],
    }

    class StreamingRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            serialized = json.dumps(payload)
            yield {"type": EventType.DELTA.value, "content": serialized[:12]}
            yield {"type": EventType.DELTA.value, "content": serialized[12:]}

    class StreamingSlackClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        async def chat_startStream(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.startStream", kwargs))
            return {"ok": True, "ts": "1737679000.000001"}

        async def chat_appendStream(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.appendStream", kwargs))
            return {"ok": True}

        async def chat_stopStream(self, **kwargs):  # noqa: ANN003
            self.calls.append(("chat.stopStream", kwargs))
            return {"ok": True}

    client = StreamingSlackClient()

    assistant_text = await SlackAgentBridge(
        runtime_service=StreamingRuntime(),
        slack_client=client,
        coalesce_chars=1,
    ).handle_turn(_im_turn())

    assert json.loads(assistant_text or "{}") == payload
    assert client.calls == [
        (
            "chat.startStream",
            {
                "channel": "D123",
                "thread_ts": "1737678000.123456",
                "recipient_user_id": "U123",
                "recipient_team_id": "T123",
            },
        ),
        (
            "chat.stopStream",
            {
                "channel": "D123",
                "ts": "1737679000.000001",
                "blocks": payload["blocks"],
            },
        ),
    ]


@pytest.mark.asyncio
async def test_bridge_streams_non_block_kit_code_fence_before_generation_completes() -> None:
    client = _StreamingSlackClient()

    class StreamingRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            yield {"type": EventType.DELTA.value, "content": "```"}
            yield {"type": EventType.DELTA.value, "content": "python\nprint('hello')\n"}
            assert any(name == "chat.appendStream" for name, _ in client.calls)
            yield {"type": EventType.DELTA.value, "content": "print('still streaming')\n```"}

    assistant_text = await SlackAgentBridge(
        runtime_service=StreamingRuntime(),
        slack_client=client,
        coalesce_chars=1,
    ).handle_turn(_im_turn())

    assert assistant_text == "```python\nprint('hello')\nprint('still streaming')\n```"
    assert client.calls[1] == (
        "chat.appendStream",
        {"channel": "D123", "ts": "1737679000.000001", "markdown_text": "```python\nprint('hello')\n"},
    )
    assert client.calls[-1] == ("chat.stopStream", {"channel": "D123", "ts": "1737679000.000001"})


@pytest.mark.asyncio
async def test_bridge_flushes_ambiguous_json_prefix_after_sniffing_cap() -> None:
    first_chunk = '{"analysis":"' + ("x" * 410)
    final_chunk = '", "answer": "ordinary prose JSON, not Block Kit"}'
    client = _StreamingSlackClient()

    class StreamingRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            yield {"type": EventType.DELTA.value, "content": first_chunk}
            assert any(name == "chat.appendStream" for name, _ in client.calls)
            yield {"type": EventType.DELTA.value, "content": final_chunk}

    assistant_text = await SlackAgentBridge(
        runtime_service=StreamingRuntime(),
        slack_client=client,
        coalesce_chars=1,
    ).handle_turn(_im_turn())

    assert assistant_text == first_chunk + final_chunk
    assert client.calls[1] == (
        "chat.appendStream",
        {"channel": "D123", "ts": "1737679000.000001", "markdown_text": first_chunk},
    )
    assert client.calls[-1] == ("chat.stopStream", {"channel": "D123", "ts": "1737679000.000001"})


@pytest.mark.asyncio
async def test_bridge_keeps_long_explicit_block_kit_fence_buffered_for_rendering() -> None:
    payload = {
        "text": "Weekly status",
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "*Green* " + ("ok " * 160)}}],
    }
    answer = f"```slack-block-kit\n{json.dumps(payload)}\n```"

    class StreamingRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            yield {"type": EventType.DELTA.value, "content": answer[:30]}
            yield {"type": EventType.DELTA.value, "content": answer[30:450]}
            yield {"type": EventType.DELTA.value, "content": answer[450:]}

    client = _StreamingSlackClient()

    assistant_text = await SlackAgentBridge(
        runtime_service=StreamingRuntime(),
        slack_client=client,
        coalesce_chars=1,
    ).handle_turn(_im_turn())

    assert assistant_text == answer
    assert [name for name, _ in client.calls] == ["chat.startStream", "chat.stopStream"]
    assert client.calls[-1] == (
        "chat.stopStream",
        {"channel": "D123", "ts": "1737679000.000001", "blocks": payload["blocks"]},
    )


@pytest.mark.asyncio
async def test_bridge_keeps_mixed_json_block_kit_examples_as_streamed_text() -> None:
    payload = {
        "text": "Weekly status",
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "*Green*"}}],
    }
    answer = f"Here is an example:\n\n```json\n{json.dumps(payload)}\n```"

    class StreamingRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            yield {"type": EventType.DELTA.value, "content": answer}

    client = _StreamingSlackClient()

    assistant_text = await SlackAgentBridge(
        runtime_service=StreamingRuntime(),
        slack_client=client,
        coalesce_chars=1,
    ).handle_turn(_im_turn())

    assert assistant_text == answer
    assert (
        "".join(kwargs["markdown_text"] for method, kwargs in client.calls if method == "chat.appendStream") == answer
    )
    assert client.calls[-1] == ("chat.stopStream", {"channel": "D123", "ts": "1737679000.000001"})


@pytest.mark.asyncio
async def test_bridge_returns_terminal_text_when_no_deltas_stream() -> None:
    answer = 'Terminal <cite url="https://example.com/source" title="Source"/>'

    class TerminalRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            yield {"type": EventType.END.value, "content": {"result": answer}}

    class PostingSlackClient:
        def __init__(self) -> None:
            self.messages: list[dict] = []

        async def chat_postMessage(self, **kwargs):  # noqa: ANN003
            self.messages.append(kwargs)
            return {"ok": True}

    client = PostingSlackClient()

    assistant_text = await SlackAgentBridge(
        runtime_service=TerminalRuntime(),
        slack_client=client,
    ).handle_turn(_im_turn())

    assert assistant_text == answer
    assert client.messages == [
        {
            "channel": "D123",
            "thread_ts": "1737678000.123456",
            "markdown_text": "Terminal [Source](https://example.com/source)",
        }
    ]


@pytest.mark.asyncio
async def test_bridge_emits_assistant_status_from_progress_deltas() -> None:
    class ProgressRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            yield Event.delta(
                call_id="call",
                content={"type": "tool_progress", "phase": "search", "status": "Searching records"},
                metadata=EventMetadata(content_type="tool_progress", additional_data={"live_output": True}),
            )
            yield {
                "type": EventType.DELTA.value,
                "content": {"type": "tool_progress", "phase": "search", "status": "Searching records"},
                "metadata": {"content_type": "tool_progress"},
            }
            yield {
                "type": EventType.DELTA.value,
                "content": {"type": "artifact_progress", "phase": "render", "status": "Rendering chart"},
                "metadata": {"content_type": "artifact_progress"},
            }
            yield {"type": EventType.END.value, "content": {"result": "Done"}}

    class PostingSlackClient:
        def __init__(self) -> None:
            self.messages: list[dict] = []

        async def chat_postMessage(self, **kwargs):  # noqa: ANN003
            self.messages.append(kwargs)
            return {"ok": True}

    statuses: list[str] = []

    async def status_callback(status: str) -> None:
        statuses.append(status)

    assistant_text = await SlackAgentBridge(
        runtime_service=ProgressRuntime(),
        slack_client=PostingSlackClient(),
        status_callback=status_callback,
    ).handle_turn(_im_turn())

    assert assistant_text == "Done"
    assert statuses == ["Searching records", "Rendering chart"]


def _im_turn():
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "hello",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None
    return turn


class _StreamThenFailRuntime:
    async def stream_turn(self, request):  # noqa: ANN001
        yield {"type": EventType.DELTA.value, "content": "partial answer "}
        raise RuntimeError("boom mid-stream")


class _StreamingSlackClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def chat_startStream(self, **kwargs):  # noqa: ANN003
        self.calls.append(("chat.startStream", kwargs))
        return {"ok": True, "ts": "1737679000.000001"}

    async def chat_appendStream(self, **kwargs):  # noqa: ANN003
        self.calls.append(("chat.appendStream", kwargs))
        return {"ok": True}

    async def chat_stopStream(self, **kwargs):  # noqa: ANN003
        self.calls.append(("chat.stopStream", kwargs))
        return {"ok": True}

    async def chat_postMessage(self, **kwargs):  # noqa: ANN003
        self.calls.append(("chat.postMessage", kwargs))
        return {"ok": True}


@pytest.mark.asyncio
async def test_regenerate_rerun_failure_notice_targets_override_part_not_original() -> None:
    """A failing regenerate re-run's notice button must target the override (live) part.

    Otherwise a retry-of-a-retry decodes to the original part id, which the cascade has
    marked replaced, and the new Regenerate button is permanently dead.
    """
    from agentflow_core.slack.interactive import SlackRegenerateRequest, decode_regenerate_value
    from agentflow_core.slack.turn_handler import _regenerate_turn

    override_id = "slack_msg_override_rerun"
    original_user_part_id = "slack_msg_user_original"
    turn = _regenerate_turn(
        target=SlackRegenerateRequest(
            team_id="T123",
            channel_id="D123",
            thread_ts="1737678000.123456",
            user_part_id=original_user_part_id,
        ),
        text="what is the revenue trend?",
        user_id="U123",
        message_id=override_id,
        route="message.im",
    )
    client = _StreamingSlackClient()

    await SlackAgentBridge(
        runtime_service=_StreamThenFailRuntime(),
        slack_client=client,
        coalesce_chars=1,
    ).handle_turn(
        turn,
        conversation_id="conv-slack-thread",
        message_id_override=override_id,
        regenerate_after_user_part_id=original_user_part_id,
    )

    notice_posts = [kwargs for name, kwargs in client.calls if name == "chat.postMessage"]
    assert len(notice_posts) == 1
    button = notice_posts[0]["blocks"][1]["elements"][0]
    decoded = decode_regenerate_value(button["value"])
    # The button chains to the live override part, not the replaced original.
    assert decoded.user_part_id == override_id
    assert decoded.user_part_id != original_user_part_id


@pytest.mark.asyncio
async def test_regenerate_conflict_posts_already_updated_notice() -> None:
    """A losing/stale regenerate (409 conflict) shows the already-updated copy, not a generic error."""
    from agentflow_core.slack.interactive import REGENERATE_ALREADY_UPDATED_TEXT

    class _ConflictRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            raise _Conflict409()
            yield  # pragma: no cover - generator marker

    class _Conflict409(Exception):
        status_code = 409

    client = _StreamingSlackClient()
    turn = _im_turn()

    await SlackAgentBridge(
        runtime_service=_ConflictRuntime(),
        slack_client=client,
    ).handle_turn(
        turn,
        conversation_id="conv-slack-thread",
        message_id_override="slack_msg_override",
        regenerate_after_user_part_id="slack_msg_user_original",
    )

    posts = [kwargs for name, kwargs in client.calls if name == "chat.postMessage"]
    assert len(posts) == 1
    assert posts[0]["markdown_text"] == REGENERATE_ALREADY_UPDATED_TEXT
    # The conflict notice carries no Regenerate button (no blocks): retrying is pointless.
    assert "blocks" not in posts[0]


@pytest.mark.asyncio
async def test_non_regenerate_failure_still_posts_generic_internal_error() -> None:
    """A 409 on a plain (non-regenerate) turn must not be mistaken for an already-updated conflict."""

    class _Conflict409(Exception):
        status_code = 409

    class _ConflictRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            raise _Conflict409()
            yield  # pragma: no cover - generator marker

    client = _StreamingSlackClient()
    await SlackAgentBridge(runtime_service=_ConflictRuntime(), slack_client=client).handle_turn(_im_turn())

    posts = [kwargs for name, kwargs in client.calls if name == "chat.postMessage"]
    assert len(posts) == 1
    assert posts[0]["markdown_text"] == "I hit an internal error while processing that request."


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_fails", [False, True])
@pytest.mark.parametrize("streaming_enabled", [False, True])
async def test_file_response_keeps_following_text_with_artifact_and_preserves_queue_failure(
    delivery_fails, streaming_enabled
):
    from unittest.mock import AsyncMock

    marker = (
        '<artifact-marker type="generated_image" id="art_image123" '
        'stream_status="complete" has_renderable_payload="true" />'
    )
    intro, tail = "Here is your image. ", "\n\nAfter the image: **more options**."

    class Runtime:
        async def stream_turn(self, request):
            for chunk in [intro, marker[:8], marker[8:40], marker[40:], tail]:
                yield {"type": "delta", "content": chunk}

    client = type("Client", (), {"chat_postMessage": AsyncMock(return_value={"ok": True, "ts": "1.2"})})()
    delivered = AsyncMock(return_value=True, side_effect=RuntimeError("Queue unavailable") if delivery_fails else None)
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "draw a cat",
                "ts": "1.1",
            },
        }
    )
    bridge = SlackAgentBridge(
        runtime_service=Runtime(),
        slack_client=client,
        streaming_enabled=streaming_enabled,
        artifact_callback=delivered,
    )
    if delivery_fails:
        from agentflow_core.slack.agent_bridge import SlackOutputDeliveryError

        with pytest.raises(SlackOutputDeliveryError, match="Saved output files could not be queued"):
            await bridge.handle_turn(turn)
    else:
        assert await bridge.handle_turn(turn) == (intro + tail).strip()
    delivered.assert_awaited_once_with(("" if streaming_enabled else intro) + marker + tail, None)
    posts = [call.kwargs["markdown_text"] for call in client.chat_postMessage.call_args_list]
    expected = [intro.strip()] if streaming_enabled else []
    if delivery_fails:
        expected.append(
            "Your response was saved, but I couldn't send its files to Slack. "
            "Open the conversation in AgentFlow to retrieve them."
        )
    assert posts == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["queued", "failed", "text_only"])
@pytest.mark.parametrize("existing_progress", [None, "command-progress"])
async def test_image_placeholder_is_handed_to_delivery_or_removed_on_failure(outcome, existing_progress):
    from unittest.mock import AsyncMock

    from agentflow_core.slack.agent_bridge import SlackOutputDeliveryError

    marker = (
        '<artifact-marker type="generated_image" id="art_image123" '
        'stream_status="complete" has_renderable_payload="true" />'
    )
    client = type(
        "Client",
        (),
        {
            "chat_postMessage": AsyncMock(return_value={"ok": True, "ts": "image-placeholder"}),
            "chat_update": AsyncMock(return_value={"ok": True}),
            "chat_delete": AsyncMock(return_value={"ok": True}),
        },
    )()
    delivered = AsyncMock(
        return_value=True, side_effect=RuntimeError("Queue unavailable") if outcome == "failed" else None
    )
    placeholder_ts = existing_progress or "image-placeholder"

    class Runtime:
        async def stream_turn(self, request):
            yield {"type": "start", "content": {"name": "generate_image", "role": "tool"}, "parent_call_id": "root"}
            yield {"type": "delta", "parent_call_id": "image-call", "content": "Private tool output"}
            yield {"type": "end", "parent_call_id": "image-call", "content": {"result": "Private tool result"}}
            # The card must be visible before waiting for paid image generation.
            if existing_progress:
                assert client.chat_update.call_args.kwargs["text"] == "Generating image…"
            else:
                assert client.chat_postMessage.call_args.kwargs["text"] == "Generating image…"
            yield {"type": "delta", "content": "Here it is: "}
            assert client.chat_postMessage.await_count == (0 if existing_progress else 1)
            if outcome != "text_only":
                yield {"type": "delta", "content": marker}

    bridge = SlackAgentBridge(
        runtime_service=Runtime(),
        slack_client=client,
        agent_ref="AnyUserCreatedAgent",
        progress_message_ts=existing_progress,
        artifact_callback=delivered,
    )
    if outcome == "failed":
        with pytest.raises(SlackOutputDeliveryError):
            await bridge.handle_turn(_im_turn())
    else:
        assert await bridge.handle_turn(_im_turn()) == "Here it is:"
    if outcome != "text_only":
        delivered.assert_awaited_once_with("Here it is: " + marker, placeholder_ts)
        assert client.chat_update.call_args.kwargs["text"] == "Uploading image…"
    else:
        delivered.assert_not_awaited()
    if outcome == "queued" or existing_progress:
        client.chat_delete.assert_not_awaited()
    else:
        client.chat_delete.assert_awaited_once_with(channel="D123", ts=placeholder_ts)


@pytest.mark.asyncio
async def test_thread_failure_without_an_answer_is_not_a_decision_to_stay_silent():
    class FailedRuntime:
        async def stream_turn(self, request):
            yield {"type": "error", "content": {"error_type": "AuthenticationError"}}

    client = _StreamingSlackClient()
    turn = replace(_im_turn(), route="message.thread", channel_id="C123")
    await SlackAgentBridge(runtime_service=FailedRuntime(), slack_client=client).handle_turn(
        turn, conversation_id="conv1"
    )
    assert [(method, payload["markdown_text"]) for method, payload in client.calls] == [
        ("chat.postMessage", "I could not produce a response.")
    ]
