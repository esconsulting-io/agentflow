"""Helpers for publishing live tool/artifact stream payloads into timelines."""

import asyncio
import random
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.artifacts.specs import ARTIFACT_TYPE_MAX_LENGTH, ARTIFACT_TYPE_PATTERN
from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

    from framework.artifacts.defaults import ProgressPhrase

logger = get_logger()

TOOL_PROGRESS_CONTENT_TYPE = "tool_progress"
TOOL_RESULT_DELTA_CONTENT_TYPE = "tool_result_delta"
ARTIFACT_PROGRESS_CONTENT_TYPE = "artifact_progress"
ARTIFACT_RESULT_DELTA_CONTENT_TYPE = "artifact_result_delta"
LIVE_STREAM_CONTENT_TYPES = frozenset(
    {
        TOOL_PROGRESS_CONTENT_TYPE,
        TOOL_RESULT_DELTA_CONTENT_TYPE,
        ARTIFACT_PROGRESS_CONTENT_TYPE,
        ARTIFACT_RESULT_DELTA_CONTENT_TYPE,
    }
)


class ToolProgress(BaseModel):
    """Structured progress payload emitted by a running tool.

    ``show_in_panel`` controls whether a side panel opens. ``ToolProgress`` is
    independent of that flag: it marks a delta as live progress for the tool's
    inline result area whether or not the tool has a panel.
    """

    model_config = ConfigDict(extra="allow")

    type: Literal["tool_progress"] = TOOL_PROGRESS_CONTENT_TYPE
    phase: str
    status: str | None = None


class ToolResultDelta(BaseModel):
    """Structured partial result emitted by a running tool."""

    model_config = ConfigDict(extra="allow")

    type: Literal["tool_result_delta"] = TOOL_RESULT_DELTA_CONTENT_TYPE


class _ArtifactLivePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ArtifactProgress(_ArtifactLivePayload):
    """Structured progress payload for updating durable artifact state.

    This does not present the artifact. A tool's ordinary terminal result
    returns ``artifact_ids`` for the agent to consider presenting.
    """

    type: Literal["artifact_progress"] = ARTIFACT_PROGRESS_CONTENT_TYPE
    artifact_id: str = Field(pattern=ARTIFACT_ID_PATTERN.pattern)
    artifact_type: str = Field(pattern=ARTIFACT_TYPE_PATTERN.pattern, max_length=ARTIFACT_TYPE_MAX_LENGTH)
    phase: str
    status: str | None = None


class ArtifactResultDelta(_ArtifactLivePayload):
    """Structured partial result used to keep a durable artifact cache current."""

    type: Literal["artifact_result_delta"] = ARTIFACT_RESULT_DELTA_CONTENT_TYPE
    artifact_id: str = Field(pattern=ARTIFACT_ID_PATTERN.pattern)
    artifact_type: str = Field(pattern=ARTIFACT_TYPE_PATTERN.pattern, max_length=ARTIFACT_TYPE_MAX_LENGTH)
    conversation_id: str = Field(min_length=1)
    content: dict[str, Any]
    state: dict[str, Any] | None = None
    preview: dict[str, Any] | None = None
    created_by_part_id: str | None = None
    updated_by_part_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


def _payload_type(payload: Any) -> str | None:
    payload_type = payload.get("type") if isinstance(payload, dict) else getattr(payload, "type", None)
    return payload_type if isinstance(payload_type, str) else None


def get_live_stream_content_type(payload: Any) -> str | None:
    """Return the exact live stream content type for a supported payload."""
    payload_type = _payload_type(payload)
    return payload_type if payload_type in LIVE_STREAM_CONTENT_TYPES else None


def validate_live_stream_content_type(payload: Any) -> str | None:
    """Validate a newly emitted live payload and return its content type."""
    payload_type = get_live_stream_content_type(payload)
    if payload_type == ARTIFACT_PROGRESS_CONTENT_TYPE:
        ArtifactProgress.model_validate(payload)
    elif payload_type == ARTIFACT_RESULT_DELTA_CONTENT_TYPE:
        ArtifactResultDelta.model_validate(payload)
    return payload_type


def is_live_stream_content_type(content_type: Any) -> bool:
    """Return True when ``content_type`` is one of the live stream channels."""
    return isinstance(content_type, str) and content_type in LIVE_STREAM_CONTENT_TYPES


