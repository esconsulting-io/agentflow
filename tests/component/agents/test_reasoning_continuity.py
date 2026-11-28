"""
Tests for reasoning continuity: reasoning event emission, response_id chaining,
and reasoning_content passback in conversation history during tool-use.
"""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.endpoints.sse_event_shapes import stream_progress_event
from framework.agents.agent import Agent, _is_client_visible_content_delta
from framework.agents.sub_agent import SubAgent
from framework.cancellation import OperationCancelled
from framework.llm.litellm_service import InvalidPreviousResponseIdError
from framework.models.enums import MessageRole
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.services import ServiceRegistry
from framework.services.execution_contract import TERMINAL_OUTCOME_USER_STOPPED
from framework.services.outbox_handlers import HANDLER_RECORD_AGENT_TEXT_SEGMENT
from framework.utils.async_tasks import drain_background_tasks
from tests.fixtures.nonpersistent_agent import no_prompt_block_sources, nonpersistent_agent_admission  # noqa: F401
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.mock_services import MockLLMService

pytestmark = pytest.mark.usefixtures("no_prompt_block_sources")


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch,
        platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini", "xai/grok-4"}),
        tenant_id="tenant-a",
    )


class MockLLMServiceWithReasoning(MockLLMService):
    """MockLLMService that supports create_response() with reasoning metadata."""

    def __init__(
        self,
        reasoning_summary: str | None = None,
        response_id: str | None = None,
        reasoning_deltas: list[str] | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._reasoning_summary = reasoning_summary
        self._response_id = response_id
        self._reasoning_deltas = reasoning_deltas
        self._last_previous_response_id: str | None = None

    async def create_response(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        context: Any | None = None,
        _reasoning_effort: str | None = None,
        _tenant_id: str | None = None,
        response_metadata: dict[str, Any] | None = None,
        **kwargs,
    ):
        """Mock that populates response_metadata with reasoning data."""
        self._last_previous_response_id = (
            response_metadata.get("previous_response_id") if isinstance(response_metadata, dict) else None
        )

        if response_metadata is not None:
            if self._reasoning_summary:
                response_metadata["reasoning_summary"] = self._reasoning_summary
            if self._response_id:
                response_metadata["response_id"] = self._response_id

        if self._reasoning_deltas and stream:
            return self._stream_with_reasoning(messages)

        return await self.create_chat_completion(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            context=context,
            max_tokens=max_tokens,
            top_p=top_p,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            stop=stop,
            seed=seed,
            **kwargs,
        )

    async def _stream_with_reasoning(self, _messages: list[dict]):
        """Yield reasoning_content deltas followed by text deltas."""
        for delta_text in self._reasoning_deltas:
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(reasoning_content=delta_text, content=None),
                        finish_reason=None,
                    )
                ]
            )
        response_text = self.responses[0] if self.responses else "Done."
        for word in response_text.split():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=word + " ", reasoning_content=None),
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


class MockLLMServiceWithStaleResponseRecovery(MockLLMServiceWithReasoning):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.previous_response_attempts: list[str | None] = []

    async def create_response(self, *args, response_metadata: dict[str, Any] | None = None, **kwargs):
        previous_response_id = (
            response_metadata.get("previous_response_id") if isinstance(response_metadata, dict) else None
        )
        self.previous_response_attempts.append(previous_response_id)
        if previous_response_id and len(self.previous_response_attempts) == 1:
            raise InvalidPreviousResponseIdError(
                model=kwargs["model"],
                previous_response_id=previous_response_id,
                cause=RuntimeError(f"Response with id={previous_response_id} not found"),
            )
        return await super().create_response(*args, response_metadata=response_metadata, **kwargs)


@pytest.fixture
def isolated_registry(monkeypatch):
    """Provide clean service registry and restore after test."""
    original = ServiceRegistry._services.copy()
    ServiceRegistry._services.clear()
    monkeypatch.setattr(
        "framework.agents._prompt_mixin.load_db_prompt_blocks",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "framework.agents.agent.enqueue_outbox_and_apply",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.begin_assistant_message_state",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.checkpoint_assistant_message_state",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        AsyncMock(return_value=[]),
    )
    yield
    ServiceRegistry._services.clear()
    ServiceRegistry._services.update(original)


