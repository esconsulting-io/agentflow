from __future__ import annotations

from collections.abc import Mapping, Sequence
import inspect
from typing import Any

from slack_sdk.errors import SlackApiError

from agentflow_core.config.settings import settings
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.slack.block_kit import SlackRenderedResponse, markdown_text_block
from agentflow_core.slack.citations import create_slack_citation_renderer, render_slack_citations
from agentflow_core.slack.mrkdwn import apply_slack_broad_mention_policy

logger = get_logger()

DEFAULT_SLACK_STREAM_BUFFER_CHARS = 120

STREAM_UNSUPPORTED_ERRORS = frozenset(
    {
        "method_not_supported",
        "missing_scope",
        "not_allowed_token_type",
        "unknown_method",
    }
)


class SlackStreamError(RuntimeError):
    """Raised when a Slack Web API stream call fails."""


class SlackStreamUnsupported(SlackStreamError):
    """Raised when Slack streaming APIs are unavailable for the installed app."""


class SlackStreamSink:
    """Coalesce AgentFlow text deltas into Slack chat streaming Web API calls."""

    def __init__(
        self,
        *,
        slack_client: Any,
        channel_id: str,
        thread_ts: str | None = None,
        recipient_user_id: str | None = None,
        recipient_team_id: str | None = None,
        coalesce_chars: int = DEFAULT_SLACK_STREAM_BUFFER_CHARS,
        flush_first_chunk: bool = True,
        empty_fallback_text: str = "I could not produce a response.",
        streaming_enabled: bool = True,
    ) -> None:
        if not channel_id:
            raise ValueError("channel_id is required")
        if coalesce_chars < 1:
            raise ValueError("coalesce_chars must be >= 1")
        self._slack_client = slack_client
        self._channel_id = channel_id
        self._thread_ts = thread_ts
        self._recipient_user_id = recipient_user_id
        self._recipient_team_id = recipient_team_id
        self._coalesce_chars = coalesce_chars
        self._flush_first_chunk = flush_first_chunk
        self._empty_fallback_text = empty_fallback_text
        self._buffer: list[str] = []
        self._buffer_chars = 0
        self._full_text: list[str] = []
        self._streamed_chars = 0
        self._stream_ts: str | None = None
        self._sdk_streamer: Any | None = None
        self._sdk_unflushed_chars = 0
        self._started = False
        self._closed = False
        self._fallback_to_post_message = not streaming_enabled
        self._citations = create_slack_citation_renderer()

    @property
    def started(self) -> bool:
        return self._started

    @property
    def fallback_to_post_message(self) -> bool:
        return self._fallback_to_post_message

    @property
    def stream_ts(self) -> str | None:
        return self._stream_ts

    async def start(self) -> None:
        """Start a Slack stream, falling back to postMessage when unsupported."""
        if self._started or self._closed:
            return
        self._started = True
        if self._fallback_to_post_message:
            return
        chat_stream = getattr(self._slack_client, "chat_stream", None)
        if callable(chat_stream):
            try:
                self._sdk_streamer = await _maybe_await(
                    chat_stream(
                        channel=self._channel_id,
                        thread_ts=self._thread_ts,
                        buffer_size=self._coalesce_chars,
                        **_stream_recipient_kwargs(
                            recipient_user_id=self._recipient_user_id,
                            recipient_team_id=self._recipient_team_id,
                        ),
                    )
                )
                return
            except SlackStreamUnsupported as exc:
                self._fallback_to_post_message = True
                logger.info(
                    "Slack SDK chat_stream unavailable; falling back to chat.postMessage",
                    event="slack_stream_fallback",
                    data={"channel_id": self._channel_id, "reason": str(exc)},
                )
                return
            except Exception as exc:
                stream_exc = _classify_slack_exception(exc, "chat_stream")
                if not isinstance(stream_exc, SlackStreamUnsupported):
                    raise stream_exc from exc
                self._fallback_to_post_message = True
                logger.info(
                    "Slack SDK chat_stream unavailable; falling back to chat.postMessage",
                    event="slack_stream_fallback",
                    data={"channel_id": self._channel_id, "reason": str(stream_exc)},
                )
                return
        try:
            response = await _call_slack_api(
                self._slack_client,
                "chat.startStream",
                channel=self._channel_id,
                thread_ts=self._thread_ts,
                **_stream_recipient_kwargs(
                    recipient_user_id=self._recipient_user_id,
                    recipient_team_id=self._recipient_team_id,
                ),
            )
            data = _ensure_ok(response)
            self._stream_ts = _response_ts(data)
            if not self._stream_ts:
                raise SlackStreamUnsupported("chat.startStream response did not include a stream ts")
        except SlackStreamUnsupported as exc:
            self._fallback_to_post_message = True
            logger.info(
                "Slack chat streaming unavailable; falling back to chat.postMessage",
                event="slack_stream_fallback",
                data={"channel_id": self._channel_id, "reason": str(exc)},
            )

    async def append(self, text: str) -> None:
        """Buffer text and flush it to Slack when the coalescing threshold is reached."""
        if self._closed:
            raise SlackStreamError("Cannot append to a closed Slack stream sink")
        await self._append_rendered(self._citations.feed(text))

    async def _append_rendered(self, text: str) -> None:
        if not text:
            return

        self._full_text.append(text)
        if not self._started:
            await self.start()
        if self._fallback_to_post_message:
            return
        if self._sdk_streamer is not None:
            if self._flush_first_chunk and self._streamed_chars == 0 and self._sdk_unflushed_chars == 0:
                try:
                    response = await _maybe_await(
                        self._sdk_streamer.append(chunks=[_markdown_text_chunk(_outbound_slack_text(text))])
                    )
                    if response is not None:
                        _ensure_ok(_response_mapping(response))
                        self._streamed_chars += len(text)
                        self._sync_sdk_stream_ts()
                    return
                except SlackStreamUnsupported as exc:
                    self._fallback_to_post_message = True
                    logger.info(
                        "Slack SDK chat_stream append unavailable; falling back to chat.postMessage",
                        event="slack_stream_fallback",
                        data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(exc)},
                    )
                    return
                except Exception as exc:
                    stream_exc = _classify_slack_exception(exc, "chat_stream.append")
                    if not isinstance(stream_exc, SlackStreamUnsupported):
                        raise stream_exc from exc
                    self._fallback_to_post_message = True
                    logger.info(
                        "Slack SDK chat_stream append unavailable; falling back to chat.postMessage",
                        event="slack_stream_fallback",
                        data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(stream_exc)},
                    )
                    return
            self._sdk_unflushed_chars += len(text)
            try:
                response = await _maybe_await(self._sdk_streamer.append(markdown_text=_outbound_slack_text(text)))
                if response is not None:
                    _ensure_ok(_response_mapping(response))
                    self._streamed_chars += self._sdk_unflushed_chars
                    self._sdk_unflushed_chars = 0
                    self._sync_sdk_stream_ts()
                return
            except SlackStreamUnsupported as exc:
                self._fallback_to_post_message = True
                logger.info(
                    "Slack SDK chat_stream append unavailable; falling back to chat.postMessage",
                    event="slack_stream_fallback",
                    data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(exc)},
                )
                return
            except Exception as exc:
                stream_exc = _classify_slack_exception(exc, "chat_stream.append")
                if not isinstance(stream_exc, SlackStreamUnsupported):
                    raise stream_exc from exc
                self._fallback_to_post_message = True
                logger.info(
                    "Slack SDK chat_stream append unavailable; falling back to chat.postMessage",
                    event="slack_stream_fallback",
                    data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(stream_exc)},
                )
                return

        self._buffer.append(text)
        self._buffer_chars += len(text)
        if self._buffer_chars >= self._coalesce_chars or (self._flush_first_chunk and self._streamed_chars == 0):
            await self.flush()

    async def flush(self) -> None:
        """Flush buffered text to Slack with chat.appendStream."""
        if self._fallback_to_post_message or not self._buffer:
            return
        if not self._stream_ts:
            self._fallback_to_post_message = True
            return

        text = "".join(self._buffer)
        markdown_text = _outbound_slack_text(text)
        self._buffer = []
        self._buffer_chars = 0
        try:
            response = await _call_slack_api(
                self._slack_client,
                "chat.appendStream",
                channel=self._channel_id,
                ts=self._stream_ts,
                markdown_text=markdown_text,
            )
            _ensure_ok(response)
            self._streamed_chars += len(text)
        except SlackStreamUnsupported as exc:
            self._fallback_to_post_message = True
            logger.info(
                "Slack chat.appendStream unavailable; falling back to chat.postMessage",
                event="slack_stream_fallback",
                data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(exc)},
            )

    async def finish(self) -> None:
        """Flush and close the stream, or post a single fallback message."""
        if self._closed:
            return
        await self._append_rendered(self._citations.feed("", final=True))
        self._closed = True

        if not self._started:
            await self.start()

        if self._fallback_to_post_message:
            await self._stop_stream_best_effort()
            await self._post_message_fallback()
            return

        if self._sdk_streamer is not None:
            try:
                response = await _maybe_await(self._sdk_streamer.stop())
                _ensure_ok(_response_mapping(response))
                self._streamed_chars += self._sdk_unflushed_chars
                self._sdk_unflushed_chars = 0
                self._sync_sdk_stream_ts()
                return
            except SlackStreamUnsupported:
                self._fallback_to_post_message = True
            except Exception as exc:
                stream_exc = _classify_slack_exception(exc, "chat_stream.stop")
                if not isinstance(stream_exc, SlackStreamUnsupported):
                    raise stream_exc from exc
                self._fallback_to_post_message = True
                logger.info(
                    "Slack SDK chat_stream stop unavailable; falling back to chat.postMessage",
                    event="slack_stream_fallback",
                    data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(stream_exc)},
                )
            await self._stop_stream_best_effort()
            await self._post_message_fallback()
            return

        await self.flush()
        if self._fallback_to_post_message:
            await self._stop_stream_best_effort()
            await self._post_message_fallback()
            return
        if not self._stream_ts:
            await self._post_message_fallback()
            return

        try:
            response = await _call_slack_api(
                self._slack_client,
                "chat.stopStream",
                channel=self._channel_id,
                ts=self._stream_ts,
            )
            _ensure_ok(response)
        except SlackStreamUnsupported as exc:
            self._fallback_to_post_message = True
            logger.info(
                "Slack chat.stopStream unavailable; falling back to chat.postMessage",
                event="slack_stream_fallback",
                data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(exc)},
            )
            await self._post_message_fallback()

    async def finish_rendered(self, rendered: SlackRenderedResponse) -> None:
        """Close the stream with a Slack-rendered response."""
        if not rendered.blocks:
            if rendered.markdown_text:
                await self._append_rendered(rendered.markdown_text)
            await self.finish()
            return
        if self._closed:
            return

        if not self._started:
            await self.start()
        self._closed = True

        markdown_text = rendered.markdown_text.strip()
        if self._fallback_to_post_message:
            await self._stop_stream_best_effort()
            self._stream_ts = await post_slack_blocks_message(
                self._slack_client,
                channel_id=self._channel_id,
                thread_ts=self._thread_ts,
                text=rendered.fallback_text,
                blocks=_blocks_with_optional_markdown_prefix(markdown_text, rendered.blocks),
            )
            return

        if self._sdk_streamer is not None:
            try:
                response = await _maybe_await(
                    self._sdk_streamer.stop(
                        **_rendered_stop_kwargs(markdown_text=markdown_text, blocks=rendered.blocks)
                    )
                )
                _ensure_ok(_response_mapping(response))
                self._streamed_chars += self._sdk_unflushed_chars + len(markdown_text)
                self._sdk_unflushed_chars = 0
                self._sync_sdk_stream_ts()
                return
            except SlackStreamUnsupported:
                self._fallback_to_post_message = True
            except Exception as exc:
                stream_exc = _classify_slack_exception(exc, "chat_stream.stop")
                if not isinstance(stream_exc, SlackStreamUnsupported):
                    raise stream_exc from exc
                self._fallback_to_post_message = True
                logger.info(
                    "Slack SDK chat_stream stop unavailable; falling back to chat.postMessage",
                    event="slack_stream_fallback",
                    data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(stream_exc)},
                )
            await self._stop_stream_best_effort()
            self._stream_ts = await post_slack_blocks_message(
                self._slack_client,
                channel_id=self._channel_id,
                thread_ts=self._thread_ts,
                text=rendered.fallback_text,
                blocks=_blocks_with_optional_markdown_prefix(markdown_text, rendered.blocks),
            )
            return

        await self.flush()
        if self._fallback_to_post_message:
            await self._stop_stream_best_effort()
            self._stream_ts = await post_slack_blocks_message(
                self._slack_client,
                channel_id=self._channel_id,
                thread_ts=self._thread_ts,
                text=rendered.fallback_text,
                blocks=_blocks_with_optional_markdown_prefix(markdown_text, rendered.blocks),
            )
            return
        if not self._stream_ts:
            self._stream_ts = await post_slack_blocks_message(
                self._slack_client,
                channel_id=self._channel_id,
                thread_ts=self._thread_ts,
                text=rendered.fallback_text,
                blocks=_blocks_with_optional_markdown_prefix(markdown_text, rendered.blocks),
            )
            return

        try:
            response = await _call_slack_api(
                self._slack_client,
                "chat.stopStream",
                channel=self._channel_id,
                ts=self._stream_ts,
                **_rendered_stop_kwargs(markdown_text=markdown_text, blocks=rendered.blocks),
            )
            _ensure_ok(response)
        except SlackStreamUnsupported as exc:
            self._fallback_to_post_message = True
            logger.info(
                "Slack chat.stopStream unavailable; falling back to chat.postMessage",
                event="slack_stream_fallback",
                data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(exc)},
            )
            self._stream_ts = await post_slack_blocks_message(
                self._slack_client,
                channel_id=self._channel_id,
                thread_ts=self._thread_ts,
                text=rendered.fallback_text,
                blocks=_blocks_with_optional_markdown_prefix(markdown_text, rendered.blocks),
            )

    async def _stop_stream_best_effort(self) -> None:
        if not self._stream_ts:
            return
        try:
            response = await _call_slack_api(
                self._slack_client,
                "chat.stopStream",
                channel=self._channel_id,
                ts=self._stream_ts,
            )
            _ensure_ok(response)
        except SlackStreamError as exc:
            logger.debug(
                "Slack stream close skipped before fallback post",
                event="slack_stream_close_skipped",
                data={"channel_id": self._channel_id, "stream_ts": self._stream_ts, "reason": str(exc)},
            )

    def _sync_sdk_stream_ts(self) -> None:
        stream_ts = getattr(self._sdk_streamer, "_stream_ts", None)
        if isinstance(stream_ts, str) and stream_ts:
            self._stream_ts = stream_ts

    async def _post_message_fallback(self) -> None:
        full_text = "".join(self._full_text)
        text = full_text[self._streamed_chars :]
        if not self._streamed_chars:
            text = text.strip()
        if not text.strip() and self._streamed_chars:
            return
        if not text.strip():
            text = self._empty_fallback_text
        self._stream_ts = await _post_rendered_slack_message(
            self._slack_client,
            channel_id=self._channel_id,
            thread_ts=self._thread_ts,
            text=text,
        )


