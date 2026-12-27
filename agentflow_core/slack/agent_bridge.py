from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping
import contextlib
from dataclasses import dataclass, field
from html import escape
import inspect
from typing import Any

from agentflow_core.agents.conversation_title_service import ConversationTitleService
from agentflow_core.artifacts.markers import iter_artifact_markers, split_artifact_markers
from agentflow_core.artifacts.progress import ARTIFACT_PROGRESS_CONTENT_TYPE
from agentflow_core.channels.runtime import ChannelRuntimeRequest, ChannelRuntimeService
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.conversation_management.conversation_service import (
    STALE_CONVERSATION_RUN_AFTER,
    ConversationService,
)
from agentflow_core.database.base import CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES, SLACK_THREAD_ORIGIN_TYPE
from agentflow_core.database.conversation_stream_notifications import (
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.live_content import TOOL_PROGRESS_CONTENT_TYPE
from agentflow_core.models.executable import Event, EventType, is_reasoning_content_type
from agentflow_core.models.response_policy import observe_reply
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.slack.assistant_surface import SLACK_ASSISTANT_WORKING_STATUS
from agentflow_core.slack.block_kit import render_slack_response, should_buffer_slack_block_kit_payload_prefix
from agentflow_core.slack.events import SLACK_NOTICE_METADATA, SlackTurn
from agentflow_core.slack.interactive import (
    INTERRUPTED_NOTICE_TEXT,
    REGENERATE_ALREADY_UPDATED_TEXT,
    SlackRegenerateRequest,
    build_interrupted_notice_blocks,
)
from agentflow_core.slack.stream_sink import (
    DEFAULT_SLACK_STREAM_BUFFER_CHARS,
    SlackStreamSink,
    delete_slack_message,
    post_slack_blocks_message,
    post_slack_message,
)
from agentflow_core.streaming.event_collection import visible_text_delta
from agentflow_core.utils.inline_prompt_block import InlinePromptBlock

logger = get_logger()

DEFAULT_SLACK_AGENT_REF = MAIN_AGENT_NAME
SLACK_CONVERSATION_ORIGIN_TYPE = SLACK_THREAD_ORIGIN_TYPE
_SLACK_STATUS_CONTENT_TYPES = frozenset({TOOL_PROGRESS_CONTENT_TYPE, ARTIFACT_PROGRESS_CONTENT_TYPE})
_SLACK_STATUS_MAX_CHARS = 140

# Admission conflicts that end when the conversation's current turn is accepted or finishes.
_CONVERSATION_BUSY_ERROR_CODES = frozenset({ErrorCode.TURN_IN_FLIGHT.value, ErrorCode.DUPLICATE_IN_FLIGHT.value})
# The durable run row is rechecked on every conversation wake; this interval covers a wake lost between processes
# and lets the wait reap a run whose owner died.
_BUSY_CONVERSATION_RECHECK_SECONDS = 30.0
# A competing turn that holds admission creates its run, and so wakes the conversation, within this window.
_BUSY_CONVERSATION_ADMISSION_SETTLE_SECONDS = 1.0
# A run whose owner died becomes reapable once it misses heartbeats for STALE_CONVERSATION_RUN_AFTER, so a queued
# reply always outlasts an orphaned run; a live turn still running after this long keeps the reply from starting.
SLACK_QUEUED_TURN_MAX_WAIT_SECONDS = STALE_CONVERSATION_RUN_AFTER.total_seconds() + _BUSY_CONVERSATION_RECHECK_SECONDS
SLACK_QUEUED_TURN_STATUS = "is waiting for the previous request in this thread to finish..."
SLACK_QUEUED_TURN_EXPIRED_TEXT = (
    "I'm still working on an earlier request in this conversation, so I didn't start this one. "
    "Send it again once that response arrives."
)


class SlackOutputDeliveryError(RuntimeError):
    """The agent finished, but its saved files could not be queued for delivery."""


class SlackQueuedTurnExpiredError(RuntimeError):
    """The conversation's in-flight turn outlasted the wait of a reply queued behind it."""


@dataclass
class _SlackTurnState:
    """Mutable progress of one Slack turn's answer stream."""

    saw_answer_delta: bool = False
    answer_parts: list[str] = field(default_factory=list)
    pending_render_parts: list[str] = field(default_factory=list)
    block_render_candidate: bool = True
    last_status: str | None = None
    rendered_chars: int = 0
    image_message_ts: str | None = None
    image_delivery_queued: bool = False


class SlackAgentBridge:
    """Bridge a normalized SlackTurn into AgentFlow runtime execution and Slack output."""

    def __init__(
        self,
        *,
        runtime_service: ChannelRuntimeService,
        slack_client: Any,
        agent_ref: str = DEFAULT_SLACK_AGENT_REF,
        coalesce_chars: int = DEFAULT_SLACK_STREAM_BUFFER_CHARS,
        status_callback: Callable[[str], Awaitable[None]] | None = None,
        streaming_enabled: bool = True,
        artifact_callback: Callable[[str, str | None], Awaitable[bool]] | None = None,
        progress_message_ts: str | None = None,
    ) -> None:
        self.delivered_ts: str | None = None
        self._runtime_service = runtime_service
        self._slack_client = slack_client
        self._agent_ref = agent_ref
        self._coalesce_chars = coalesce_chars
        self._status_callback = status_callback
        self._streaming_enabled = streaming_enabled
        self._artifact_callback = artifact_callback
        self._progress_message_ts = progress_message_ts

    async def handle_turn(
        self,
        turn: SlackTurn,
        *,
        attachment_ids: list[str] | None = None,
        conversation_id: str | None = None,
        message_id_override: str | None = None,
        regenerate_after_user_part_id: str | None = None,
    ) -> str | None:
        if not turn.text and not turn.file_ids:
            logger.info(
                "Skipping Slack event without user text or files",
                event="slack_turn_skipped",
                data={"route": turn.route, "channel_id": turn.channel_id, "thread_ts": turn.thread_ts},
            )
            return None

        effective_message_id = message_id_override or turn.message_id
        request = build_runtime_request(
            turn,
            agent_ref=self._agent_ref,
            attachment_ids=attachment_ids,
            conversation_id=conversation_id,
            message_id_override=effective_message_id,
            regenerate_after_user_part_id=regenerate_after_user_part_id,
        )
        sink = SlackStreamSink(
            slack_client=self._slack_client,
            channel_id=turn.channel_id,
            thread_ts=turn.thread_ts,
            recipient_user_id=turn.user_id,
            recipient_team_id=turn.team_id,
            coalesce_chars=self._coalesce_chars,
            streaming_enabled=self._streaming_enabled,
        )
        state = _SlackTurnState()

        stream = None
        try:
            with observe_reply(conversation_id, addressed=turn.route != "message.thread") as decision:
                stream = self._admitted_events(request, turn, message_id=effective_message_id)
                async for event in stream:
                    if _starts_image_generation(event) and state.image_message_ts is None:
                        state.image_message_ts = await self._post_image_placeholder(turn)
                    status = _assistant_status_text(event)
                    if status and status != state.last_status:
                        state.last_status = status
                        await self._emit_status_best_effort(status, turn, message_id=effective_message_id)
                    parent_call_id = event.parent_call_id if isinstance(event, Event) else event.get("parent_call_id")
                    if parent_call_id is not None:
                        continue
                    delta = _answer_delta_text(event)
                    if delta:
                        state.saw_answer_delta = True
                        state.answer_parts.append(delta)
                        if self._streaming_enabled and state.image_message_ts is None:
                            await self._stream_visible_prose(state, sink)
                        continue
                    if not state.saw_answer_delta:
                        final_text = _final_text(event)
                        if final_text:
                            state.answer_parts.append(final_text)
            if decision.declined and not state.answer_parts:
                logger.info(
                    "Agent chose to listen", event="slack_thread_no_reply", data={"conversation_id": conversation_id}
                )
                return None
            answer = await self._deliver_answer(state, sink, turn)
            self.delivered_ts = sink.stream_ts
            return answer
        except SlackOutputDeliveryError:
            logger.exception("Slack saved-output delivery failed", event="slack_output_delivery_failed")
            if sink.started:
                await _finalize_stream_best_effort(sink, turn, message_id=effective_message_id)
            await post_slack_message(
                self._slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text="Your response was saved, but I couldn't send its files to Slack. "
                "Open the conversation in AgentFlow to retrieve them.",
            )
            raise
        except SlackQueuedTurnExpiredError:
            logger.warning(
                "Slack reply waited out its bound behind an in-flight turn",
                event="slack_turn_queue_wait_expired",
                data={"channel_id": turn.channel_id, "thread_ts": turn.thread_ts, "message_id": effective_message_id},
            )
            await post_slack_message(
                self._slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text=SLACK_QUEUED_TURN_EXPIRED_TEXT,
            )
            return None
        except Exception as exc:
            logger.exception(
                "Slack AgentFlow turn failed",
                event="slack_turn_failed",
                data={"channel_id": turn.channel_id, "thread_ts": turn.thread_ts, "message_id": effective_message_id},
            )
            await self._report_turn_failure(
                exc,
                sink,
                turn,
                message_id=effective_message_id,
                regenerate_after_user_part_id=regenerate_after_user_part_id,
            )
            return None

        finally:
            close_stream = getattr(stream, "aclose", None)
            if close_stream is not None:
                try:
                    await close_stream()
                except Exception:
                    logger.exception("Slack turn stream cleanup failed", event="slack_turn_stream_cleanup_failed")
            # The durable delivery owns the placeholder once queueing succeeds.
            if (
                state.image_message_ts is not None
                and not state.image_delivery_queued
                and state.image_message_ts != self._progress_message_ts
            ):
                await delete_slack_message(self._slack_client, channel_id=turn.channel_id, ts=state.image_message_ts)

    async def _admitted_events(
        self, request: ChannelRuntimeRequest, turn: SlackTurn, *, message_id: str
    ) -> AsyncIterator[Any]:
        """Yield the turn's events, resubmitting it after the conversation's in-flight turn ends.

        Admission rejects a turn while another one is being admitted or running on the conversation; both
        conflicts precede the turn's first event. Regenerate supersedes in-flight runs and is never queued.
        """
        deadline: float | None = None
        while True:
            stream = aiter(await _resolve_stream(self._runtime_service.stream_turn(request)))
            try:
                try:
                    first_event = await anext(stream)
                except StopAsyncIteration:
                    return
                except Exception as exc:
                    busy_conversation_id = (
                        _busy_conversation_id(exc) if request.regenerate_after_user_part_id is None else None
                    )
                    if busy_conversation_id is None:
                        raise
                    loop = asyncio.get_running_loop()
                    if deadline is None:
                        deadline = loop.time() + SLACK_QUEUED_TURN_MAX_WAIT_SECONDS
                        logger.info(
                            "Slack reply queued behind the conversation's in-flight turn",
                            event="slack_turn_queued_behind_in_flight_turn",
                            data={
                                "conversation_id": busy_conversation_id,
                                "message_id": message_id,
                                "error_code": getattr(exc, "code", None),
                            },
                        )
                        await self._emit_status_best_effort(SLACK_QUEUED_TURN_STATUS, turn, message_id=message_id)
                    elif loop.time() >= deadline:
                        raise SlackQueuedTurnExpiredError(
                            f"Conversation {busy_conversation_id} still had a turn in flight after "
                            f"{SLACK_QUEUED_TURN_MAX_WAIT_SECONDS:.0f}s."
                        ) from exc
                    await _wait_for_conversation_turn_to_end(busy_conversation_id, deadline=deadline)
                    continue
                if deadline is not None:
                    await self._emit_status_best_effort(SLACK_ASSISTANT_WORKING_STATUS, turn, message_id=message_id)
                yield first_event
                async for event in stream:
                    yield event
                return
            finally:
                close_stream = getattr(stream, "aclose", None)
                if close_stream is not None:
                    await close_stream()

    async def _post_image_placeholder(self, turn: SlackTurn) -> str:
        payload = {
            "channel": turn.channel_id,
            "text": "Generating image…",
            "blocks": image_loading_blocks("Generating image…"),
        }
        if self._progress_message_ts is not None:
            await self._slack_client.chat_update(ts=self._progress_message_ts, **payload)
            return self._progress_message_ts
        posted = await self._slack_client.chat_postMessage(
            thread_ts=turn.thread_ts, metadata=SLACK_NOTICE_METADATA, **payload
        )
        image_message_ts = posted["ts"]
        if not isinstance(image_message_ts, str) or not image_message_ts:
            raise RuntimeError("Slack did not acknowledge the image placeholder.")
        return image_message_ts

    async def _stream_visible_prose(self, state: _SlackTurnState, sink: SlackStreamSink) -> None:
        """Stream the not-yet-rendered prose of the answer so far, holding back artifact markers."""
        raw_answer = "".join(state.answer_parts)
        prose, ids = split_artifact_markers(raw_answer)
        if ids and self._artifact_callback is not None:
            # Once an artifact is presented, keep the following text
            # with it for ordered durable delivery instead of streaming past it.
            prose = raw_answer[: next(iter_artifact_markers(raw_answer)).start()]
        # Retain an incomplete server marker across chunk boundaries.
        opening = prose.rfind("<")
        suffix = prose[opening:] if opening >= 0 else ""
        if suffix and ("<artifact-marker ".startswith(suffix) or suffix.startswith("<artifact-marker ")):
            prose = prose[:opening]
        delta = prose[state.rendered_chars :]
        state.rendered_chars = len(prose)
        if not delta:
            return
        if not state.block_render_candidate:
            await sink.append(delta)
            return
        state.pending_render_parts.append(delta)
        pending_text = "".join(state.pending_render_parts)
        if should_buffer_slack_block_kit_payload_prefix(pending_text):
            return
        state.block_render_candidate = False
        await sink.append(pending_text)
        state.pending_render_parts = []

    async def _deliver_answer(self, state: _SlackTurnState, sink: SlackStreamSink, turn: SlackTurn) -> str | None:
        raw_answer = "".join(state.answer_parts)
        answer_text, ids = split_artifact_markers(raw_answer)
        if self._artifact_callback is not None and ids:
            prefix_chars = state.rendered_chars if sink.started else 0
            if sink.started:
                await sink.finish()
            try:
                if state.image_message_ts is not None:
                    await self._slack_client.chat_update(
                        channel=turn.channel_id,
                        ts=state.image_message_ts,
                        text="Uploading image…",
                        blocks=image_loading_blocks("Uploading image…"),
                    )
                handled = await self._artifact_callback(raw_answer[prefix_chars:], state.image_message_ts)
            except Exception as exc:
                raise SlackOutputDeliveryError("Saved output files could not be queued for Slack.") from exc
            if handled:
                state.image_delivery_queued = True
                return answer_text.strip() or None
            # Non-file artifacts retain the ordinary prose response.
            remaining_text = answer_text[prefix_chars:].strip()
            if remaining_text:
                await post_slack_message(
                    self._slack_client, channel_id=turn.channel_id, thread_ts=turn.thread_ts, text=remaining_text
                )
            return answer_text.strip() or None
        if state.rendered_chars and len(answer_text) > state.rendered_chars:
            await sink.append(answer_text[state.rendered_chars :])
        answer_text = answer_text.strip()
        if state.block_render_candidate:
            rendered = render_slack_response(answer_text)
            await sink.finish_rendered(rendered)
        else:
            await sink.finish()
        return answer_text or None

    async def _report_turn_failure(
        self,
        exc: Exception,
        sink: SlackStreamSink,
        turn: SlackTurn,
        *,
        message_id: str,
        regenerate_after_user_part_id: str | None,
    ) -> None:
        if sink.started:
            await _finalize_stream_best_effort(sink, turn, message_id=message_id)
        if regenerate_after_user_part_id is not None and _is_regenerate_conflict(exc):
            await post_slack_message(
                self._slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text=REGENERATE_ALREADY_UPDATED_TEXT,
            )
        elif sink.started and turn.thread_ts is not None:
            await _post_interrupted_notice(self._slack_client, turn, thread_ts=turn.thread_ts, message_id=message_id)
        else:
            await post_slack_message(
                self._slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text="I hit an internal error while processing that request.",
            )

    async def _emit_status_best_effort(self, status: str, turn: SlackTurn, *, message_id: str) -> None:
        if self._status_callback is None:
            return
        try:
            await self._status_callback(status)
        except Exception:
            logger.exception(
                "Slack assistant stream status callback failed",
                event="slack_stream_status_callback_failed",
                data={"channel_id": turn.channel_id, "thread_ts": turn.thread_ts, "message_id": message_id},
            )


def slack_conversation_title(text: str) -> str:
    request = " ".join(text.split())
    return ConversationTitleService().get_fallback_title(request) if request else "Slack conversation"


def build_runtime_request(
    turn: SlackTurn,
    *,
    agent_ref: str = DEFAULT_SLACK_AGENT_REF,
    attachment_ids: list[str] | None = None,
    conversation_id: str | None = None,
    message_id_override: str | None = None,
    regenerate_after_user_part_id: str | None = None,
) -> ChannelRuntimeRequest:
    """Build app-layer runtime metadata without importing FastAPI endpoint models."""
    message = turn.text
    if not message and turn.file_ids:
        message = "Please review the attached Slack file."
        if len(turn.file_ids) > 1:
            message = "Please review the attached Slack files."
    return ChannelRuntimeRequest(
        agent_ref=agent_ref,
        message=message,
        message_id=message_id_override or turn.message_id,
        conversation_id=conversation_id,
        origin_type=SLACK_CONVERSATION_ORIGIN_TYPE,
        origin_id=turn.origin_id,
        origin_metadata=dict(turn.origin_metadata),
        context_refs=[dict(ref) for ref in turn.context_refs],
        attachment_ids=list(attachment_ids) if attachment_ids else None,
        prompt_blocks=[
            InlinePromptBlock(
                name="slack_context",
                scope="turn",
                message="user",
                body=(
                    "Request metadata, not authorization; tools must verify the originating message.\n"
                    f"  team_id: {escape(turn.team_id)}\n"
                    f"  channel_id: {escape(turn.channel_id)}\n"
                    f"  message_ts: {escape(turn.message_ts)}"
                ),
            )
        ],
        title=slack_conversation_title(turn.text),
        stream=True,
        regenerate_after_user_part_id=regenerate_after_user_part_id,
    )


async def _post_interrupted_notice(slack_client: Any, turn: SlackTurn, *, thread_ts: str, message_id: str) -> None:
    """Post the interrupted notice + Regenerate button after a mid-stream failure.

    The Regenerate button targets the effective persisted user part (``message_id``),
    which is the regenerate override on a re-run, so each retry chains to the live part
    rather than the original part the cascade has already marked replaced.
    """
    target = SlackRegenerateRequest(
        team_id=turn.team_id,
        channel_id=turn.channel_id,
        thread_ts=thread_ts,
        user_part_id=message_id,
    )
    try:
        await post_slack_blocks_message(
            slack_client,
            channel_id=turn.channel_id,
            thread_ts=turn.thread_ts,
            text=INTERRUPTED_NOTICE_TEXT,
            blocks=build_interrupted_notice_blocks(target),
        )
    except Exception:
        logger.exception(
            "Failed to post Slack interrupted notice after turn failure",
            event="slack_interrupted_notice_failed",
            data={"channel_id": turn.channel_id, "thread_ts": turn.thread_ts, "message_id": message_id},
        )


def _is_regenerate_conflict(exc: BaseException) -> bool:
    """Return True when a turn failure is the 409 raised by a losing/stale regenerate cascade.

    The regenerate cascade raises an HTTP 409 when the target user part was already
    replaced (a concurrent winner or a click on a stale notice). Detecting it by the
    duck-typed ``status_code`` avoids a framework-layer dependency on FastAPI.

    Invariant: on a regenerate re-run, the only reachable 409s are the cascade's
    "already replaced" / "concurrently replaced" conflicts (``app/endpoints/chat_preparation.py``).
    The other 409 sources are not on this path — duplicate-replay and turn-serialization are
    skipped for regenerate (``app/agent_start_service.py``) and the request lock keys on the
    unique ``regenerate_message_id`` uuid. So matching ``status_code == 409`` (gated on the caller
    having a ``regenerate_after_user_part_id``) precisely identifies the cascade conflict without a
    brittle ``detail`` substring. A future maintainer who adds a NEW 409 to the regenerate path must
    revisit this mapping, or it will be silently masked as "already updated".
    """
    return getattr(exc, "status_code", None) == 409


def _busy_conversation_id(exc: BaseException) -> str | None:
    """Return the conversation an admission conflict names as busy, or ``None`` for any other failure.

    ``framework`` cannot import the app's ``ApiError``, so the conflict is read from its exposed ``code`` and
    ``details``. Both conversation-level conflicts name the busy conversation; a duplicate of this same message
    names none, because waiting would replay a response that is already being delivered.
    """
    if getattr(exc, "code", None) not in _CONVERSATION_BUSY_ERROR_CODES:
        return None
    details = getattr(exc, "details", None)
    if not isinstance(details, Mapping):
        return None
    conversation_id = details.get("conversation_id")
    return conversation_id if isinstance(conversation_id, str) and conversation_id else None


async def _wait_for_conversation_turn_to_end(conversation_id: str, *, deadline: float) -> None:
    """Return once the conversation has no in-flight run, or at ``deadline``.

    Run admission, heartbeats, finalization and orphan reaping all wake the conversation after their commits, so
    the durable run row is rechecked on each wake. A competing turn still being admitted has no run yet; the wait
    then gives it a moment to create one before the caller resubmits.
    """
    loop = asyncio.get_running_loop()
    saw_active_run = False
    while True:
        cursor = await capture_conversation_stream_wake_cursor(conversation_id)
        runs = await ConversationService.list_runs(
            conversation_id, statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES), limit=1
        )
        run_active = bool(runs) and await ConversationService.reap_orphaned_run(runs[0]) is None
        if not run_active and saw_active_run:
            return
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        timeout = _BUSY_CONVERSATION_RECHECK_SECONDS if run_active else _BUSY_CONVERSATION_ADMISSION_SETTLE_SECONDS
        with contextlib.suppress(asyncio.TimeoutError):
            await wait_for_conversation_stream_change(cursor, timeout_seconds=min(timeout, remaining))
        if not run_active:
            return
        saw_active_run = True


