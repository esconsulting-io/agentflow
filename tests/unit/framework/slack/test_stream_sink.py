from __future__ import annotations

import pytest

from config.settings import settings
from framework.slack.block_kit import SlackRenderedResponse
from framework.slack.stream_sink import DEFAULT_SLACK_STREAM_BUFFER_CHARS, SlackStreamSink

pytestmark = [pytest.mark.unit, pytest.mark.mock_only, pytest.mark.asyncio]


class StreamingSlackClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def chat_startStream(self, **kwargs):
        self.calls.append(("chat.startStream", kwargs))
        return {"ok": True, "ts": "1737679000.000001"}

    async def chat_appendStream(self, **kwargs):
        self.calls.append(("chat.appendStream", kwargs))
        return {"ok": True}

    async def chat_stopStream(self, **kwargs):
        self.calls.append(("chat.stopStream", kwargs))
        return {"ok": True}


class SdkChatStream:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._stream_ts = "1737679000.000001"

    async def append(self, **kwargs):
        self.calls.append(("append", kwargs))
        return {"ok": True, "ts": self._stream_ts}

    async def stop(self, **kwargs):
        self.calls.append(("stop", kwargs))
        return {"ok": True, "ts": self._stream_ts}


class SdkStreamingSlackClient:
    def __init__(self) -> None:
        self.streamer = SdkChatStream()
        self.chat_stream_calls: list[dict] = []

    def chat_stream(self, **kwargs):
        self.chat_stream_calls.append(kwargs)
        return self.streamer


class PostMessageOnlySlackClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def chat_postMessage(self, **kwargs):
        self.calls.append(("chat.postMessage", kwargs))
        return {"ok": True, "ts": "1737679000.000002"}


class UnsupportedStreamingSlackClient(PostMessageOnlySlackClient):
    async def chat_startStream(self, **kwargs):
        self.calls.append(("chat.startStream", kwargs))
        return {"ok": False, "error": "unknown_method"}


class AppendUnsupportedSdkChatStream(SdkChatStream):
    async def append(self, **kwargs):
        self.calls.append(("append", kwargs))
        return {"ok": False, "error": "unknown_method"}


class AppendUnsupportedSdkStreamingSlackClient(PostMessageOnlySlackClient):
    def __init__(self) -> None:
        super().__init__()
        self.streamer = AppendUnsupportedSdkChatStream()
        self.chat_stream_calls: list[dict] = []

    def chat_stream(self, **kwargs):
        self.chat_stream_calls.append(kwargs)
        return self.streamer


class AppendUnsupportedAfterFirstFlushSlackClient(StreamingSlackClient):
    def __init__(self) -> None:
        super().__init__()
        self.append_count = 0

    async def chat_appendStream(self, **kwargs):
        self.append_count += 1
        self.calls.append(("chat.appendStream", kwargs))
        if self.append_count == 1:
            return {"ok": True}
        return {"ok": False, "error": "unknown_method"}

    async def chat_postMessage(self, **kwargs):
        self.calls.append(("chat.postMessage", kwargs))
        return {"ok": True, "ts": "1737679000.000002"}


class StopUnsupportedSlackClient(StreamingSlackClient):
    async def chat_stopStream(self, **kwargs):
        self.calls.append(("chat.stopStream", kwargs))
        return {"ok": False, "error": "unknown_method"}


async def test_stream_sink_coalesces_append_stream_calls() -> None:
    client = StreamingSlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123", thread_ts="1737678000.123456", coalesce_chars=10)

    await sink.start()
    await sink.append("hello")
    await sink.append(" world")
    await sink.append("!")
    await sink.finish()

    assert client.calls == [
        ("chat.startStream", {"channel": "D123", "thread_ts": "1737678000.123456"}),
        (
            "chat.appendStream",
            {"channel": "D123", "ts": "1737679000.000001", "markdown_text": "hello"},
        ),
        ("chat.appendStream", {"channel": "D123", "ts": "1737679000.000001", "markdown_text": " world!"}),
        ("chat.stopStream", {"channel": "D123", "ts": "1737679000.000001"}),
    ]


