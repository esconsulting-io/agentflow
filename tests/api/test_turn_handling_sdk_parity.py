from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow import AsyncAgentFlow, DevBypass, RunOptions
from agentflow.events import AgentStarted, FinalResponse, ReasoningDelta, SubAgentCompleted, SubAgentStarted, TextDelta
from app.asgi import app
from app.endpoints import conversations as conversations_endpoints, execution as execution_endpoints
from app.endpoints.shared import set_agent_registry
from app.middleware.auth0_middleware import Auth0User, get_current_principal, get_current_user
from framework.agents import agent as agent_module, tool_executor as tool_executor_module
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from framework.execution import request_preparation as request_preparation_module
from framework.models.executable import Event, EventMetadata, ExecutionContext
from framework.services.conversation_service import ConversationService
from framework.services.outbox_handlers import (
    HANDLER_COMPLETE_EXECUTION_PART,
    HANDLER_RECORD_AGENT_REASONING_SEGMENT,
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
)

pytestmark = [pytest.mark.api, pytest.mark.streaming, pytest.mark.sub_agents]


class _Registry:
    def __init__(self) -> None:
        self._agents: dict[str, Agent] = {}
        self._counter = 0

    def register(self, agent: Agent) -> str:
        self._counter += 1
        agent_id = f"trace-agent-{self._counter}"
        self._agents[agent_id] = agent
        return agent_id

    async def get_agent_by_id(self, agent_id: str, _use_cache: bool = True) -> Agent | None:
        return self._agents.get(agent_id)