async def post_slack_message(slack_client: Any, *, channel_id: str, thread_ts: str | None, text: str) -> None:
    """Post agent Markdown using the same native renderer as Slack streams."""
    await _post_rendered_slack_message(
        slack_client, channel_id=channel_id, thread_ts=thread_ts, text=render_slack_citations(text)
    )


async def _post_rendered_slack_message(
    slack_client: Any, *, channel_id: str, thread_ts: str | None, text: str
) -> str | None:
    response = await _call_slack_api(
        slack_client,
        "chat.postMessage",
        channel=channel_id,
        thread_ts=thread_ts,
        markdown_text=_outbound_slack_text(text),
    )
    return _response_ts(_ensure_ok(response))


async def delete_slack_message(slack_client: Any, *, channel_id: str, ts: str) -> None:
    """Remove a bot message; retries may find it already deleted."""
    try:
        await slack_client.chat_delete(channel=channel_id, ts=ts)
    except SlackApiError as exc:
        if exc.response["error"] != "message_not_found":
            raise


async def post_slack_blocks_message(
    slack_client: Any,
    *,
    channel_id: str,
    thread_ts: str | None,
    text: str,
    blocks: Sequence[Mapping[str, Any]],
) -> str | None:
    """Post a Block Kit message.

    ``text`` is the notification/fallback string Slack shows where blocks cannot render.
    """
    response = await _call_slack_api(
        slack_client,
        "chat.postMessage",
        channel=channel_id,
        thread_ts=thread_ts,
        text=_outbound_slack_text(text),
        blocks=blocks,
    )
    return _response_ts(_ensure_ok(response))