class TestReasoningEventEmission:
    @pytest.mark.asyncio
    async def test_chat_emits_thinking_progress_after_model_stream_opens_before_first_delta(self, isolated_registry):
        mock_llm = MockLLMServiceWithReasoning(responses=["Hello there."])
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        context = ExecutionContext(call_id="test_thinking_progress")
        events = []
        async for event, _payload in agent.chat(
            messages=[{"role": "user", "content": "Say hello"}],
            context=context,
        ):
            if event is not None:
                events.append(event)

        thinking_index = next(
            index
            for index, event in enumerate(events)
            if event.type == EventType.DELTA
            and isinstance(event.content, dict)
            and event.content.get("type") == "tool_progress"
            and event.content.get("phase") == "thinking"
        )
        first_text_index = next(
            index
            for index, event in enumerate(events)
            if event.type == EventType.DELTA and isinstance(event.content, str) and event.content
        )
        thinking_event = events[thinking_index]

        assert thinking_index < first_text_index
        assert thinking_event.content["status"] == "Thinking..."
        assert thinking_event.metadata.content_type == "tool_progress"
        assert thinking_event.metadata.show_in_timeline is False
        assert thinking_event.metadata.show_in_panel is False
        assert thinking_event.metadata.additional_data["live_output"] is True
        assert _is_client_visible_content_delta(thinking_event) is False

    def test_tool_progress_delta_is_not_client_visible_answer_content(self):
        progress_payload = stream_progress_event(
            root_call_id="test_prep_progress_visibility",
            parent_call_id="parent-progress",
            phase="prep_kb_search",
            status="Searching knowledge bases...",
            conversation_id="conv-progress",
        )
        progress_event = Event(
            EventType.DELTA,
            call_id=progress_payload["call_id"],
            parent_call_id=progress_payload["parent_call_id"],
            root_call_id=progress_payload["root_call_id"],
            content=progress_payload["content"],
            metadata=EventMetadata(
                content_type=progress_payload["metadata"]["content_type"],
                show_in_timeline=progress_payload["metadata"]["show_in_timeline"],
                show_in_panel=progress_payload["metadata"]["show_in_panel"],
                additional_data={"live_output": progress_payload["metadata"]["live_output"]},
            ),
        )

        assert progress_payload["parent_call_id"] == "parent-progress"
        assert _is_client_visible_content_delta(progress_event) is False

    @pytest.mark.asyncio
    async def test_reasoning_summary_emitted_as_delta_event(self, isolated_registry):
        """When LLM returns reasoning_summary, chat() emits a delta with content_type='reasoning'."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_summary="The user asked about basic arithmetic.",
            responses=["Four."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})

        context = ExecutionContext(call_id="test_reasoning")
        events = []
        async for event, _payload in agent.chat(
            messages=[{"role": "user", "content": "What is 2+2?"}],
            context=context,
        ):
            if event is not None:
                events.append(event)

        reasoning_events = [
            e
            for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and e.metadata.content_type == "reasoning"
        ]
        assert len(reasoning_events) == 1
        assert reasoning_events[0].content == "The user asked about basic arithmetic."

    @pytest.mark.asyncio
    async def test_completed_reasoning_summary_stays_visible_for_sub_agents(self, isolated_registry):
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_summary="I should inspect Salesforce before replying.",
            responses=["Done."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        context = ExecutionContext(
            call_id="test_subagent_reasoning",
            parent_call_id="parent_call",
            root_call_id="root_call",
        )
        events = []
        async for event, _payload in agent.chat(
            messages=[{"role": "user", "content": "Run the sub-agent"}],
            context=context,
        ):
            if event is not None:
                events.append(event)

        reasoning_events = [
            e
            for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and e.metadata.content_type == "reasoning"
        ]
        assert len(reasoning_events) == 1
        assert reasoning_events[0].metadata.show_in_timeline is True

    @pytest.mark.asyncio
    async def test_no_reasoning_summary_emits_no_reasoning_event(self, isolated_registry):
        """When LLM returns no reasoning, no reasoning delta is emitted."""
        mock_llm = MockLLMServiceWithReasoning(responses=["Hello."])
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        context = ExecutionContext(call_id="test_no_reasoning")
        events = []
        async for event, _payload in agent.chat(
            messages=[{"role": "user", "content": "Hi"}],
            context=context,
        ):
            if event is not None:
                events.append(event)

        reasoning_events = [
            e
            for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and getattr(e.metadata, "content_type", None) == "reasoning"
        ]
        assert len(reasoning_events) == 0

    @pytest.mark.asyncio
    async def test_streaming_reasoning_deltas_emitted_individually(self, isolated_registry):
        """Each reasoning_content delta from the LLM stream is yielded as a separate
        Event.delta with content_type='reasoning', not buffered until completion."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_deltas=["Analyzing ", "the ", "problem."],
            responses=["Four."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        context = ExecutionContext(call_id="test_streaming_reasoning")
        events = []
        async for event, _payload in agent.chat(
            messages=[{"role": "user", "content": "What is 2+2?"}],
            context=context,
        ):
            if event is not None:
                events.append(event)

        reasoning_events = [
            e
            for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and e.metadata.content_type == "reasoning"
        ]
        assert len(reasoning_events) == 3
        assert reasoning_events[0].content == "Analyzing "
        assert reasoning_events[1].content == "the "
        assert reasoning_events[2].content == "problem."

    @pytest.mark.asyncio
    async def test_streaming_reasoning_not_duplicated_by_completed_summary(self, isolated_registry):
        """When reasoning was already streamed via deltas, a completed summary
        in response_metadata must NOT emit a second reasoning event."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_deltas=["Step ", "by ", "step."],
            reasoning_summary="Step by step.",
            responses=["Result."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        context = ExecutionContext(call_id="test_no_dup")
        events = []
        async for event, _payload in agent.chat(
            messages=[{"role": "user", "content": "Solve this."}],
            context=context,
        ):
            if event is not None:
                events.append(event)

        reasoning_events = [
            e
            for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and e.metadata.content_type == "reasoning"
        ]
        assert len(reasoning_events) == 3, "Should have 3 streamed deltas, not 4 (no duplicate from completed summary)"

    @pytest.mark.asyncio
    async def test_reasoning_summary_included_in_terminal_payload(self, isolated_registry):
        """The terminal payload includes reasoning_summary for downstream consumers."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_summary="Simple math problem.",
            responses=["Four."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        context = ExecutionContext(call_id="test_final_delta")
        payloads = []
        async for event, payload in agent.chat(
            messages=[{"role": "user", "content": "What is 2+2?"}],
            context=context,
        ):
            # The terminal signal is never an Event on the delta channel, so no
            # dict-shaped Event can leak to a client-bound stream.
            if event is not None:
                assert not (
                    event.type == EventType.DELTA
                    and isinstance(event.content, dict)
                    and "final_response" in event.content
                )
            if payload is not None:
                payloads.append(payload)

        assert len(payloads) == 1
        assert payloads[0].reasoning_summary == "Simple math problem."
        assert payloads[0].final_response == "Four."

    @pytest.mark.asyncio
    async def test_root_agent_run_final_result_exposes_reasoning_summary_separately(self, isolated_registry):
        """Root agent END payloads keep the answer and reasoning channels separate."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_summary="Simple math problem.",
            responses=["Four."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        events = []
        async for event in agent.run(
            input="What is 2+2?",
            call_id="test_reasoning_result",
            stream=True,
            conversation_history=[],
        ):
            events.append(event)

        reasoning_events = [
            e
            for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and e.metadata.content_type == "reasoning"
        ]
        assert [e.content for e in reasoning_events] == ["Simple math problem."]

        final_end = next(e for e in reversed(events) if e.type == EventType.END)
        assert final_end.content["result"] == "Four."
        assert final_end.content["reasoning_summary"] == "Simple math problem."

    @pytest.mark.asyncio
    async def test_direct_sub_agent_run_final_result_exposes_reasoning_summary_separately(self, isolated_registry):
        """Direct sub-agent calls behave like root calls: answer in result, reasoning in its own field."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_summary="Simple math problem.",
            responses=["Four."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        sub_agent = SubAgent(name="TestSubAgent", llm_config={"model": "openai/gpt-5.4"})
        events = []
        async for event in sub_agent.run(
            input="What is 2+2?",
            call_id="test_direct_sub_agent_reasoning_result",
            stream=True,
            conversation_history=[],
        ):
            events.append(event)

        reasoning_events = [
            e
            for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and e.metadata.content_type == "reasoning"
        ]
        assert [e.content for e in reasoning_events] == ["Simple math problem."]

        final_end = next(e for e in reversed(events) if e.type == EventType.END)
        assert final_end.parent_call_id is None
        assert final_end.content["result"] == "Four."
        assert final_end.content["reasoning_summary"] == "Simple math problem."

    @pytest.mark.asyncio
    async def test_tool_called_sub_agent_excludes_reasoning_from_run_final_result(self, isolated_registry):
        """Sub-agents called as tools keep reasoning stream-visible but out of the returned tool result."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_summary="Simple math problem.",
            responses=["Four."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        sub_agent = SubAgent(name="TestSubAgent", llm_config={"model": "openai/gpt-5.4"})
        events = []
        async for event in sub_agent.run(
            input="What is 2+2?",
            call_id="test_sub_agent_reasoning_result",
            parent_call_id="parent_tool_call",
            root_call_id="root_call",
            stream=True,
            conversation_history=[],
        ):
            events.append(event)

        reasoning_events = [
            e
            for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and e.metadata.content_type == "reasoning"
        ]
        assert [e.content for e in reasoning_events] == ["Simple math problem."]

        final_end = next(e for e in reversed(events) if e.type == EventType.END)
        assert final_end.parent_call_id == "parent_tool_call"
        assert final_end.content["result"] == "Four."
        assert "reasoning_summary" not in final_end.content


class TestResponseIdChaining:
    @pytest.mark.asyncio
    async def test_response_id_stored_in_context(self, isolated_registry):
        """When LLM returns a response_id, it's stored in context custom metrics."""
        mock_llm = MockLLMServiceWithReasoning(
            response_id="resp_abc123",
            responses=["Done."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        context = ExecutionContext(call_id="test_resp_id")
        async for _ in agent.chat(
            messages=[{"role": "user", "content": "hi"}],
            context=context,
        ):
            pass

        assert context.custom_metrics.get("last_response_id") == "resp_abc123"
        assert context.custom_metrics.get("last_response_provider") == "openai"
        assert context.custom_metrics.get("last_response_model") == "openai/gpt-5.4"

    @pytest.mark.asyncio
    async def test_previous_response_id_passed_to_create_response(self, isolated_registry):
        """The agent passes last_response_id from context to create_response()."""
        mock_llm = MockLLMServiceWithReasoning(responses=["ok"])
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        context = ExecutionContext(call_id="test_chain")
        context.add_custom_metric("last_response_id", "resp_previous")
        context.add_custom_metric("last_response_provider", "openai")
        context.add_custom_metric("last_response_model", "openai/gpt-5.4")

        async for _ in agent.chat(
            messages=[{"role": "user", "content": "follow up"}],
            context=context,
        ):
            pass

        assert mock_llm._last_previous_response_id == "resp_previous"

    @pytest.mark.asyncio
    async def test_response_id_loaded_from_conversation_metadata_for_next_request(self, isolated_registry):
        """When context lacks last_response_id, _do loads it from conversation metadata."""
        mock_llm = MockLLMServiceWithReasoning(responses=["Recovered chain works."])
        ServiceRegistry.register("llm_service", mock_llm)
        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)

        context = ExecutionContext(
            call_id="test_recover_chain",
            conversation_id="conv_recover_chain",
            conversation_history=[{"role": MessageRole.USER, "content": "follow up"}],
        )

        with (
            patch(
                "framework.agents.agent.ConversationService.get_last_response_id",
                new=AsyncMock(return_value="resp_persisted_latest"),
            ) as mock_get_last_response_id,
            patch(
                "framework.agents.agent.ExecutionService.record_agent_text_segment",
                new=AsyncMock(),
            ),
            patch(
                "framework.agents.agent.ExecutionService.log_execution_metrics",
                new=AsyncMock(),
            ),
        ):
            async for _ in agent._do(
                "follow up",
                context,
                enable_reflection=False,
            ):
                pass

        mock_get_last_response_id.assert_awaited_once_with(
            "conv_recover_chain",
            provider="openai",
            model="openai/gpt-5.4",
        )
        assert mock_llm._last_previous_response_id == "resp_persisted_latest"

    @pytest.mark.asyncio
    async def test_response_id_persisted_in_conversation_metadata(self, isolated_registry):
        """Final assistant response_id is persisted in conversation metadata."""
        mock_llm = MockLLMServiceWithReasoning(
            response_id="resp_store_meta",
            responses=["Persist metadata."],
        )
        ServiceRegistry.register("llm_service", mock_llm)
        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)

        context = ExecutionContext(
            call_id="test_persist_meta",
            conversation_id="conv_persist_meta",
            conversation_history=[{"role": MessageRole.USER, "content": "hi"}],
        )

        with (
            patch(
                "framework.agents.agent.ExecutionService.record_agent_text_segment",
                new=AsyncMock(),
            ),
            patch(
                "framework.agents.agent.ExecutionService.log_execution_metrics",
                new=AsyncMock(),
            ),
            patch(
                "framework.agents.agent.ConversationService.get_last_response_id",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "framework.agents.agent.ConversationService.set_last_response_id",
                new=AsyncMock(),
            ) as mock_set_last_response_id,
        ):
            async for _ in agent._do(
                "hi",
                context,
                enable_reflection=False,
            ):
                pass

        mock_set_last_response_id.assert_awaited_once_with(
            "conv_persist_meta",
            "resp_store_meta",
            "openai",
            "openai/gpt-5.4",
        )
        assert context.custom_metrics.get("last_response_provider") == "openai"

    @pytest.mark.asyncio
    async def test_stale_previous_response_id_cleared_and_retried(self, isolated_registry):
        """A stale persisted response id is cleared before retrying with full history."""
        mock_llm = MockLLMServiceWithStaleResponseRecovery(
            response_id="resp_recovered",
            responses=["Recovered after clearing stale chain."],
        )
        ServiceRegistry.register("llm_service", mock_llm)
        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)

        context = ExecutionContext(
            call_id="test_stale_chain",
            conversation_id="conv_stale_chain",
            conversation_history=[{"role": MessageRole.USER, "content": "follow up"}],
        )

        with (
            patch(
                "framework.agents.agent.ConversationService.get_last_response_id",
                new=AsyncMock(return_value="resp_stale"),
            ),
            patch(
                "framework.agents.agent.ConversationService.clear_last_response_id",
                new=AsyncMock(),
            ) as mock_clear_last_response_id,
            patch(
                "framework.agents.agent.ConversationService.set_last_response_id",
                new=AsyncMock(),
            ) as mock_set_last_response_id,
            patch(
                "framework.agents.agent.ExecutionService.record_agent_text_segment",
                new=AsyncMock(),
            ),
            patch(
                "framework.agents.agent.ExecutionService.log_execution_metrics",
                new=AsyncMock(),
            ),
        ):
            async for _ in agent._do(
                "follow up",
                context,
                enable_reflection=False,
            ):
                pass

        assert mock_llm.previous_response_attempts == ["resp_stale", None]
        mock_clear_last_response_id.assert_awaited_once_with("conv_stale_chain")
        mock_set_last_response_id.assert_awaited_once_with(
            "conv_stale_chain",
            "resp_recovered",
            "openai",
            "openai/gpt-5.4",
        )
        assert context.custom_metrics.get("last_response_id") == "resp_recovered"
        assert context.custom_metrics.get("last_response_provider") == "openai"

    @pytest.mark.asyncio
    async def test_interrupted_tool_turn_clears_previous_response_id_before_new_user_turn(self, isolated_registry):
        """A new user turn after an interrupted tool turn falls back to full local history."""
        mock_llm = MockLLMServiceWithReasoning(
            response_id="resp_fresh_chain",
            responses=["Recovered from interrupted tool turn."],
        )
        ServiceRegistry.register("llm_service", mock_llm)
        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)

        context = ExecutionContext(
            call_id="test_interrupted_tool_turn",
            conversation_id="conv_interrupted_tool_turn",
            conversation_history=[
                {
                    "role": MessageRole.ASSISTANT,
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_pending",
                            "type": "function",
                            "function": {"name": "ask_question", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": MessageRole.TOOL,
                    "tool_call_id": "call_pending",
                    "name": "ask_question",
                    "content": '{"status":"cancelled","tool_call_id":"call_pending"}',
                },
            ],
        )

        with (
            patch(
                "framework.agents.agent.ConversationService.get_last_response_id",
                new=AsyncMock(return_value="resp_interrupted"),
            ),
            patch(
                "framework.agents.agent.ConversationService.clear_last_response_id",
                new=AsyncMock(),
            ) as mock_clear_last_response_id,
            patch(
                "framework.agents.agent.ConversationService.set_last_response_id",
                new=AsyncMock(),
            ) as mock_set_last_response_id,
            patch(
                "framework.agents.agent.ExecutionService.record_agent_text_segment",
                new=AsyncMock(),
            ),
            patch(
                "framework.agents.agent.ExecutionService.log_execution_metrics",
                new=AsyncMock(),
            ),
        ):
            async for _ in agent._do(
                "continue chatting",
                context,
                enable_reflection=False,
            ):
                pass

        assert mock_llm._last_previous_response_id is None
        mock_clear_last_response_id.assert_awaited_once_with("conv_interrupted_tool_turn")
        mock_set_last_response_id.assert_awaited_once_with(
            "conv_interrupted_tool_turn",
            "resp_fresh_chain",
            "openai",
            "openai/gpt-5.4",
        )
        assert context.custom_metrics.get("last_response_id") == "resp_fresh_chain"
        assert context.custom_metrics.get("last_response_provider") == "openai"

    @pytest.mark.asyncio
    async def test_cancelled_root_execution_clears_previous_response_id(self, isolated_registry):
        """Cancelled root executions clear the persisted response chain for the next turn."""

        finalized: list[dict] = []

        async def _record_finalize(**kwargs):
            finalized.append(kwargs)

        async def _cancelled_do(_self, _input, context, **_kwargs):
            # Mirror the real ``_do``: publish the finalizer from the ``finally``
            # so cancellation still reaches run()'s single metrics write.
            try:
                raise OperationCancelled(context.call_id)
                yield  # noqa: F841 — unreachable; required to make this an async generator matching _do's signature
            finally:
                context.finalize_execution_metrics = _record_finalize

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})

        with (
            nonpersistent_agent_admission(),
            patch.object(Agent, "_do", new=_cancelled_do),
            patch(
                "framework.services.conversation_service.ConversationService.clear_last_response_id",
                new=AsyncMock(),
            ) as mock_clear_last_response_id,
            patch(
                "framework.services.execution_service.ExecutionService.record_agent_text_segment",
                new=AsyncMock(),
            ),
            patch(
                "framework.services.execution_service.ExecutionService.log_execution_metrics",
                new=AsyncMock(),
            ),
        ):
            events = [
                event
                async for event in agent.run(
                    input="stop this",
                    stream=False,
                    conversation_id="conv_cancelled_chain",
                )
            ]

        assert events[-1].type == EventType.END
        assert events[-1].content["result"]["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED
        assert events[-1].metadata.additional_data["execution_status"] == "cancelled"
        mock_clear_last_response_id.assert_awaited_once_with("conv_cancelled_chain")
        # A cancellation is not a failure: the row records it as unsuccessful,
        # but carries no error type/message. And it is written exactly once.
        await drain_background_tasks(timeout=2.0)
        assert finalized == [{"success": False, "error_type": None, "error_message": None}]

    @pytest.mark.asyncio
    async def test_xai_previous_response_id_passed_to_create_response(self, isolated_registry):
        """xAI chains with its own stored response ids."""
        mock_llm = MockLLMServiceWithReasoning(responses=["ok"])
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(
            name="TestAgent",
            llm_config={"model": "xai/grok-4", "temperature": 0.7},
        )
        context = ExecutionContext(call_id="test_xai_chain")
        context.add_custom_metric("last_response_id", "7056b9a8-187f-934e-9316-0ff6ca15a009")
        context.add_custom_metric("last_response_provider", "xai")
        context.add_custom_metric("last_response_model", "xai/grok-4")

        async for _ in agent.chat(
            messages=[{"role": "user", "content": "follow up"}],
            context=context,
        ):
            pass

        assert mock_llm._last_previous_response_id == "7056b9a8-187f-934e-9316-0ff6ca15a009"

    @pytest.mark.asyncio
    async def test_mismatched_previous_response_id_not_passed_across_provider_switch(self, isolated_registry):
        """Provider switches fall back to full history instead of reusing the wrong pointer."""
        mock_llm = MockLLMServiceWithReasoning(responses=["ok"])
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        context = ExecutionContext(call_id="test_provider_switch")
        context.add_custom_metric("last_response_id", "7056b9a8-187f-934e-9316-0ff6ca15a009")
        context.add_custom_metric("last_response_provider", "xai")

        async for _ in agent.chat(
            messages=[{"role": "user", "content": "follow up"}],
            context=context,
        ):
            pass

        assert mock_llm._last_previous_response_id is None

    @pytest.mark.asyncio
    async def test_xai_response_id_persisted_in_conversation_metadata(self, isolated_registry):
        """xAI response ids are persisted with provider metadata."""
        mock_llm = MockLLMServiceWithReasoning(
            response_id="7056b9a8-187f-934e-9316-0ff6ca15a009",
            responses=["Persist metadata."],
        )
        ServiceRegistry.register("llm_service", mock_llm)
        agent = Agent(
            name="TestAgent",
            llm_config={"model": "xai/grok-4", "temperature": 0.7},
        )
        agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)

        context = ExecutionContext(
            call_id="test_xai_persist_meta",
            conversation_id="conv_xai_persist_meta",
            conversation_history=[{"role": MessageRole.USER, "content": "hi"}],
        )

        with (
            patch(
                "framework.agents.agent.ExecutionService.record_agent_text_segment",
                new=AsyncMock(),
            ),
            patch(
                "framework.agents.agent.ExecutionService.log_execution_metrics",
                new=AsyncMock(),
            ),
            patch(
                "framework.agents.agent.ConversationService.get_last_response_id",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "framework.agents.agent.ConversationService.set_last_response_id",
                new=AsyncMock(),
            ) as mock_set_last_response_id,
        ):
            async for _ in agent._do(
                "hi",
                context,
                enable_reflection=False,
            ):
                pass

        mock_set_last_response_id.assert_awaited_once_with(
            "conv_xai_persist_meta",
            "7056b9a8-187f-934e-9316-0ff6ca15a009",
            "xai",
            "xai/grok-4",
        )
        assert context.custom_metrics.get("last_response_provider") == "xai"