class _TurnStore:
    def __init__(self) -> None:
        self.conversations: dict[str, SimpleNamespace] = {}
        self.parts: list[ConversationPartData] = []
        self.seq_by_conversation: dict[str, int] = {}

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _conversation(
        self,
        conversation_id: str,
        *,
        user_id: str,
        agent_id: str,
        metadata: dict[str, Any] | None,
        source: str | None = None,
        source_id: str | None = None,
        source_metadata: dict[str, Any] | None = None,
    ):
        now = self._now()
        conv = SimpleNamespace(
            id=conversation_id,
            title="New Conversation",
            user_id=user_id,
            agent_id=agent_id,
            agent_config=None,
            metadata=dict(metadata or {}),
            source=source,
            source_id=source_id,
            source_metadata=source_metadata,
            created_at=now,
            updated_at=now,
            is_active=True,
        )
        self.conversations[conversation_id] = conv
        return conv

    async def get_conversation(self, conversation_id: str):
        return self.conversations.get(conversation_id)

    async def ensure_conversation(
        self,
        *,
        user_id: str,
        conversation_id: str,
        title: str = "New Conversation",
        agent_id: str,
        agent_config: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        source: str | None = None,
        source_id: str | None = None,
        source_metadata: dict[str, Any] | None = None,
    ):
        if conversation_id in self.conversations:
            return self.conversations[conversation_id], False
        conv = self._conversation(
            conversation_id,
            user_id=user_id,
            agent_id=agent_id,
            metadata=metadata,
            source=source,
            source_id=source_id,
            source_metadata=source_metadata,
        )
        conv.title = title
        conv.agent_config = agent_config
        return conv, True

    async def create_conversation(self, **kwargs):
        conv, _ = await self.ensure_conversation(**kwargs)
        return conv

    async def reserve_seq_block(self, conversation_id: str, block_size: int | None = None) -> int:
        start = self.seq_by_conversation.get(conversation_id, 0)
        self.seq_by_conversation[conversation_id] = start + (block_size or ConversationService.DEFAULT_SEQ_BLOCK_SIZE)
        return start

    def _append_part(self, part: ConversationPartData) -> ConversationPartData:
        self.parts.append(part)
        self.parts.sort(key=lambda p: (p.conversation_id, p.seq, p.id))
        return part

    async def add_user_message_part(
        self,
        conversation_id: str,
        content: str,
        seq: int,
        enrichment_data: dict[str, Any] | None = None,
        turn_input: dict[str, Any] | None = None,
        root_call_id: str | None = None,
        parent_call_id: str | None = None,
        part_id: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> ConversationPartData:
        if turn_input is not None:
            enrichment_data = {**(enrichment_data or {}), "turn_input": turn_input}
        return self._append_part(
            ConversationPartData(
                id=part_id or f"user_{conversation_id}_{seq}",
                conversation_id=conversation_id,
                part_type="user",
                seq=seq,
                content=content,
                enrichment_data=enrichment_data,
                root_call_id=root_call_id,
                parent_call_id=parent_call_id,
                extra_metadata=extra_metadata,
                started_at=self._now(),
            )
        )

    async def get_conversation_parts(
        self,
        conversation_id: str,
        parent_call_id: str | None = "__unset__",
        limit: int | None = None,
        offset: int = 0,
        min_seq: int | None = None,
    ) -> list[ConversationPartData]:
        parts = [p for p in self.parts if p.conversation_id == conversation_id]
        if parent_call_id != "__unset__":
            parts = [p for p in parts if p.parent_call_id == parent_call_id]
        if min_seq is not None:
            parts = [p for p in parts if p.seq > min_seq]
        parts.sort(key=lambda p: (p.seq, p.id))
        if limit is not None:
            parts = parts[offset : offset + limit]
        elif offset:
            parts = parts[offset:]
        return list(parts)

    async def get_sub_agent_history(
        self,
        conversation_id: str,
        tool_name: str,
        before_seq: int,
    ) -> list[ConversationPartData]:
        request_call_ids = {
            p.call_id
            for p in self.parts
            if p.conversation_id == conversation_id
            and p.part_type == "sub_agent_request"
            and p.tool_name == tool_name
            and p.seq < before_seq
        }
        return [
            p
            for p in await self.get_conversation_parts(conversation_id)
            if p.parent_call_id in request_call_ids
            and p.part_type in {"user", AGENT_TEXT_PART_TYPE}
            and p.seq < before_seq
        ]

    async def get_pending_injections(
        self,
        _conversation_id: str,
        _parent_call_id: str,
        _exclude_part_ids: set[str] | None = None,
    ) -> list[ConversationPartData]:
        return []

    async def start_execution_part(
        self,
        *,
        call_id: str,
        conversation_id: str,
        tool_name: str,
        part_type: str,
        input_data: dict[str, Any],
        parent_call_id: str | None,
        root_call_id: str | None,
        display_metadata: dict[str, Any] | None,
        seq: int,
        status: str,
    ) -> ConversationPartData:
        return self._append_part(
            ConversationPartData(
                id=call_id,
                conversation_id=conversation_id,
                part_type=part_type,
                seq=seq,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                tool_name=tool_name,
                input_data=input_data,
                display_metadata=display_metadata,
                status=status,
                started_at=self._now(),
            )
        )

    async def complete_execution_part(
        self,
        *,
        part_id: str,
        output_data: dict[str, Any] | None = None,
        error_info: dict[str, Any] | None = None,
        status: str = "completed",
        seq: int | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> ConversationPartData | None:
        request_part = next((p for p in self.parts if p.id == part_id), None)
        if request_part is None:
            return None
        request_part.status = status
        request_part.completed_at = self._now()
        response_type = "sub_agent_response" if request_part.part_type == "sub_agent_request" else "tool_response"
        return self._append_part(
            ConversationPartData(
                id=f"resp_{part_id}",
                conversation_id=request_part.conversation_id,
                part_type=response_type,
                seq=seq if isinstance(seq, int) else request_part.seq,
                call_id=request_part.call_id,
                parent_call_id=request_part.parent_call_id,
                root_call_id=request_part.root_call_id,
                tool_name=request_part.tool_name,
                output_data=output_data,
                error_info=error_info,
                extra_metadata=extra_metadata,
                status=status,
                started_at=self._now(),
                completed_at=self._now(),
            )
        )

    async def record_delegated_query(
        self,
        conversation_id: str,
        parent_call_id: str,
        root_call_id: str | None,
        content: str,
        seq: int,
    ) -> ConversationPartData:
        return self._append_part(
            ConversationPartData(
                id=f"delegated_{parent_call_id}_{seq}",
                conversation_id=conversation_id,
                part_type="user",
                seq=seq,
                content=content,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                started_at=self._now(),
            )
        )

    async def record_agent_text_segment(
        self,
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        content: str,
        seq: int,
        extra_metadata: dict[str, Any] | None = None,
        part_id: str | None = None,
        status: str | None = None,
        started_at: datetime | str | None = None,
        completed_at: datetime | str | None = None,
    ) -> ConversationPartData:
        started_dt = started_at if isinstance(started_at, datetime) else self._now()
        completed_dt = completed_at if isinstance(completed_at, datetime) else None
        return self._append_part(
            ConversationPartData(
                id=part_id or f"seg_{call_id}_{seq}_{len(self.parts)}",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=seq,
                content=content,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                extra_metadata=extra_metadata,
                status=status,
                started_at=started_dt,
                completed_at=completed_dt,
            )
        )

    async def record_agent_reasoning_segment(
        self,
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        content: str,
        seq: int,
        extra_metadata: dict[str, Any] | None = None,
        part_id: str | None = None,
        status: str | None = None,
        started_at: datetime | str | None = None,
        completed_at: datetime | str | None = None,
    ) -> ConversationPartData:
        started_dt = started_at if isinstance(started_at, datetime) else self._now()
        completed_dt = completed_at if isinstance(completed_at, datetime) else started_dt
        return self._append_part(
            ConversationPartData(
                id=part_id or f"seg_{call_id}_{seq}_{len(self.parts)}",
                conversation_id=conversation_id,
                part_type="agent_reasoning",
                seq=seq,
                content=content,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                extra_metadata=extra_metadata,
                status=status,
                started_at=started_dt,
                completed_at=completed_dt,
            )
        )

    async def begin_assistant_message_state(
        self,
        *,
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        seq: int,
        part_id: str,
        content: str = "",
        extra_metadata: dict[str, Any] | None = None,
    ) -> ConversationPartData:
        metadata = {"content_type": "text", "stream_state": "streaming", "partial": True, **(extra_metadata or {})}
        return await self.record_agent_text_segment(
            conversation_id=conversation_id,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content=content,
            seq=seq,
            extra_metadata=metadata,
            part_id=part_id,
            status="streaming",
        )

    async def checkpoint_assistant_message_state(
        self,
        *,
        part_id: str,
        content: str,
        stream_state: str = "streaming",
        error_info: dict[str, Any] | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> ConversationPartData | None:
        part = next((p for p in self.parts if p.id == part_id), None)
        if part is None:
            return None
        metadata = {"content_type": "text", "stream_state": stream_state, **(extra_metadata or {})}
        metadata["partial"] = stream_state in {"streaming", "failed_partial", "cancelled_partial"}
        part.content = content
        part.status = stream_state
        part.extra_metadata = metadata
        if error_info is not None:
            part.error_info = error_info
        if stream_state in {"completed", "failed_partial", "cancelled_partial"}:
            part.completed_at = self._now()
        return part

    async def log_execution_metrics(self, *_args, **_kwargs) -> None:
        return None

    async def get_last_response_id(self, conversation_id: str, *, provider: str | None = None) -> str | None:
        conv = self.conversations.get(conversation_id)
        if conv is None:
            return None
        state = ConversationService._deserialize_last_response_state(
            conv.metadata.get(ConversationService.LAST_RESPONSE_ID_METADATA_KEY)
        )
        if state is None:
            return None
        state_provider, response_id = state
        requested = ConversationService._normalize_last_response_provider(provider)
        if requested and requested != state_provider:
            return None
        return response_id

    async def set_last_response_id(self, conversation_id: str, response_id: str, provider: str | None) -> None:
        conv = self.conversations[conversation_id]
        conv.metadata[ConversationService.LAST_RESPONSE_ID_METADATA_KEY] = {
            "provider": ConversationService._normalize_last_response_provider(provider),
            "response_id": response_id,
        }
        conv.updated_at = self._now()

    async def clear_last_response_id(self, conversation_id: str) -> None:
        conv = self.conversations.get(conversation_id)
        if conv is not None:
            conv.metadata.pop(ConversationService.LAST_RESPONSE_ID_METADATA_KEY, None)
            conv.updated_at = self._now()


class _FakeDB:
    async def get_conversation_metrics(self, _conversation_id: str) -> list[Any]:
        return []

    async def get_conversation_attachments(self, _conversation_id: str) -> list[Any]:
        return []


class _TracingLLM:
    def __init__(self, sub_agent_name: str) -> None:
        self.sub_agent_name = sub_agent_name
        self.calls: list[dict[str, Any]] = []

    async def create_response(self, **kwargs):
        messages = deepcopy(kwargs["messages"])
        response_metadata = kwargs.get("response_metadata")
        previous_response_id = (
            response_metadata.get("previous_response_id") if isinstance(response_metadata, dict) else None
        )
        call_number = len(self.calls) + 1
        if isinstance(response_metadata, dict):
            response_metadata["response_id"] = f"resp_{call_number}"

        context = kwargs.get("context")
        self.calls.append(
            {
                "conversation_id": getattr(context, "conversation_id", None),
                "messages": messages,
                "previous_response_id": previous_response_id,
                "tools": deepcopy(kwargs.get("tools") or []),
            }
        )

        current_user = _last_user_content(messages)
        if "follow-up" in current_user.lower():
            return self._stream_text("Follow-up reasoning. ", "Follow-up answer.")
        if _has_tool_message_after_last_user(messages):
            return self._stream_text("Root reasoning after sub-agent. ", "Root final answer.")
        return self._stream_tool_call(call_number)

    async def _stream_tool_call(self, call_number: int):
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, reasoning_content="Root reasoning before delegation. "),
                    finish_reason=None,
                )
            ]
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id=f"call_trace_sub_agent_{call_number}",
                                type="function",
                                function=SimpleNamespace(
                                    name=self.sub_agent_name,
                                    arguments=json.dumps({"message": "Please solve the delegated part."}),
                                ),
                            )
                        ]
                    ),
                    finish_reason=None,
                )
            ]
        )
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="tool_calls")])

    async def _stream_text(self, reasoning: str, text: str):
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, reasoning_content=reasoning),
                    finish_reason=None,
                )
            ]
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=text, reasoning_content=None),
                    finish_reason=None,
                )
            ]
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, reasoning_content=None),
                    finish_reason="stop",
                )
            ]
        )