async def test_stream_sink_uses_slack_sdk_chat_stream_helper_when_available() -> None:
    client = SdkStreamingSlackClient()
    sink = SlackStreamSink(
        slack_client=client,
        channel_id="C123",
        thread_ts="1737678000.123456",
        recipient_user_id="U123",
        recipient_team_id="T123",
        coalesce_chars=5,
    )

    await sink.append("hello")
    await sink.append(" world")
    await sink.finish()

    assert client.chat_stream_calls == [
        {
            "channel": "C123",
            "thread_ts": "1737678000.123456",
            "buffer_size": 5,
            "recipient_user_id": "U123",
            "recipient_team_id": "T123",
        }
    ]
    assert client.streamer.calls == [
        ("append", {"chunks": [{"type": "markdown_text", "text": "hello"}]}),
        ("append", {"markdown_text": " world"}),
        ("stop", {}),
    ]
    assert sink.stream_ts == "1737679000.000001"


async def test_stream_sink_uses_interactive_default_buffer_size_for_sdk_helper() -> None:
    client = SdkStreamingSlackClient()
    sink = SlackStreamSink(
        slack_client=client,
        channel_id="C123",
        thread_ts="1737678000.123456",
    )

    await sink.append("hello")

    assert client.chat_stream_calls == [
        {
            "channel": "C123",
            "thread_ts": "1737678000.123456",
            "buffer_size": DEFAULT_SLACK_STREAM_BUFFER_CHARS,
        }
    ]
    assert client.streamer.calls == [("append", {"chunks": [{"type": "markdown_text", "text": "hello"}]})]


async def test_stream_sink_falls_back_to_single_post_message_when_stream_methods_are_missing() -> None:
    client = PostMessageOnlySlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123", thread_ts="1737678000.123456", coalesce_chars=5)

    await sink.append("hello")
    await sink.append(" world")
    await sink.finish()

    assert sink.fallback_to_post_message is True
    assert client.calls == [
        (
            "chat.postMessage",
            {"channel": "D123", "thread_ts": "1737678000.123456", "markdown_text": "hello world"},
        )
    ]


async def test_stream_sink_passes_recipient_metadata_to_start_stream() -> None:
    client = StreamingSlackClient()
    sink = SlackStreamSink(
        slack_client=client,
        channel_id="C123",
        thread_ts="1737678000.123456",
        recipient_user_id="U123",
        recipient_team_id="T123",
    )

    await sink.start()

    assert client.calls == [
        (
            "chat.startStream",
            {
                "channel": "C123",
                "thread_ts": "1737678000.123456",
                "recipient_user_id": "U123",
                "recipient_team_id": "T123",
            },
        )
    ]


async def test_stream_sink_falls_back_when_start_stream_returns_unsupported_error() -> None:
    client = UnsupportedStreamingSlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="C123", thread_ts="1737678000.123456")

    await sink.append("fallback text")
    await sink.finish()

    assert client.calls == [
        ("chat.startStream", {"channel": "C123", "thread_ts": "1737678000.123456"}),
        (
            "chat.postMessage",
            {"channel": "C123", "thread_ts": "1737678000.123456", "markdown_text": "fallback text"},
        ),
    ]


async def test_stream_sink_falls_back_when_sdk_chat_stream_append_is_unsupported() -> None:
    client = AppendUnsupportedSdkStreamingSlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="C123", thread_ts="1737678000.123456")

    await sink.append("fallback text")
    await sink.finish()

    assert client.streamer.calls == [("append", {"chunks": [{"type": "markdown_text", "text": "fallback text"}]})]
    assert client.calls == [
        (
            "chat.postMessage",
            {"channel": "C123", "thread_ts": "1737678000.123456", "markdown_text": "fallback text"},
        )
    ]


async def test_stream_sink_fallback_posts_only_unstreamed_tail_after_append_failure() -> None:
    client = AppendUnsupportedAfterFirstFlushSlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123", thread_ts="1737678000.123456", coalesce_chars=5)

    await sink.append("hello")
    await sink.append(" world")
    await sink.finish()

    assert client.calls == [
        ("chat.startStream", {"channel": "D123", "thread_ts": "1737678000.123456"}),
        ("chat.appendStream", {"channel": "D123", "ts": "1737679000.000001", "markdown_text": "hello"}),
        ("chat.appendStream", {"channel": "D123", "ts": "1737679000.000001", "markdown_text": " world"}),
        ("chat.stopStream", {"channel": "D123", "ts": "1737679000.000001"}),
        ("chat.postMessage", {"channel": "D123", "thread_ts": "1737678000.123456", "markdown_text": "world"}),
    ]