async def update_slack_blocks_message(
    slack_client: Any,
    *,
    channel_id: str,
    ts: str,
    text: str,
    blocks: Sequence[Mapping[str, Any]],
) -> None:
    """Replace a posted Block Kit message in place via chat.update."""
    response = await _call_slack_api(
        slack_client,
        "chat.update",
        channel=channel_id,
        ts=ts,
        text=_outbound_slack_text(text),
        blocks=blocks,
    )
    _ensure_ok(response)


def _outbound_slack_text(text: str) -> str:
    return apply_slack_broad_mention_policy(text, policy=settings.SLACK_BROAD_MENTION_POLICY)


def _stream_recipient_kwargs(*, recipient_user_id: str | None, recipient_team_id: str | None) -> dict[str, str]:
    kwargs: dict[str, str] = {}
    if recipient_user_id:
        kwargs["recipient_user_id"] = recipient_user_id
    if recipient_team_id:
        kwargs["recipient_team_id"] = recipient_team_id
    return kwargs


def _markdown_text_chunk(text: str) -> dict[str, str]:
    return {"type": "markdown_text", "text": text}


def _rendered_stop_kwargs(*, markdown_text: str, blocks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"blocks": blocks}
    if markdown_text:
        kwargs["markdown_text"] = _outbound_slack_text(markdown_text)
    return kwargs