class _TracingSubAgent(SubAgent):
    def __init__(self, store: _TurnStore, name: str = "TraceSubAgent") -> None:
        super().__init__(
            name=name,
            description="Emits nested reasoning and a visible delegated answer",
            llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0},
        )
        self._store = store
        self.seen_history: list[list[dict[str, Any]]] = []

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        self.seen_history.append(deepcopy(context.conversation_history or []))
        reasoning_seq = context.next_seq()
        await self._store.record_agent_reasoning_segment(
            conversation_id=context.conversation_id or "",
            call_id=context.call_id,
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            content="Sub-agent private reasoning. ",
            seq=reasoning_seq,
            extra_metadata={"show_in_timeline": True},
        )
        yield Event.delta(
            call_id=context.call_id,
            content="Sub-agent private reasoning. ",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=EventMetadata(content_type="reasoning", show_in_timeline=True),
            seq=reasoning_seq,
        )

        answer_seq = context.next_seq()
        await self._store.record_agent_text_segment(
            conversation_id=context.conversation_id or "",
            call_id=context.call_id,
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            content="Sub-agent visible answer.",
            seq=answer_seq,
        )
        yield Event.delta(
            call_id=context.call_id,
            content="Sub-agent visible answer.",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=answer_seq,
        )


@pytest.fixture
def traced_runtime(monkeypatch):
    store = _TurnStore()
    registry = _Registry()

    async def _mock_user():
        return Auth0User(
            auth0_user_id="auth0|trace-user",
            email="trace@example.com",
            tenant_name="trace-tenant",
        )

    async def _noop_require_access(_conversation_id: str, _user_id: str):
        return None

    async def _mock_get_settings_service():
        class _Settings:
            async def get_settings(self, user_id: str) -> dict[str, Any]:  # noqa: ARG002
                return {}

        return _Settings()

    async def _mock_load_prompt_configs(_user_id: str) -> dict[str, Any]:
        return {}

    async def _mock_fetch_user_profile() -> dict[str, Any]:
        return {}

    async def _mock_try_acquire_request_lock(**_kwargs) -> bool:
        return True

    async def _mock_release_request_lock(*_args, **_kwargs) -> None:
        return None

    async def _mock_enqueue_outbox(handler: str, payload: dict[str, Any], **_kwargs) -> None:
        if handler == HANDLER_COMPLETE_EXECUTION_PART:
            await store.complete_execution_part(**payload)
        elif handler == HANDLER_RECORD_AGENT_REASONING_SEGMENT:
            seq = payload.get("seq")
            if not isinstance(seq, int):
                fallback = payload.get("fallback_content_seq")
                seq = max(fallback - 1, 0) if isinstance(fallback, int) else 0
            await store.record_agent_reasoning_segment(
                conversation_id=payload["conversation_id"],
                call_id=payload["call_id"],
                parent_call_id=payload.get("parent_call_id"),
                root_call_id=payload.get("root_call_id"),
                content=payload.get("content") or "",
                seq=seq,
                part_id=payload.get("part_id"),
                extra_metadata={"show_in_timeline": bool(payload.get("parent_call_id"))},
            )
        elif handler == HANDLER_RECORD_AGENT_TEXT_SEGMENT:
            await store.record_agent_text_segment(**payload)

    set_agent_registry(registry)
    app.dependency_overrides[get_current_user] = _mock_user
    app.dependency_overrides[get_current_principal] = _mock_user

    monkeypatch.setattr(request_preparation_module, "get_settings_service", _mock_get_settings_service)
    monkeypatch.setattr(request_preparation_module, "_load_prompt_configs", _mock_load_prompt_configs)
    monkeypatch.setattr(execution_endpoints, "_load_prompt_configs", _mock_load_prompt_configs)
    monkeypatch.setattr(execution_endpoints, "_fetch_user_profile", _mock_fetch_user_profile)
    monkeypatch.setattr(execution_endpoints, "require_conversation_access", _noop_require_access)
    monkeypatch.setattr(conversations_endpoints, "require_conversation_access", _noop_require_access)
    monkeypatch.setattr(execution_endpoints, "recall_archival", AsyncMock(return_value=None))
    monkeypatch.setattr(execution_endpoints, "refresh_tenant_artifact_types", AsyncMock(return_value=None))
    monkeypatch.setattr(execution_endpoints, "_generate_title_background", AsyncMock(return_value=None))
    monkeypatch.setattr(execution_endpoints, "schedule_memory_creation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(execution_endpoints, "try_acquire_request_lock", _mock_try_acquire_request_lock)
    monkeypatch.setattr(execution_endpoints, "release_request_lock", _mock_release_request_lock)
    monkeypatch.setattr(execution_endpoints.prompt_block_registry, "build_blocks", AsyncMock(return_value={}))
    monkeypatch.setattr(conversations_endpoints, "get_database", AsyncMock(return_value=_FakeDB()))

    for name in (
        "get_conversation",
        "ensure_conversation",
        "create_conversation",
        "reserve_seq_block",
        "add_user_message_part",
        "get_conversation_parts",
        "get_sub_agent_history",
        "get_pending_injections",
        "get_last_response_id",
        "set_last_response_id",
        "clear_last_response_id",
    ):
        monkeypatch.setattr(ConversationService, name, getattr(store, name))

    for name in (
        "start_execution_part",
        "complete_execution_part",
        "record_delegated_query",
        "record_agent_text_segment",
        "record_agent_reasoning_segment",
        "begin_assistant_message_state",
        "checkpoint_assistant_message_state",
        "log_execution_metrics",
    ):
        monkeypatch.setattr(execution_endpoints.ExecutionService, name, getattr(store, name))

    monkeypatch.setattr(agent_module, "enqueue_outbox", _mock_enqueue_outbox)
    monkeypatch.setattr(tool_executor_module, "enqueue_outbox", _mock_enqueue_outbox)

    try:
        yield registry, store
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_current_principal, None)
        set_agent_registry(None)


