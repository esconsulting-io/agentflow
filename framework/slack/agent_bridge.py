from __future__ import annotations

from collections.abc import AsyncIterable, Awaitable
from dataclasses import dataclass
import inspect
from typing import Any, Protocol

from framework.database.base import SLACK_THREAD_ORIGIN_TYPE
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event, EventType
from framework.slack.events import SlackTurn
from framework.slack.stream_sink import SlackStreamSink, post_slack_message

logger = get_logger()

DEFAULT_SLACK_AGENT_REF = "SlackAgent"
SLACK_CONVERSATION_ORIGIN_TYPE = SLACK_THREAD_ORIGIN_TYPE


@dataclass(frozen=True)
class SlackRuntimeRequest:
    """Framework-level request metadata for the lead-owned runtime service."""

    agent_ref: str
    message: str
    message_id: str
    origin_type: str
    origin_id: str
    origin_metadata: dict[str, Any]
    context_refs: list[dict[str, Any]]
    attachment_ids: list[str] | None
    session_context: dict[str, Any]
    stream: bool = False
    conversation_id: str | None = None
    title: str | None = None


class SlackRuntimeService(Protocol):
    """Runtime seam implemented by the app/service layer."""

    def stream_turn(self, request: SlackRuntimeRequest) -> AsyncIterable[Any] | Awaitable[AsyncIterable[Any]]:
        """Run the AgentFlow turn and return an async iterable of execution events."""
        ...


class SlackAgentBridge:
    """Bridge a normalized SlackTurn into AgentFlow runtime execution and Slack output."""

    def __init__(
        self,
        *,
        runtime_service: SlackRuntimeService,
        slack_client: Any,
        agent_ref: str = DEFAULT_SLACK_AGENT_REF,
        coalesce_chars: int = 600,
    ) -> None:
        self._runtime_service = runtime_service
        self._slack_client = slack_client
        self._agent_ref = agent_ref
        self._coalesce_chars = coalesce_chars

    async def handle_turn(
        self,
        turn: SlackTurn,
        *,
        attachment_ids: list[str] | None = None,
        conversation_id: str | None = None,
    ) -> None:
        if not turn.text and not turn.file_ids:
            logger.info(
                "Skipping Slack event without user text or files",
                event="slack_turn_skipped",
                data={"route": turn.route, "channel_id": turn.channel_id, "thread_ts": turn.thread_ts},
            )
            return

        request = build_runtime_request(
            turn,
            agent_ref=self._agent_ref,
            attachment_ids=attachment_ids,
            conversation_id=conversation_id,
        )
        sink = SlackStreamSink(
            slack_client=self._slack_client,
            channel_id=turn.channel_id,
            thread_ts=turn.thread_ts,
            coalesce_chars=self._coalesce_chars,
        )
        saw_answer_delta = False

        try:
            stream = await _resolve_stream(self._runtime_service.stream_turn(request))
            async for event in stream:
                delta = _answer_delta_text(event)
                if delta:
                    saw_answer_delta = True
                    await sink.append(delta)
                    continue
                if not saw_answer_delta:
                    final_text = _final_text(event)
                    if final_text:
                        await sink.append(final_text)
            await sink.finish()
        except Exception:
            logger.exception(
                "Slack AgentFlow turn failed",
                event="slack_turn_failed",
                data={"channel_id": turn.channel_id, "thread_ts": turn.thread_ts, "message_id": turn.message_id},
            )
            await post_slack_message(
                self._slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text="I hit an internal error while processing that request.",
            )


def build_runtime_request(
    turn: SlackTurn,
    *,
    agent_ref: str = DEFAULT_SLACK_AGENT_REF,
    attachment_ids: list[str] | None = None,
    conversation_id: str | None = None,
) -> SlackRuntimeRequest:
    """Build app-layer runtime metadata without importing FastAPI endpoint models."""
    message = turn.text
    if not message and turn.file_ids:
        message = "Please review the attached Slack file."
        if len(turn.file_ids) > 1:
            message = "Please review the attached Slack files."
    return SlackRuntimeRequest(
        agent_ref=agent_ref,
        message=message,
        message_id=turn.message_id,
        conversation_id=conversation_id,
        origin_type=SLACK_CONVERSATION_ORIGIN_TYPE,
        origin_id=turn.origin_id,
        origin_metadata=dict(turn.origin_metadata),
        context_refs=[dict(ref) for ref in turn.context_refs],
        attachment_ids=list(attachment_ids) if attachment_ids else None,
        session_context={
            "slack": {
                "route": turn.route,
                "team_id": turn.team_id,
                "enterprise_id": turn.enterprise_id,
                "channel_id": turn.channel_id,
                "thread_ts": turn.thread_ts,
                "message_ts": turn.message_ts,
                "event_ts": turn.event_ts,
                "user_id": turn.user_id,
                "file_ids": list(turn.file_ids),
            }
        },
        title=f"Slack {turn.channel_id}",
        stream=False,
    )


async def _resolve_stream(value: AsyncIterable[Any] | Awaitable[AsyncIterable[Any]]) -> AsyncIterable[Any]:
    if inspect.isawaitable(value):
        return await value
    return value


def _answer_delta_text(event: Any) -> str | None:
    if isinstance(event, str):
        return event
    if isinstance(event, dict):
        if event.get("type") != EventType.DELTA.value:
            return None
        metadata = event.get("metadata")
        if isinstance(metadata, dict) and metadata.get("content_type") == "reasoning":
            return None
        content = event.get("content")
        return content if isinstance(content, str) else None
    if not isinstance(event, Event) or event.type != EventType.DELTA or event.content is None:
        return None
    content_type = getattr(event.metadata, "content_type", None)
    if content_type == "reasoning":
        return None
    return event.content if isinstance(event.content, str) else None


def _final_text(event: Any) -> str | None:
    if isinstance(event, dict):
        if event.get("type") != EventType.END.value:
            return None
        content = event.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, dict):
            result = content.get("result")
            if isinstance(result, str):
                return result
            if isinstance(result, dict):
                for key in ("result", "content", "message", "text"):
                    value = result.get(key)
                    if isinstance(value, str) and value:
                        return value
            for key in ("content", "message", "text"):
                value = content.get(key)
                if isinstance(value, str) and value:
                    return value
        return None
    if not isinstance(event, Event) or event.type != EventType.END:
        return None
    content = event.content
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        for key in ("result", "content", "message", "text"):
            value = content.get(key)
            if isinstance(value, str) and value:
                return value
    return None