class TestReasoningContentPassback:
    @pytest.mark.asyncio
    async def test_reasoning_content_included_in_tool_use_history(self, isolated_registry):
        """When reasoning_content is returned with tool calls, it's included in the
        assistant message appended to conversation_history by ToolExecutor."""
        from framework.agents.tool_executor import ToolExecutor
        from framework.tools.tool_manager import ToolManager

        context = ExecutionContext(call_id="test_thinking")
        context.conversation_history = [{"role": "user", "content": "Calculate 5+3"}]

        tool_calls = [
            {
                "id": "call_math_1",
                "type": "function",
                "function": {"name": "simple_math", "arguments": '{"a": 5, "b": 3}'},
            }
        ]

        tool_manager = ToolManager("TestAgent")
        mock_memory_manager = AsyncMock()
        mock_memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kw: history)

        executor = ToolExecutor(
            tool_manager=tool_manager,
            memory_manager=mock_memory_manager,
            agent_name="TestAgent",
        )

        # Execute with reasoning_content
        async for _ in executor.execute(
            tool_calls=tool_calls,
            context=context,
            content="Let me calculate that.",
            reasoning_content="I need to add 5 and 3 together using the math tool.",
        ):
            pass

        # Find the assistant message in conversation history
        assistant_msgs = [
            m
            for m in context.conversation_history
            if (m.get("role") == MessageRole.ASSISTANT or str(m.get("role")) == "assistant")
        ]
        assert len(assistant_msgs) >= 1
        assistant_msg = assistant_msgs[0]
        assert assistant_msg.get("reasoning_content") == "I need to add 5 and 3 together using the math tool."

    @pytest.mark.asyncio
    async def test_no_reasoning_content_omitted_from_history(self, isolated_registry):
        """When no reasoning_content is returned, the field is not included."""
        from framework.agents.tool_executor import ToolExecutor
        from framework.tools.tool_manager import ToolManager

        context = ExecutionContext(call_id="test_no_thinking")
        context.conversation_history = [{"role": "user", "content": "Do something"}]

        tool_calls = [
            {
                "id": "call_test_1",
                "type": "function",
                "function": {"name": "test_tool", "arguments": "{}"},
            }
        ]

        tool_manager = ToolManager("TestAgent")
        mock_memory_manager = AsyncMock()
        mock_memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kw: history)

        executor = ToolExecutor(
            tool_manager=tool_manager,
            memory_manager=mock_memory_manager,
            agent_name="TestAgent",
        )

        async for _ in executor.execute(
            tool_calls=tool_calls,
            context=context,
            content="Executing tool.",
        ):
            pass

        assistant_msgs = [
            m
            for m in context.conversation_history
            if (m.get("role") == MessageRole.ASSISTANT or str(m.get("role")) == "assistant")
        ]
        assert len(assistant_msgs) >= 1
        assert "reasoning_content" not in assistant_msgs[0]