@pytest.mark.asyncio
async def test_delegated_turn_history_api_stream_timeline_and_sdk_parity(traced_runtime):
    registry, store = traced_runtime
    sub_agent = _TracingSubAgent(store)
    llm = _TracingLLM(sub_agent.name)
    agent = Agent(
        name="TraceMainAgent",
        description="Root agent for turn trace tests",
        llm_service=llm,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0},
        enable_planning=False,
        enable_reflection=False,
        max_turns=4,
    )
    agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)
    sub_agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)
    agent.register_sub_agent(sub_agent)
    agent_id = registry.register(agent)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        api_events = await _stream_chat(
            ac,
            agent_id=agent_id,
            conversation_id="conv_api_trace",
            message_id="msg_api_1",
            message="Use the trace sub-agent, then answer.",
        )
        follow_up_events = await _stream_chat(
            ac,
            agent_id=agent_id,
            conversation_id="conv_api_trace",
            message_id="msg_api_2",
            message="Follow-up: use the previous result.",
        )
        timeline_resp = await ac.get(
            "/api/v1/conversations/conv_api_trace/timeline",
            headers={"Authorization": "Bearer test-token"},
        )

    assert timeline_resp.status_code == 200
    timeline = timeline_resp.json()
    assert _wire_kinds(api_events) == [
        "agent:start",
        "agent:reasoning",
        "sub_agent:start",
        "sub_agent:reasoning",
        "sub_agent:text",
        "sub_agent:end",
        "agent:reasoning",
        "agent:text",
        "agent:end",
    ]
    assert _wire_kinds(follow_up_events) == ["agent:start", "agent:reasoning", "agent:text", "agent:end"]

    api_llm_calls = [call for call in llm.calls if call["conversation_id"] == "conv_api_trace"]
    assert len(api_llm_calls) == 3
    first_user_turn = _last_non_system(api_llm_calls[0]["messages"])
    assert _role(first_user_turn) == "user"
    assert first_user_turn["content"].startswith("Use the trace sub-agent, then answer.")
    assert "<system_reminders>" in first_user_turn["content"]
    assert api_llm_calls[0]["previous_response_id"] is None

    same_turn_messages = _without_system(api_llm_calls[1]["messages"])
    assistant_tool_turn = next(msg for msg in same_turn_messages if _role(msg) == "assistant" and msg.get("tool_calls"))
    assert assistant_tool_turn["reasoning_content"] == "Root reasoning before delegation. "
    tool_result_turn = next(msg for msg in same_turn_messages if _role(msg) == "tool")
    assert json.loads(tool_result_turn["content"]) == "Sub-agent visible answer."
    assert api_llm_calls[1]["previous_response_id"] == "resp_1"

    follow_up_messages = _without_system(api_llm_calls[2]["messages"])
    assert any(_role(msg) == "assistant" and msg.get("tool_calls") for msg in follow_up_messages)
    assert _role(follow_up_messages[-1]) == "user"
    assert follow_up_messages[-1]["content"].startswith("Follow-up: use the previous result.")
    assert "<system_reminders>" in follow_up_messages[-1]["content"]
    assert api_llm_calls[2]["previous_response_id"] == "resp_2"
    assert not any("Sub-agent private reasoning" in str(msg.get("content")) for msg in follow_up_messages)

    assistant_message = next(msg for msg in timeline["messages"] if msg["role"] == "assistant")
    assert assistant_message["content"] == "Root final answer."
    assert assistant_message["reasoningSummary"] == (
        "Root reasoning before delegation. \n\nRoot reasoning after sub-agent. "
    )
    assert _timeline_kinds(assistant_message["unifiedEvents"]) == [
        "agent:start",
        "agent:reasoning",
        "sub_agent:start",
        "sub_agent:reasoning",
        "sub_agent:text",
        "sub_agent:end",
        "agent:reasoning",
        "agent:text",
        "agent:end",
    ]
    api_parts = [part for part in store.parts if part.conversation_id == "conv_api_trace"]
    assert any(
        part.part_type == "agent_reasoning" and "Root reasoning before delegation" in (part.content or "")
        for part in api_parts
    )
    assert any(
        part.part_type == "agent_reasoning" and "Sub-agent private reasoning" in (part.content or "")
        for part in api_parts
    )
    assert any(part.part_type == "agent_text" and part.content == "Root final answer." for part in api_parts)
    assert not any(
        part.part_type == "agent_text" and ((part.extra_metadata or {}).get("content_type") == "reasoning")
        for part in api_parts
    )

    sdk_http = httpx.AsyncClient(transport=transport, base_url="http://test")
    try:
        async with AsyncAgentFlow(endpoint="http://test", strategy=DevBypass(), http_client=sdk_http) as client:
            conversation = await client.conversations.create(agent=agent_id, conversation_id="conv_sdk_trace")
            result = await conversation.send(
                "Use the trace sub-agent, then answer.",
                message_id="msg_sdk_1",
                options=RunOptions(verbose=True),
            )
            sdk_timeline = await client.conversations.timeline("conv_sdk_trace")
    finally:
        await sdk_http.aclose()

    assert result.text == "Root final answer."
    assert result.final_response == "Root final answer."
    assert result.reasoning_summary == "Root reasoning before delegation. Root reasoning after sub-agent."
    assert "Sub-agent private reasoning" not in result.reasoning_summary
    assert [type(event) for event in result.events] == [
        # The SDK preserves the same chronological stream, but projects wire
        # events into typed classes for callers replacing the frontend.
        AgentStarted,
        ReasoningDelta,
        SubAgentStarted,
        ReasoningDelta,
        TextDelta,
        SubAgentCompleted,
        ReasoningDelta,
        TextDelta,
        FinalResponse,
    ]
    assert result.events[0].type == "agent_started"
    assert [event.seq for event in result.events] == sorted(
        event.seq for event in result.events if event.seq is not None
    )

    sdk_assistant = next(msg for msg in sdk_timeline["messages"] if msg["role"] == "assistant")
    assert sdk_assistant["content"] == result.text
    assert sdk_assistant["reasoningSummary"] == (
        "Root reasoning before delegation. \n\nRoot reasoning after sub-agent. "
    )
    sdk_timeline_kinds = _timeline_kinds(sdk_assistant["unifiedEvents"])
    sdk_result_kinds = _sdk_kinds(result.events)
    assert sdk_timeline_kinds == sdk_result_kinds, json.dumps(
        {
            "timeline": sdk_timeline_kinds,
            "sdk": sdk_result_kinds,
            "parts": _part_debug(store.parts, conversation_id="conv_sdk_trace"),
        },
        indent=2,
        default=str,
    )


