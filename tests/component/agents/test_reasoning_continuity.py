"""
Tests for reasoning continuity: reasoning event emission, response_id chaining,
and reasoning_content passback in conversation history during tool-use.
"""

from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from framework.agents.agent import Agent
from framework.models.enums import MessageRole
from framework.models.executable import EventMetadata, EventType, ExecutionContext
from framework.services import ServiceRegistry
from tests.utils.mock_services import MockLLMService


class MockLLMServiceWithReasoning(MockLLMService):
    """MockLLMService that supports create_response() with reasoning metadata."""

    def __init__(self, reasoning_summary: str | None = None, response_id: str | None = None, **kwargs):
        super().__init__(**kwargs)
        self._reasoning_summary = reasoning_summary
        self._response_id = response_id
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
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
        response_metadata: dict[str, Any] | None = None,
        **kwargs,
    ):
        """Mock that populates response_metadata with reasoning data."""
        self._last_previous_response_id = (
            response_metadata.get("previous_response_id")
            if isinstance(response_metadata, dict)
            else None
        )

        if response_metadata is not None:
            if self._reasoning_summary:
                response_metadata["reasoning_summary"] = self._reasoning_summary
            if self._response_id:
                response_metadata["response_id"] = self._response_id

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


@pytest.fixture
def isolated_registry():
    """Provide clean service registry and restore after test."""
    original = ServiceRegistry._services.copy()
    ServiceRegistry._services.clear()
    yield
    ServiceRegistry._services.clear()
    ServiceRegistry._services.update(original)