class TestReasoningPersistence:
    @pytest.mark.asyncio
    async def test_reasoning_summary_persisted_separately_from_final_text(self, isolated_registry):
        """Reasoning is persisted through the reasoning writer instead of being mixed into the result."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_deltas=["**Analyzing**", "\n\nThinking through the plan."],
            reasoning_summary="**Analyzing**\n\nThinking through the plan.",
            responses=["Final answer."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})
        agent.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)

        context = ExecutionContext(
            call_id="test_reasoning_persist",
            conversation_id="conv_reasoning_persist",
            conversation_history=[{"role": MessageRole.USER, "content": "Solve this."}],
        )

        with (
            patch(
                "framework.agents.agent.ConversationService.get_last_response_id",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "framework.agents.agent.ExecutionService.begin_assistant_message_state",
                new=AsyncMock(),
            ) as mock_begin_assistant_message_state,
            patch(
                "framework.agents.agent.enqueue_outbox_and_apply",
                new=AsyncMock(),
            ) as mock_enqueue_outbox_and_apply,
            patch(
                "framework.agents.agent.ExecutionService.checkpoint_assistant_message_state",
                new=AsyncMock(return_value=SimpleNamespace(id="durable_text")),
            ) as mock_checkpoint_assistant_message_state,
            patch(
                "framework.agents.agent.ExecutionService.record_agent_reasoning_segment",
                new=AsyncMock(),
            ) as mock_record_agent_reasoning_segment,
            patch(
                "framework.agents.agent.ExecutionService.log_execution_metrics",
                new=AsyncMock(),
            ),
        ):
            async for _ in agent._do(
                "Solve this.",
                context,
                enable_reflection=False,
            ):
                pass
            await asyncio.sleep(0)

        reasoning_calls = mock_record_agent_reasoning_segment.await_args_list
        completed_text_calls = [
            call
            for call in mock_checkpoint_assistant_message_state.await_args_list
            if call.kwargs.get("stream_state") == "completed"
        ]

        assert len(reasoning_calls) == 1
        assert reasoning_calls[0].kwargs["content"] == "**Analyzing**\n\nThinking through the plan."
        mock_begin_assistant_message_state.assert_not_awaited()
        mock_enqueue_outbox_and_apply.assert_awaited_once()
        handler_name, begin_payload = mock_enqueue_outbox_and_apply.await_args.args
        assert handler_name == HANDLER_RECORD_AGENT_TEXT_SEGMENT
        assert begin_payload["content"].strip() == "Final"
        assert len(completed_text_calls) == 1
        assert completed_text_calls[0].kwargs["content"].strip() == "Final answer."
        assert reasoning_calls[0].kwargs["seq"] < begin_payload["seq"]