async def _stream_chat(
    client: AsyncClient,
    *,
    agent_id: str,
    conversation_id: str,
    message_id: str,
    message: str,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async with client.stream(
        "POST",
        f"/api/v1/agent/{agent_id}/chat",
        json={
            "message": message,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "stream": True,
            "verbose": True,
        },
        headers={"Authorization": "Bearer test-token"},
    ) as response:
        if response.status_code != 200:
            body = await response.aread()
            raise AssertionError(f"Expected 200, got {response.status_code}: {body.decode(errors='replace')}")
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            payload = line[6:]
            if payload == "[DONE]":
                break
            events.append(json.loads(payload))
    return events


def _role(message: dict[str, Any]) -> str:
    role = message.get("role")
    if hasattr(role, "value"):
        return str(role.value)
    return str(role)


def _without_system(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [msg for msg in messages if _role(msg) != "system"]


def _last_non_system(messages: list[dict[str, Any]]) -> dict[str, Any]:
    return _without_system(messages)[-1]


def _last_user_content(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if _role(message) == "user":
            content = message.get("content")
            return content if isinstance(content, str) else str(content)
    return ""


def _has_tool_message_after_last_user(messages: list[dict[str, Any]]) -> bool:
    last_user_index = max((i for i, msg in enumerate(messages) if _role(msg) == "user"), default=-1)
    return any(_role(msg) == "tool" for msg in messages[last_user_index + 1 :])


def _wire_kinds(events: list[dict[str, Any]]) -> list[str]:
    kinds: list[str] = []
    for event in events:
        event_type = event.get("type")
        metadata = event.get("metadata") or {}
        content = event.get("content") or {}
        if event_type == "start":
            kinds.append(f"{content.get('role')}:start")
        elif event_type == "delta":
            call_type = "sub_agent" if event.get("parent_call_id") else "agent"
            channel = "reasoning" if metadata.get("content_type") == "reasoning" else "text"
            kinds.append(f"{call_type}:{channel}")
        elif event_type == "end":
            kinds.append("sub_agent:end" if event.get("parent_call_id") else "agent:end")
    return kinds


def _timeline_kinds(events: list[dict[str, Any]]) -> list[str]:
    kinds: list[str] = []
    for event in events:
        call_type = event.get("call_type")
        event_type = event.get("type")
        metadata = event.get("metadata") or {}
        if event_type == "start":
            kinds.append(f"{call_type}:start")
        elif event_type == "delta":
            channel = "reasoning" if metadata.get("content_type") == "reasoning" else "text"
            kinds.append(f"{call_type}:{channel}")
        elif event_type == "end":
            kinds.append(f"{call_type}:end")
    return kinds


def _sdk_kinds(events: list[Any]) -> list[str]:
    kinds: list[str] = []
    for event in events:
        if event.type == "agent_started":
            kinds.append("agent:start")
        elif event.type == "reasoning_delta":
            kinds.append("sub_agent:reasoning" if event.parent_call_id else "agent:reasoning")
        elif event.type == "subagent_started":
            kinds.append("sub_agent:start")
        elif event.type == "text_delta":
            kinds.append("sub_agent:text" if event.parent_call_id else "agent:text")
        elif event.type == "subagent_completed":
            kinds.append("sub_agent:end")
        elif event.type == "final_response":
            kinds.append("agent:end")
    return kinds


def _part_debug(parts: list[ConversationPartData], *, conversation_id: str) -> list[dict[str, Any]]:
    return [
        {
            "id": part.id,
            "type": part.part_type,
            "seq": part.seq,
            "call_id": part.call_id,
            "parent_call_id": part.parent_call_id,
            "status": part.status,
            "content": part.content,
            "output_keys": sorted(part.output_data) if isinstance(part.output_data, dict) else None,
            "extra": part.extra_metadata,
            "completed": part.completed_at is not None,
        }
        for part in parts
        if part.conversation_id == conversation_id
    ]
