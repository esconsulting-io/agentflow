"""Owned public agent events, independent of an HTTP response or SSE encoding."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Any

from agentflow_core.models.executable import Event
from agentflow_core.streaming.artifact_draft_projection import LiveDraftWithholder
from agentflow_core.streaming.event_json import event_to_public_dict, is_trace_phase_event
from agentflow_core.streaming.run_contract import CallbackChatAccepted
from agentflow_core.utils.serialization import safe_json_serialize

if TYPE_CHECKING:
    from agentflow_core.streaming.capacity import SseSlotLease


class AgentEventStream(AsyncIterator[dict[str, Any]]):
    """One subscriber owns the source and capacity even if it closes before reading."""

    def __init__(
        self,
        source: AsyncIterator[Any],
        *,
        lease: SseSlotLease | None = None,
        journaled: bool = False,
        include_trace_phases: bool = False,
    ) -> None:
        self._source, self._lease = source, lease
        self.journaled = journaled
        self.include_trace_phases = include_trace_phases
        self._withholder = LiveDraftWithholder()
        self._fallback_seq = 0
        self._closed = False

    async def __anext__(self) -> dict[str, Any]:
        if self._closed:
            raise StopAsyncIteration
        try:
            while True:
                event = await anext(self._source)
                if isinstance(event, Event):
                    if event.seq is None:
                        raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")
                    if not self.include_trace_phases and is_trace_phase_event(event):
                        continue
                    return await self._withholder.project(event_to_public_dict(event))
                payload = safe_json_serialize(event, max_depth=None)
                if not isinstance(payload, dict):
                    raise TypeError("Public agent event must be an object")
                payload.setdefault("seq", self._fallback_seq)
                self._fallback_seq += 1
                return payload
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self._source, "aclose", None)
            if close is not None:
                await close()
        finally:
            if self._lease is not None:
                self._lease.release()

    def take_source(self) -> tuple[AsyncIterator[Any], SseSlotLease | None]:
        """Transfer the exact source and capacity to a transport's existing owner."""
        if self._closed:
            raise RuntimeError("Agent event source is already closed or transferred")
        self._closed = True
        lease, self._lease = self._lease, None
        return self._source, lease


AgentDelivery = Callable[[AgentEventStream | CallbackChatAccepted], Any]