async def persist_live_stream_delta(
    output_data: dict[str, Any],
    *,
    content_type: str,
    call_id: str | None,
    conversation_id: str | None,
    tool_name: str | None = None,
) -> bool:
    """Persist a supported live stream delta for replay from the execution timeline."""
    label = (
        "progress"
        if content_type == TOOL_PROGRESS_CONTENT_TYPE
        else "result delta"
        if content_type == TOOL_RESULT_DELTA_CONTENT_TYPE
        else "artifact progress"
        if content_type == ARTIFACT_PROGRESS_CONTENT_TYPE
        else "artifact result delta"
        if content_type == ARTIFACT_RESULT_DELTA_CONTENT_TYPE
        else None
    )
    if label is None:
        return False
    if not call_id or not conversation_id:
        return False

    try:
        from framework.services.execution_service import ExecutionService

        normalized = dict(output_data)
        normalized["type"] = content_type
        updated = await ExecutionService.update_execution_part_progress(call_id, normalized)
        return updated is not None
    except Exception as exc:  # noqa: BLE001 - live streams should never fail tool execution
        logger.warning(
            f"Failed to persist live {label} for tool '{tool_name or '<unknown>'}'",
            data={
                "tool_name": tool_name,
                "call_id": call_id,
                "conversation_id": conversation_id,
                "error": str(exc),
            },
        )
        return False


class DeclarativeProgressEmitter:
    """Background timer that pushes declared ``ProgressPhrase`` lines onto a queue.

    Tools and sub-agents that declare ``progress_updates=(ProgressPhrase(...),)``
    on their decorator get one of these per execution. The emitter runs as an
    asyncio task while the wrapped coroutine (LLM call, sub-agent loop, etc.)
    executes. On each tick it places a ``ToolProgress`` payload onto ``queue``;
    the caller drains the queue alongside the wrapped work and yields each
    payload as an inline live-stream delta.

    Sequential mode (``randomize=False``, default): walks ``phrases`` left to
    right, clamping at the last entry. Artifacts use this so the phase mirrors
    actual generation progress.

    Randomized mode (``randomize=True``): picks ``random.choice`` each tick,
    avoiding immediate repeats when more than one phrase exists, for flavor
    variety across a single phase.
    """

    def __init__(
        self,
        phrases: "Sequence[ProgressPhrase]",
        *,
        interval_seconds: float,
        randomize: bool,
        queue_maxsize: int = 8,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be greater than zero")
        self._phrases = tuple(phrases)
        self._interval_seconds = float(interval_seconds)
        self._randomize = bool(randomize)
        self._queue: asyncio.Queue[ToolProgress] = asyncio.Queue(maxsize=queue_maxsize)
        self._task: asyncio.Task[None] | None = None
        self._last_random_index: int | None = None

    @property
    def queue(self) -> "asyncio.Queue[ToolProgress]":
        return self._queue

    def _build_payload(self, index: int) -> ToolProgress:
        phrase = self._phrases[index]
        return ToolProgress(phase=phrase.phase, status=phrase.status)

    def _pick_random_index(self) -> int:
        if len(self._phrases) == 1:
            return 0
        candidate = random.randrange(len(self._phrases))
        # Avoid immediate repeat so consecutive ticks never show the same line.
        if candidate == self._last_random_index:
            candidate = (candidate + 1) % len(self._phrases)
        self._last_random_index = candidate
        return candidate

    def start(self) -> None:
        """Begin emitting. Drops the first phrase onto the queue immediately."""
        if not self._phrases or self._task is not None:
            return
        first_index = self._pick_random_index() if self._randomize else 0
        # ``put_nowait`` is safe: the queue is freshly constructed and the
        # caller hasn't yet drained anything from it.
        self._queue.put_nowait(self._build_payload(first_index))
        self._task = asyncio.create_task(self._run(first_index))

    async def _run(self, first_index: int) -> None:
        index = first_index
        try:
            while True:
                await asyncio.sleep(self._interval_seconds)
                index = self._pick_random_index() if self._randomize else min(index + 1, len(self._phrases) - 1)
                try:
                    self._queue.put_nowait(self._build_payload(index))
                except asyncio.QueueFull:
                    # Consumer is behind; drop this tick rather than blocking.
                    continue
        except asyncio.CancelledError:
            raise

    async def stop(self) -> None:
        """Cancel the timer task. Safe to call multiple times."""
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 — defensive; never propagate emitter teardown failures
            logger.warning(
                "DeclarativeProgressEmitter task raised on cancel",
                event="progress_emitter.cancel_error",
                exc_info=True,
            )