async def _finalize_stream_best_effort(sink: SlackStreamSink, turn: SlackTurn, *, message_id: str) -> None:
    """Close an already-started Slack stream after a turn failure so the indicator stops.

    Finalizing flushes buffered text and stops the stream; it never re-raises because the
    originating turn failure has already been logged and reported.
    """
    try:
        await sink.finish()
    except Exception:
        logger.exception(
            "Failed to finalize Slack stream after turn failure",
            event="slack_stream_finalize_failed",
            data={"channel_id": turn.channel_id, "thread_ts": turn.thread_ts, "message_id": message_id},
        )


async def _resolve_stream(value: AsyncIterable[Any] | Awaitable[AsyncIterable[Any]]) -> AsyncIterable[Any]:
    if inspect.isawaitable(value):
        return await value
    return value


def _answer_delta_text(event: Any) -> str | None:
    if isinstance(event, Event):
        return visible_text_delta(event)
    if isinstance(event, dict):
        if event.get("type") != EventType.DELTA.value:
            return None
        metadata = event.get("metadata")
        if isinstance(metadata, dict):
            content_type = metadata.get("content_type")
            if is_reasoning_content_type(content_type):
                return None
        content = event.get("content")
        return content if isinstance(content, str) else None
    return None


def _assistant_status_text(event: Any) -> str | None:
    content: Any | None = None
    content_type: Any | None = None
    if isinstance(event, Event):
        if event.type != EventType.DELTA:
            return None
        content = event.content
        content_type = getattr(event.metadata, "content_type", None)
    elif isinstance(event, dict):
        if event.get("type") != EventType.DELTA.value:
            return None
        content = event.get("content")
        metadata = event.get("metadata")
        if isinstance(metadata, dict):
            content_type = metadata.get("content_type")
    else:
        return None

    if not isinstance(content, dict):
        return None
    payload_type = content.get("type")
    resolved_type = content_type if content_type in _SLACK_STATUS_CONTENT_TYPES else payload_type
    if resolved_type not in _SLACK_STATUS_CONTENT_TYPES:
        return None
    status = content.get("status")
    if not isinstance(status, str):
        return None
    return _normalize_assistant_status(status)


def _normalize_assistant_status(status: str) -> str | None:
    normalized = " ".join(status.split())
    if not normalized:
        return None
    if len(normalized) <= _SLACK_STATUS_MAX_CHARS:
        return normalized
    return normalized[: _SLACK_STATUS_MAX_CHARS - 3].rstrip() + "..."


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


def _starts_image_generation(event: Any) -> bool:
    event_type = event.type if isinstance(event, Event) else event.get("type") if isinstance(event, dict) else None
    content = event.content if isinstance(event, Event) else event.get("content") if isinstance(event, dict) else None
    return (
        event_type == EventType.START
        and isinstance(content, dict)
        and content.get("role") == "tool"
        and content.get("name") == "generate_image"
    )


def image_loading_blocks(status: str) -> list[dict[str, Any]]:
    """Slack-native loading card, replaced in place once the image is available."""
    return [
        {"type": "header", "text": {"type": "plain_text", "text": "🖼️  " + status}},
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": ":hourglass_flowing_sand: Your image will appear here when it’s ready."},
        },
        {"type": "divider"},
    ]