def _blocks_with_optional_markdown_prefix(
    markdown_text: str,
    blocks: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    if not markdown_text:
        return list(blocks)
    return [
        markdown_text_block(markdown_text),
        *blocks,
    ]


async def _call_slack_api(slack_client: Any, method_name: str, **kwargs: Any) -> Mapping[str, Any]:
    sdk_method_name = method_name.replace(".", "_")
    method = getattr(slack_client, sdk_method_name, None)
    if method is not None:
        try:
            return _response_mapping(await _maybe_await(method(**kwargs)))
        except Exception as exc:
            raise _classify_slack_exception(exc, method_name) from exc

    api_call = getattr(slack_client, "api_call", None)
    if api_call is None:
        raise SlackStreamUnsupported(f"Slack client does not expose {sdk_method_name} or api_call")
    try:
        return _response_mapping(await _maybe_await(api_call(method_name, json=kwargs)))
    except Exception as exc:
        raise _classify_slack_exception(exc, method_name) from exc


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _ensure_ok(response: Mapping[str, Any]) -> Mapping[str, Any]:
    if response.get("ok", True) is not False:
        return response
    error = str(response.get("error") or "slack_api_error")
    if error in STREAM_UNSUPPORTED_ERRORS:
        raise SlackStreamUnsupported(error)
    raise SlackStreamError(error)


def _response_mapping(response: Any) -> Mapping[str, Any]:
    if response is None:
        return {}
    if isinstance(response, Mapping):
        return response
    data = getattr(response, "data", None)
    if isinstance(data, Mapping):
        return data
    return {}


def _response_ts(response: Mapping[str, Any]) -> str | None:
    ts = response.get("ts")
    if isinstance(ts, str) and ts:
        return ts
    message = response.get("message")
    if isinstance(message, Mapping):
        message_ts = message.get("ts")
        if isinstance(message_ts, str) and message_ts:
            return message_ts
    return None


def _classify_slack_exception(exc: Exception, method_name: str) -> SlackStreamError:
    error = _exception_error_code(exc)
    if error in STREAM_UNSUPPORTED_ERRORS:
        return SlackStreamUnsupported(f"{method_name}: {error}")
    return SlackStreamError(f"{method_name}: {error or exc}")


def _exception_error_code(exc: Exception) -> str | None:
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        value = response.get("error")
        return str(value) if value else None
    data = getattr(response, "data", None)
    if isinstance(data, Mapping):
        value = data.get("error")
        return str(value) if value else None
    value = getattr(exc, "error", None)
    return str(value) if value else None
