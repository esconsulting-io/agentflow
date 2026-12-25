from __future__ import annotations

import json
from uuid import uuid4

import pytest

from agentflow_core.config.settings import settings
from agentflow_core.slack.block_kit import SlackRenderedResponse, markdown_text_block, render_slack_response
from agentflow_core.slack.stream_sink import DEFAULT_SLACK_STREAM_BUFFER_CHARS, SlackStreamSink, post_slack_message

pytestmark = [pytest.mark.asyncio]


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


def _delivered_text(client) -> str:
    calls = client.streamer.calls if isinstance(client, SdkStreamingSlackClient) else client.calls
    if isinstance(client, AppendUnsupportedAfterFirstFlushSlackClient):
        # The second append was rejected by this provider; only acknowledged text was delivered.
        first_append = next((call for call in calls if call[0] == "chat.appendStream"), None)
        calls = [call for call in calls if call[0] != "chat.appendStream" or call is first_append]
    return "".join(
        kwargs.get("markdown_text", "") + "".join(chunk["text"] for chunk in kwargs.get("chunks", []))
        for method, kwargs in calls
        if method in {"append", "chat.appendStream", "chat.postMessage"}
    )


@pytest.mark.parametrize(
    "client_factory",
    [
        StreamingSlackClient,
        SdkStreamingSlackClient,
        PostMessageOnlySlackClient,
        AppendUnsupportedAfterFirstFlushSlackClient,
    ],
)
async def test_slack_delivery_renders_citations_across_every_stream_boundary(client_factory) -> None:
    text = (
        'Brand <cite type="web" url="https://hub.esconsulting.io/s/xGAGhkcDQx" title="ES brand kit"></cite>'
        ' and <cite type="web" url="https://example.com/a?x=1&amp;y=2"/>.'
    )
    expected = (
        "Brand [ES brand kit](https://hub.esconsulting.io/s/xGAGhkcDQx)"
        " and [https://example.com/a?x=1&amp;y=2](https://example.com/a?x=1&y=2)."
    )
    for split in range(1, len(text)):
        client = client_factory()
        sink = SlackStreamSink(slack_client=client, channel_id="D123", coalesce_chars=1)
        await sink.append(text[:split])
        assert expected.startswith(_delivered_text(client))
        await sink.append(text[split:])
        await sink.finish()
        assert _delivered_text(client) == expected


async def test_slack_delivery_preserves_code_and_mentions_while_rendering_citations() -> None:
    literal = '<cite type="web" url="https://example.com/literal"/>'
    text = (
        f"`{literal}`\n```xml\n{literal}\n```\n<@U123> <#C123|general> "
        '<cite type="web" url="https://example.com/source">Source [one]</cite> '
        f'<cite type="file" id="{uuid4()}" file="Brand guide.pdf"/>'
    )
    expected = (
        f"`{literal}`\n```xml\n{literal}\n```\n<@U123> <#C123|general> "
        "[Source \\[one\\]](https://example.com/source) Brand guide.pdf"
    )
    client = StreamingSlackClient()
    sink = SlackStreamSink(slack_client=client, channel_id="D123", coalesce_chars=1)
    for character in text:
        await sink.append(character)
    await sink.finish()
    assert _delivered_text(client) == expected


async def test_completed_slack_reply_keeps_unsafe_citation_locators_inactive() -> None:
    client = PostMessageOnlySlackClient()
    await post_slack_message(
        client,
        channel_id="D123",
        thread_ts=None,
        text=(
            '<cite type="web" url="javascript:alert(1)" title="Unsafe"/> '
            '<cite type="wiki" url="wiki://private/revision" file="Messaging"/> '
            '<cite type="web" url="https://reader:placeholder@example.com/private"/> '
            '<cite type="web" url="https://example.com/a(b)" title="Safe"/>'
        ),
    )
    assert _delivered_text(client) == "Unsafe Messaging Source [Safe](https://example.com/a%28b%29)"


@pytest.mark.parametrize("client_factory", [StreamingSlackClient, PostMessageOnlySlackClient])
async def test_slack_blocks_and_saved_file_prose_render_citations_for_the_destination(client_factory) -> None:
    citation = '<cite type="web" url="https://example.com/brand" title="Brand guide"/>'
    payload = {
        "text": citation,
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": citation}},
            {"type": "section", "text": {"type": "mrkdwn", "text": citation}},
        ],
    }
    rendered = render_slack_response(f"{citation}\n```slack-block-kit\n{json.dumps(payload)}\n```")
    client = client_factory()
    sink = SlackStreamSink(slack_client=client, channel_id="D123")
    await sink.finish_rendered(rendered)
    delivered = client.calls[-1][1]
    assert delivered["blocks"][-2:] == [
        {"type": "header", "text": {"type": "plain_text", "text": "Brand guide"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "<https://example.com/brand|Brand guide>"}},
    ]
    if isinstance(client, PostMessageOnlySlackClient):
        assert delivered["text"] == "Brand guide"
        assert delivered["blocks"][0] == markdown_text_block("[Brand guide](https://example.com/brand)")
        assert delivered["blocks"][0]["text"] == "[Brand guide](https://example.com/brand)"
    else:
        assert delivered["markdown_text"] == "[Brand guide](https://example.com/brand)"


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
        ("chat.postMessage", {"channel": "D123", "thread_ts": "1737678000.123456", "markdown_text": " world"}),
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


async def test_plain_text_citations_ignore_markdown_delimiters_and_derived_fallback_is_plain() -> None:
    # Fallback limits apply to display text, never to raw citation metadata.
    citation = '<cite url="https://example.com/report" title="Report" description="' + "x" * 400 + '"/>'
    payload = {
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": f"`{citation}`"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": citation}},
        ],
    }
    rendered = render_slack_response(json.dumps(payload))
    assert rendered.fallback_text == "`Report` Report"
    assert rendered.blocks == [
        {"type": "header", "text": {"type": "plain_text", "text": "`Report`"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "<https://example.com/report|Report>"}},
    ]
