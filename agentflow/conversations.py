"""Interactive `Conversation` object returned by `client.conversations.create / .retrieve`.

Holds local state (current `ConversationInfo`, accumulated `Message` history)
and exposes `.send / .stream / .set_title / .delete / .refresh`. All streaming
hooks (PreToolUse, PostToolUse, OnEvent, OnApproval) execute here as the SSE
stream is drained.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import logging
import re
from typing import TYPE_CHECKING, Any
import uuid

from pydantic import BaseModel

from agentflow import errors
from agentflow.events import (
    ApprovalRequired,
    ErrorEvent,
    Event,
    FinalResponse,
    ReasoningDelta,
    TextDelta,
    ToolCallCompleted,
    ToolCallStarted,
    parse_event,
)
from agentflow.models import ConversationDetail, ConversationInfo, Message, RunResult
from agentflow.runs import Block, HookName, RunOptions, apply_block, invoke_hooks

if TYPE_CHECKING:  # pragma: no cover
    from agentflow._client import AsyncAgentFlow

logger = logging.getLogger("agentflow.conversations")
_LEGACY_HISTORY_FIELDS = frozenset({"conversation_history", "reset_conversation_history"})


def _mint_id() -> str:
    """Generate a UUID4-derived id for conversations and messages."""
    return uuid.uuid4().hex


class AsyncConversation:
    """Interactive multi-turn conversation bound to a single agent.

    Construct via `await client.conversations.create(agent="MainAgent")` or
    `await client.conversations.retrieve(conversation_id)`. The instance
    persists locally; the server-side row is created lazily on the first
    `send / stream`.
    """

    _agentflow_resource = True

    def __init__(
        self,
        *,
        client: AsyncAgentFlow,
        agent_id: str,
        info: ConversationInfo,
        messages: list[Message] | None = None,
    ) -> None:
        self._client = client
        self._transport = client._transport
        self._agent_id = agent_id
        self._info = info
        self.messages: list[Message] = list(messages or [])

    # Convenience accessors --------------------------------------------------

    @property
    def id(self) -> str:
        return self._info.id

    @property
    def agent_id(self) -> str:
        return self._agent_id

    @property
    def title(self) -> str | None:
        return self._info.title

    @property
    def info(self) -> ConversationInfo:
        return self._info

    def __repr__(self) -> str:
        return (
            f"AsyncConversation(id={self.id!r}, agent_id={self.agent_id!r}, "
            f"title={self.title!r}, messages={len(self.messages)})"
        )

    # Multi-turn execution ---------------------------------------------------

    async def send(
        self,
        message: str,
        *,
        message_id: str | None = None,
        options: RunOptions | None = None,
    ) -> RunResult:
        """Send a message; collect the typed event stream into a `RunResult`."""
        events: list[Event] = []
        async for event in self._run(message, message_id=message_id, options=options):
            events.append(event)
        return self._collect(events, options)

    async def stream(
        self,
        message: str,
        *,
        message_id: str | None = None,
        options: RunOptions | None = None,
    ) -> AsyncIterator[Event]:
        """Send a message and yield typed events as they arrive."""
        async for event in self._run(message, message_id=message_id, options=options):
            yield event

    async def set_title(self, title: str) -> str:
        new_title = await self._client.conversations.set_title(self.id, title=title)
        self._info = self._info.model_copy(update={"title": new_title})
        return new_title

    async def delete(self) -> None:
        await self._client.conversations.delete(self.id)

    async def refresh(self) -> ConversationDetail:
        """Reload `info` and `messages` from the server."""
        detail = await self._client.conversations.detail(self.id)
        self._info = ConversationInfo.model_validate(detail.model_dump(exclude={"messages"}))
        self.messages = list(detail.messages)
        return detail

    # Internal ---------------------------------------------------------------

    async def _run(
        self,
        message: str,
        *,
        message_id: str | None,
        options: RunOptions | None,
    ) -> AsyncIterator[Event]:
        run_options = self._resolved_options(options)
        prompt = self._format_prompt(message, run_options.response_model)
        body = run_options.to_chat_payload(prompt)
        for field in _LEGACY_HISTORY_FIELDS.intersection(body):
            logger.warning(
                "Ignoring unsupported SDK request field %r; conversation history is rebuilt server-side", field
            )
            body.pop(field, None)
        body["conversation_id"] = self.id
        body["message_id"] = message_id or _mint_id()

        self.messages.append(
            Message.model_validate(
                {
                    "id": body["message_id"],
                    "message_id": body["message_id"],
                    "role": "user",
                    "content": message,
                }
            )
        )

        async for raw in self._transport.stream_sse(
            "POST",
            f"/api/v1/agent/{self.agent_id}/chat",
            json_body=body,
        ):
            event = parse_event(raw)
            if await self._should_drop(event, "OnEvent", run_options):
                continue
            hook_name = self._hook_for(event)
            if hook_name and await self._should_drop(event, hook_name, run_options):
                continue
            if isinstance(event, FinalResponse):
                self._record_assistant(event)
            yield event

    def _resolved_options(self, options: RunOptions | None) -> RunOptions:
        defaults = self._client.defaults or RunOptions()
        return defaults.merge(options)

    @staticmethod
    def _format_prompt(message: str, response_model: type[BaseModel] | None) -> str:
        if response_model is None:
            return message
        schema = response_model.model_json_schema()
        return (
            f"{message}\n\nRespond with valid JSON matching this schema:\n```json\n{json.dumps(schema, indent=2)}\n```"
        )

    @staticmethod
    def _hook_for(event: Event) -> HookName | None:
        if isinstance(event, ToolCallStarted):
            return "PreToolUse"
        if isinstance(event, ToolCallCompleted):
            return "PostToolUse"
        if isinstance(event, ApprovalRequired):
            return "OnApproval"
        return None

    async def _should_drop(
        self,
        event: Event,
        name: HookName,
        options: RunOptions,
    ) -> bool:
        decision = await invoke_hooks(name, options=options, event=event, client=self._client)
        if isinstance(decision, Block):
            await apply_block(decision, name=name, event=event, client=self._client)
            return True
        return False

    def _record_assistant(self, event: FinalResponse) -> None:
        text = event.text or (event.result if isinstance(event.result, str) else "")
        if not text:
            return
        self.messages.append(
            Message.model_validate(
                {
                    "id": event.call_id,
                    "message_id": event.call_id,
                    "role": "assistant",
                    "content": text,
                }
            )
        )

    def _collect(self, events: list[Event], options: RunOptions | None) -> RunResult:
        run_options = self._resolved_options(options)
        text_chunks: list[str] = []
        root_reasoning_chunks: list[str] = []
        # Sub-agent reasoning is kept separately so the streamed-chunk fallback
        # below can still surface *some* reasoning when only sub-agents reasoned
        # and the server did not produce an aggregated ``reasoning_summary``.
        sub_agent_reasoning_chunks: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        final: FinalResponse | None = None
        error: str | None = None
        for event in events:
            if isinstance(event, TextDelta):
                text_chunks.append(event.text)
            elif isinstance(event, ReasoningDelta):
                if event.parent_call_id is None:
                    root_reasoning_chunks.append(event.text)
                else:
                    sub_agent_reasoning_chunks.append(event.text)
            elif isinstance(event, ToolCallCompleted):
                tool_calls.append(
                    {
                        "call_id": event.call_id,
                        "name": event.name,
                        "result": event.result,
                        "duration_ms": event.duration_ms,
                    }
                )
            elif isinstance(event, FinalResponse):
                final = event
            elif isinstance(event, ErrorEvent):
                error = event.message
        if error and final is None:
            raise errors.AgentFlowError(error)
        text = (final.text if final and final.text else "".join(text_chunks)).strip()
        final_reasoning = final.reasoning_summary if final else None
        if final and final_reasoning is None:
            metrics_reasoning = final.metrics.get("reasoning_summary")
            final_reasoning = metrics_reasoning if isinstance(metrics_reasoning, str) else None
        reasoning_summary = final_reasoning.strip() if final_reasoning else None
        # Fallback priority: prefer the root agent's reasoning when present, else
        # any sub-agent reasoning that streamed. Without the second tier, a
        # delegating root would silently produce ``reasoning_summary=None``
        # despite the sub-agent having reasoned visibly to the user.
        if reasoning_summary is None:
            fallback_chunks = root_reasoning_chunks or sub_agent_reasoning_chunks
            if fallback_chunks:
                reasoning_summary = "".join(fallback_chunks).strip() or None
        result = RunResult(
            text=text,
            agent_id=self.agent_id,
            conversation_id=self.id,
            message_id=final.call_id if final else None,
            final_response=final.result if final else None,
            reasoning_summary=reasoning_summary,
            tool_calls=tool_calls,
            events=list(events),
        )
        if run_options.response_model is not None and text:
            result.structured = _parse_json_block(text, run_options.response_model)
        return result


def _parse_json_block(text: str, model: type[BaseModel]) -> Any:
    """Extract a JSON payload from a Markdown fence (or the bare text) and validate."""
    candidate = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.DOTALL)
    if fence:
        candidate = fence.group(1)
    else:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            candidate = match.group(0)
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Could not parse JSON from response: {text[:200]}") from exc
    return model.model_validate(data)


__all__ = ["AsyncConversation"]