class TestReasoningEventEmission:

    @pytest.mark.asyncio
    async def test_reasoning_summary_emitted_as_delta_event(self, isolated_registry):
        """When LLM returns reasoning_summary, chat() emits a delta with content_type='reasoning'."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_summary="The user asked about basic arithmetic.",
            responses=["Four."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent")

        context = ExecutionContext(call_id="test_reasoning")
        events = []
        async for event in agent.chat(
            messages=[{"role": "user", "content": "What is 2+2?"}],
            context=context,
        ):
            events.append(event)

        reasoning_events = [
            e for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and e.metadata.content_type == "reasoning"
        ]
        assert len(reasoning_events) == 1
        assert reasoning_events[0].content == "The user asked about basic arithmetic."

    @pytest.mark.asyncio
    async def test_no_reasoning_summary_emits_no_reasoning_event(self, isolated_registry):
        """When LLM returns no reasoning, no reasoning delta is emitted."""
        mock_llm = MockLLMServiceWithReasoning(responses=["Hello."])
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent")
        context = ExecutionContext(call_id="test_no_reasoning")
        events = []
        async for event in agent.chat(
            messages=[{"role": "user", "content": "Hi"}],
            context=context,
        ):
            events.append(event)

        reasoning_events = [
            e for e in events
            if e.type == EventType.DELTA
            and isinstance(e.metadata, EventMetadata)
            and getattr(e.metadata, "content_type", None) == "reasoning"
        ]
        assert len(reasoning_events) == 0

    @pytest.mark.asyncio
    async def test_reasoning_summary_included_in_final_delta(self, isolated_registry):
        """The final combined delta includes reasoning_summary for downstream consumers."""
        mock_llm = MockLLMServiceWithReasoning(
            reasoning_summary="Simple math problem.",
            responses=["Four."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent")
        context = ExecutionContext(call_id="test_final_delta")
        events = []
        async for event in agent.chat(
            messages=[{"role": "user", "content": "What is 2+2?"}],
            context=context,
        ):
            events.append(event)

        final_deltas = [
            e for e in events
            if e.type == EventType.DELTA and isinstance(e.content, dict) and "final_response" in e.content
        ]
        assert len(final_deltas) == 1
        assert final_deltas[0].content["reasoning_summary"] == "Simple math problem."


class TestResponseIdChaining:

    @pytest.mark.asyncio
    async def test_response_id_stored_in_context(self, isolated_registry):
        """When LLM returns a response_id, it's stored in context custom metrics."""
        mock_llm = MockLLMServiceWithReasoning(
            response_id="resp_abc123",
            responses=["Done."],
        )
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent")
        context = ExecutionContext(call_id="test_resp_id")
        async for _ in agent.chat(
            messages=[{"role": "user", "content": "hi"}],
            context=context,
        ):
            pass

        assert context.custom_metrics.get("last_response_id") == "resp_abc123"

    @pytest.mark.asyncio
    async def test_previous_response_id_passed_to_create_response(self, isolated_registry):
        """The agent passes last_response_id from context to create_response()."""
        mock_llm = MockLLMServiceWithReasoning(responses=["ok"])
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent")
        context = ExecutionContext(call_id="test_chain")
        context.add_custom_metric("last_response_id", "resp_previous")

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
        agent = Agent(name="TestAgent")
        agent.memory_manager.manage_conversation_history = AsyncMock(
            side_effect=lambda history, **kwargs: history
        )

        context = ExecutionContext(
            call_id="test_recover_chain",
            conversation_id="conv_recover_chain",
            conversation_history=[{"role": MessageRole.USER, "content": "follow up"}],
        )

        with (
            patch(
                "framework.agents.agent.ConversationService.get_last_response_id",
                new=AsyncMock(return_value="resp_persisted_latest"),
            ),
            patch(
                "framework.agents.agent.ExecutionService.record_text_segment",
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
                enable_retrieval=False,
                enable_planning=False,
                enable_reflection=False,
            ):
                pass

        assert mock_llm._last_previous_response_id == "resp_persisted_latest"

    @pytest.mark.asyncio
    async def test_response_id_persisted_in_conversation_metadata(self, isolated_registry):
        """Final assistant response_id is persisted in conversation metadata."""
        mock_llm = MockLLMServiceWithReasoning(
            response_id="resp_store_meta",
            responses=["Persist metadata."],
        )
        ServiceRegistry.register("llm_service", mock_llm)
        agent = Agent(name="TestAgent")
        agent.memory_manager.manage_conversation_history = AsyncMock(
            side_effect=lambda history, **kwargs: history
        )

        context = ExecutionContext(
            call_id="test_persist_meta",
            conversation_id="conv_persist_meta",
            conversation_history=[{"role": MessageRole.USER, "content": "hi"}],
        )

        with (
            patch(
                "framework.agents.agent.ExecutionService.record_text_segment",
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
                enable_retrieval=False,
                enable_planning=False,
                enable_reflection=False,
            ):
                pass

        mock_set_last_response_id.assert_awaited_once_with(
            "conv_persist_meta",
            "resp_store_meta",
        )


class TestReasoningContentPassback:

    @pytest.mark.asyncio
    async def test_reasoning_content_included_in_tool_use_history(self, isolated_registry):
        """When reasoning_content is returned with tool calls, it's included in the
        assistant message appended to conversation_history by ToolExecutor."""
        from framework.agents.tool_executor import ToolExecutor

        context = ExecutionContext(call_id="test_thinking")
        context.conversation_history = [{"role": "user", "content": "Calculate 5+3"}]

        tool_calls = [
            {
                "id": "call_math_1",
                "type": "function",
                "function": {"name": "simple_math", "arguments": '{"a": 5, "b": 3}'},
            }
        ]

        mock_tool_manager = Mock()
        mock_tool_manager.get_tool.return_value = None
        mock_memory_manager = AsyncMock()
        mock_memory_manager.manage_conversation_history = AsyncMock(
            side_effect=lambda history, **kw: history
        )

        executor = ToolExecutor(
            tool_manager=mock_tool_manager,
            sub_agents={},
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
            m for m in context.conversation_history
            if (m.get("role") == MessageRole.ASSISTANT or str(m.get("role")) == "assistant")
        ]
        assert len(assistant_msgs) >= 1
        assistant_msg = assistant_msgs[0]
        assert assistant_msg.get("reasoning_content") == "I need to add 5 and 3 together using the math tool."

    @pytest.mark.asyncio
    async def test_no_reasoning_content_omitted_from_history(self, isolated_registry):
        """When no reasoning_content is returned, the field is not included."""
        from framework.agents.tool_executor import ToolExecutor

        context = ExecutionContext(call_id="test_no_thinking")
        context.conversation_history = [{"role": "user", "content": "Do something"}]

        tool_calls = [
            {
                "id": "call_test_1",
                "type": "function",
                "function": {"name": "test_tool", "arguments": "{}"},
            }
        ]

        mock_tool_manager = Mock()
        mock_tool_manager.get_tool.return_value = None
        mock_memory_manager = AsyncMock()
        mock_memory_manager.manage_conversation_history = AsyncMock(
            side_effect=lambda history, **kw: history
        )

        executor = ToolExecutor(
            tool_manager=mock_tool_manager,
            sub_agents={},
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
            m for m in context.conversation_history
            if (m.get("role") == MessageRole.ASSISTANT or str(m.get("role")) == "assistant")
        ]
        assert len(assistant_msgs) >= 1
        assert "reasoning_content" not in assistant_msgs[0]