async def test_stream_sink_stop_stream_unsupported_does_not_duplicate_streamed_text() -> None:
    client = StopUnsupportedSlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123", thread_ts="1737678000.123456", coalesce_chars=5)

    await sink.append("hello")
    await sink.finish()

    assert client.calls == [
        ("chat.startStream", {"channel": "D123", "thread_ts": "1737678000.123456"}),
        ("chat.appendStream", {"channel": "D123", "ts": "1737679000.000001", "markdown_text": "hello"}),
        ("chat.stopStream", {"channel": "D123", "ts": "1737679000.000001"}),
    ]


async def test_stream_sink_applies_broad_mention_policy_to_streamed_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SLACK_BROAD_MENTION_POLICY", "block")
    client = StreamingSlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123", coalesce_chars=1)

    await sink.append("hello <!here> <@U123>")
    await sink.finish()

    assert client.calls[1] == (
        "chat.appendStream",
        {
            "channel": "D123",
            "ts": "1737679000.000001",
            "markdown_text": "hello &lt;!here&gt; <@U123>",
        },
    )


async def test_stream_sink_applies_broad_mention_policy_to_post_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SLACK_BROAD_MENTION_POLICY", "block")
    client = PostMessageOnlySlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123")

    await sink.append("**Bold** and *italic* [docs](https://example.com) <@U123> <!channel>\n")
    await sink.append("```python\nprint('**literal**')\n```")
    await sink.finish()

    assert client.calls == [
        (
            "chat.postMessage",
            {
                "channel": "D123",
                "thread_ts": None,
                "markdown_text": "**Bold** and *italic* [docs](https://example.com) <@U123> &lt;!channel&gt;\n"
                "```python\nprint('**literal**')\n```",
            },
        )
    ]


async def test_stream_sink_finishes_stream_with_block_kit_blocks() -> None:
    client = StreamingSlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123", thread_ts="1737678000.123456")
    rendered = SlackRenderedResponse(
        markdown_text="Here is the status:",
        fallback_text="Weekly status",
        blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": "*Green*"}}],
    )

    await sink.finish_rendered(rendered)

    assert client.calls == [
        ("chat.startStream", {"channel": "D123", "thread_ts": "1737678000.123456"}),
        (
            "chat.stopStream",
            {
                "channel": "D123",
                "ts": "1737679000.000001",
                "markdown_text": "Here is the status:",
                "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "*Green*"}}],
            },
        ),
    ]


async def test_stream_sink_finishes_sdk_stream_with_block_kit_blocks() -> None:
    client = SdkStreamingSlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123", thread_ts="1737678000.123456")
    rendered = SlackRenderedResponse(
        markdown_text="",
        fallback_text="Weekly status",
        blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": "*Green*"}}],
    )

    await sink.finish_rendered(rendered)

    assert client.streamer.calls == [
        ("stop", {"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "*Green*"}}]}),
    ]


async def test_stream_sink_posts_block_message_when_streaming_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SLACK_BROAD_MENTION_POLICY", "block")
    client = PostMessageOnlySlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123", thread_ts="1737678000.123456")
    rendered = SlackRenderedResponse(
        markdown_text="**Here** is the status for <@U123>: <!here>",
        fallback_text="Weekly status",
        blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": "*Green*"}}],
    )

    await sink.finish_rendered(rendered)

    assert client.calls == [
        (
            "chat.postMessage",
            {
                "channel": "D123",
                "thread_ts": "1737678000.123456",
                "text": "Weekly status",
                "blocks": [
                    {"type": "markdown", "text": "**Here** is the status for <@U123>: &lt;!here&gt;"},
                    {"type": "section", "text": {"type": "mrkdwn", "text": "*Green*"}},
                ],
            },
        )
    ]
