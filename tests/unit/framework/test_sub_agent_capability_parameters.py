"""
Test sub-agent capability parameter handling.

Validates that sub-agents accept capability parameters without executing
actual LLM calls.
"""

from unittest.mock import Mock

from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field
import pytest

import framework
from framework.agents.agent import Agent
import framework.agents.sub_agent as sub_agent_module
from framework.agents.sub_agent import SubAgent
from framework.decorators.sub_agent import sub_agent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.models.executable import ExecutionContext
from framework.tools.registry import tool_registry

# Mark all tests in this module


@sub_agent(
    name="TestCapabilitySubAgent",
    description="Test sub-agent for capability parameter testing",
    parents=["MainAgent"],
    icon="cpu_chip",
)
class CapabilitySubAgentForTest(SubAgent):
    """Test sub-agent that should accept capability parameters."""

    pass


@sub_agent(
    name="TestApprovalSubAgent",
    description="Test sub-agent for approval configuration",
    parents=["MainAgent"],
    require_approval={"timeout_seconds": 120},
    icon="cpu_chip",
)
class ApprovalSubAgentForTest(SubAgent):
    """Test sub-agent that requires approval when exposed as a tool."""

    pass


class TypedHandoffInput(BaseModel):
    """Typed handoff payload for decorator coverage."""

    account_id: str = Field(..., description="Account identifier")
    action: str = Field(..., description="Requested action")


@sub_agent(
    name="TypedHandoffSubAgent",
    description="Test sub-agent for typed handoff",
    parents=["MainAgent"],
    input_model=TypedHandoffInput,
    icon="cpu_chip",
)
class TypedHandoffSubAgentForTest(SubAgent):
    """Test sub-agent with a custom handoff schema."""

    pass


@pytest.mark.parametrize("implementation", [SubAgent, TypedHandoffSubAgentForTest])
def test_catalog_schema_generation_is_bounded_by_implementation_not_agent_count(monkeypatch, implementation):
    """Large catalogs retain exact schemas without rebuilding one Pydantic model per agent."""
    expected = sub_agent_module._input_schema_openai(implementation, "Actual catalog agent")
    clean_schema = sub_agent_module.get_parameter_schema_clean
    builds = 0

    def counted_clean_schema(model):
        # Every schema compilation cleans exactly one generated Pydantic model.
        nonlocal builds
        builds += 1
        return clean_schema(model)

    sub_agent_module._catalog_input_schema_openai.cache_clear()
    monkeypatch.setattr(sub_agent_module, "get_parameter_schema_clean", counted_clean_schema)
    try:
        # More than the old 512-entry cache: a second ordered listing used to thrash it again.
        for _ in range(2):
            for index in range(830):
                name, description = f"OwnedAgent{index}", f"Private description {index}"
                definition = sub_agent_module.sub_agent_tool_definition(
                    implementation, name=name, description=description
                )
                assert definition == {
                    "type": "function",
                    "function": {"name": name, "description": description, "parameters": expected},
                }
                definition["function"]["parameters"]["properties"].clear()
        assert builds == 1
    finally:
        sub_agent_module._catalog_input_schema_openai.cache_clear()


class TestSubAgentCapabilityParameters:
    """Test that sub-agents properly handle capability parameters."""

    def test_sub_agent_can_be_created(self):
        """Test that sub-agents can be instantiated with capability config."""
        sub = CapabilitySubAgentForTest()
        assert sub.name == "TestCapabilitySubAgent"

    def test_sub_agent_config_values(self):
        """Test that sub-agent config reflects decorator parameters."""
        sub = CapabilitySubAgentForTest()

        # These should match the decorator parameters
        assert "model" not in sub.config.llm_config

    def test_sub_agent_partial_llm_config_adds_no_model(self):
        @sub_agent(
            name="PartialLlmConfigSubAgent", parents=["MainAgent"], llm_config={"temperature": 0.7}, icon="cpu_chip"
        )
        class PartialLlmConfigSubAgent(SubAgent):
            """Fixture PartialLlmConfigSubAgent."""

        sub = PartialLlmConfigSubAgent()

        assert sub.config.llm_config == {"temperature": 0.7}

    def test_sub_agent_tool_registration_preserves_approval_config(self):
        """Test that sub-agent tool registration reads class-level approval config."""
        parent = Agent(name="ParentAgent")
        sub = ApprovalSubAgentForTest()

        parent.register_sub_agent(sub)

        matching_tools = [tool for tool in parent.get_tools() if tool.name == sub.name]
        assert len(matching_tools) == 1
        assert matching_tools[0].approval_config is not None
        assert matching_tools[0].approval_config.enabled is True
        assert matching_tools[0].approval_config.timeout_seconds == 120

    def test_sub_agent_default_schema_keeps_model_and_reasoning_agent_owned(self):
        sub = CapabilitySubAgentForTest()

        for caller_only in ("model", "reasoning_effort", "temperature", "reasoning", "include_reasoning"):
            assert caller_only not in sub.args_schema.model_fields
            assert caller_only not in sub.input_schema_openai["properties"]
        assert Draft202012Validator(sub.input_schema_openai["properties"]["voice"]).is_valid(None)
        assert sub.input_schema_openai["properties"]["voice"]["anyOf"][0]["enum"] == [
            "default",
            "professional",
            "friendly",
            "candid",
            "quirky",
            "efficient",
            "nerdy",
            "cynical",
        ]
        assert sub.input_schema_openai["properties"]["voice"]["description"] == "Voice override."
        assert Draft202012Validator(sub.input_schema_openai["properties"]["style"]).is_valid(None)
        assert sub.input_schema_openai["properties"]["style"]["anyOf"][0]["enum"] == [
            "default",
            "balanced",
            "bullet-pointed",
            "narrative",
            "step-by-step",
        ]
        assert sub.input_schema_openai["properties"]["style"]["description"] == "Structure override."
        assert Draft202012Validator(sub.input_schema_openai["properties"]["verbosity"]).is_valid(None)
        assert sub.input_schema_openai["properties"]["verbosity"]["anyOf"][0]["enum"] == ["low", "medium", "high"]
        assert sub.input_schema_openai["properties"]["verbosity"]["description"] == "Detail level override."
        assert sub.input_schema_openai["properties"]["blocking"]["description"] == (
            "Wait for the result; false runs in background."
        )

    @pytest.mark.asyncio
    async def test_sub_agent_default_schema_rejects_payload_kwargs(self):
        """Standard sub-agent handoffs are message-only plus shared controls."""
        sub = CapabilitySubAgentForTest()

        with pytest.raises(ValueError, match="unexpected payload field\\(s\\): tool_scope"):
            async for _ in sub.execute_as_tool(message="Review this task.", tool_scope="no_tools"):
                pass

    def test_sub_agent_rejects_parent_agents_alias(self):
        """Sub-agent parent topology has exactly one spelling: parents."""
        with pytest.raises(TypeError, match="parent_agents"):

            @sub_agent(name="ParentAgentsAliasSubAgent", parent_agents=["MainAgent"], icon="cpu_chip")
            class ParentAgentsAliasSubAgent(SubAgent):
                """Fixture ParentAgentsAliasSubAgent."""

    def test_sub_agent_rejects_agent_alias(self):
        """The tool-scoping agent= spelling is not valid for sub-agent topology."""
        with pytest.raises(TypeError, match="agent"):

            @sub_agent(name="AgentAliasSubAgent", agent=["MainAgent"], icon="cpu_chip")
            class AgentAliasSubAgent(SubAgent):
                """Fixture AgentAliasSubAgent."""

    def test_sub_agent_empty_parents_clears_inherited_parent_names(self):
        """An explicit empty parents list should override inherited topology."""

        @sub_agent(name="InheritedParentSubAgent", parents=["MainAgent"], icon="cpu_chip")
        class InheritedParentSubAgent(SubAgent):
            """Fixture InheritedParentSubAgent."""

        @sub_agent(name="HiddenInheritedParentSubAgent", parents=[], icon="cpu_chip")
        class HiddenInheritedParentSubAgent(InheritedParentSubAgent):
            """Fixture HiddenInheritedParentSubAgent."""

        assert HiddenInheritedParentSubAgent._sub_agent_definition.parents == ()

    def test_sub_agent_evictable_defaults_to_true(self):
        """Sub-agent outputs are large synthesis answers; the @sub_agent
        decorator defaults ``evictable`` to True (opposite of @tool)."""

        @sub_agent(name="DefaultEvictableSubAgent", parents=["MainAgent"], icon="cpu_chip")
        class DefaultEvictableSubAgent(SubAgent):
            """Fixture DefaultEvictableSubAgent."""

        assert DefaultEvictableSubAgent._sub_agent_definition.evictable is True
        assert tool_registry.is_evictable("DefaultEvictableSubAgent") is True

    def test_sub_agent_evictable_can_be_disabled(self):
        """Individual sub-agents can opt out of eviction with evictable=False."""

        @sub_agent(name="NonEvictableSubAgent", parents=["MainAgent"], evictable=False, icon="cpu_chip")
        class NonEvictableSubAgent(SubAgent):
            """Fixture NonEvictableSubAgent."""

        assert NonEvictableSubAgent._sub_agent_definition.evictable is False
        assert tool_registry.is_evictable("NonEvictableSubAgent") is False

    def test_sub_agent_typed_handoff_schema(self):
        """Test that input_model controls the sub-agent tool schema."""
        sub = TypedHandoffSubAgentForTest()

        assert issubclass(sub.args_schema, TypedHandoffInput)
        schema = sub.input_schema_openai
        assert schema["required"] == ["account_id", "action"]
        assert set(schema["properties"]) == {
            "account_id",
            "action",
            "voice",
            "style",
            "verbosity",
            "blocking",
        }
        assert "message" not in schema["properties"]
        assert schema["properties"]["blocking"]["default"] is True

    def test_framework_exports_decorator_surface(self):
        """Test framework-level decorator imports for local extension code."""
        assert framework.sub_agent is sub_agent
        assert callable(framework.agent)
        assert callable(framework.tool)

    @pytest.mark.asyncio
    async def test_sub_agent_structured_handoff_fields_reach_prompt(self, monkeypatch):
        """Custom input_model fields should not be validated and then silently dropped.

        Extraction happens once in ``execute_as_tool``; the extracted prompt is
        the ``input`` it forwards to ``run`` (and thus ``_do``).
        """
        captured = {}

        async def fake_run(self, **kwargs):  # noqa: ARG001
            captured["input"] = kwargs["input"]
            if False:
                yield

        monkeypatch.setattr(SubAgent, "run", fake_run)
        sub = TypedHandoffSubAgentForTest()

        events = [
            event
            async for event in sub.execute_as_tool(
                message="Review this account",
                account_id="acct_123",
                action="summarize",
                blocking=False,
            )
        ]

        assert events == []
        assert captured["input"].startswith("Review this account")
        assert '"account_id": "acct_123"' in captured["input"]
        assert '"action": "summarize"' in captured["input"]
        assert '"blocking"' not in captured["input"]

    @pytest.mark.asyncio
    async def test_sub_agent_typed_handoff_without_message_strips_control_fields(self, monkeypatch):
        """Typed handoffs that omit ``message`` must still strip control fields from the prompt.

        Regression for the bug where the no-message path returned the full raw
        JSON, leaking ``blocking``/``model``/``temperature`` into the LLM input.
        """
        captured = {}

        async def fake_run(self, **kwargs):  # noqa: ARG001
            captured["input"] = kwargs["input"]
            if False:
                yield

        monkeypatch.setattr(SubAgent, "run", fake_run)
        sub = TypedHandoffSubAgentForTest()

        events = [
            event
            async for event in sub.execute_as_tool(
                message=None,
                account_id="acct_456",
                action="review",
                blocking=False,
                temperature=0.2,
            )
        ]

        assert events == []
        assert captured["input"].startswith("Structured input:\n")
        assert '"account_id": "acct_456"' in captured["input"]
        assert '"action": "review"' in captured["input"]
        # Control fields are infrastructure metadata and must never reach the prompt.
        assert '"blocking"' not in captured["input"]
        assert '"temperature"' not in captured["input"]

    @pytest.mark.asyncio
    async def test_sub_agent_do_preserves_multipart_message_content(self, monkeypatch):
        """Direct vision calls pass content parts through without JSON-string coercion."""
        captured = {}
        content_parts = [
            {"type": "text", "text": "Review this image"},
            {"type": "image_url", "image_url": {"url": "https://example.com/chart.png"}},
        ]

        class _StopAfterHandoff(Exception):
            pass

        async def fake_prepare_delegated_knowledge(agent_id, retrieval_options, input, request_context, **kwargs):  # noqa: ARG001
            # The delegated parent loop hands the run input to retrieval before anything else reads it.
            captured["input"] = input
            raise _StopAfterHandoff

        monkeypatch.setattr(
            "framework.knowledge.delegated_retrieval.prepare_delegated_knowledge", fake_prepare_delegated_knowledge
        )
        sub = TypedHandoffSubAgentForTest(llm_service=Mock())
        request_context = RuntimeContext(agent_invocation_mode=AgentInvocationMode.DELEGATED, memory_enabled=False)

        with pytest.raises(_StopAfterHandoff):
            async for _event in sub._do(
                content_parts, ExecutionContext(call_id="call_1"), request_context=request_context
            ):
                pass

        assert captured["input"] is content_parts

    @pytest.mark.asyncio
    async def test_execute_as_tool_rejects_empty_message_and_kwargs(self):
        """Calling `execute_as_tool` with no `message` and no payload kwargs
        used to JSON-serialize the empty kwargs dict, sending the LLM the
        useless string `"{}"`. Surface the misuse loudly instead."""
        sub = TypedHandoffSubAgentForTest()

        with pytest.raises(ValueError, match="payload kwargs"):
            async for _ in sub.execute_as_tool(message=None):
                pass

    @pytest.mark.asyncio
    async def test_execute_as_tool_forwards_preloaded_history_controls(self, monkeypatch):
        """Preloaded-history controls are runtime flags, never prompt payload."""
        sub = TypedHandoffSubAgentForTest()
        captured_run_kwargs = {}
        content_parts = [{"type": "text", "text": "Review this image"}]
        history = [{"role": "user", "content": "Previous turn"}]
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "result",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {"answer": {"type": "string"}},
                    "required": ["answer"],
                    "additionalProperties": False,
                },
            },
        }
        guardrail_execution_plan = object()

        async def fake_run(**kwargs):
            captured_run_kwargs.update(kwargs)
            if False:
                yield

        monkeypatch.setattr(sub, "run", fake_run)

        events = [
            event
            async for event in sub.execute_as_tool(
                message=content_parts,
                conversation_history=history,
                history_preloaded=True,
                max_turns=3,
                selected_tools=["lookup"],
                reasoning_summary="auto",
                response_format=response_format,
                guardrail_execution_plan=guardrail_execution_plan,
                prompt_background_job_scheduled=True,
                guardrail_run_id="run_1",
            )
        ]

        assert events == []
        assert captured_run_kwargs["input"] == content_parts
        # Seqs ride on the history dicts; there is no separate seq_map kwarg.
        assert captured_run_kwargs["conversation_history"] == history
        assert "conversation_history_seq_map" not in captured_run_kwargs
        assert captured_run_kwargs["history_preloaded"] is True
        assert captured_run_kwargs["max_turns"] == 3
        assert captured_run_kwargs["selected_tools"] == ["lookup"]
        assert captured_run_kwargs["reasoning_summary"] == "auto"
        assert captured_run_kwargs["response_format"] is response_format
        assert captured_run_kwargs["guardrail_execution_plan"] is guardrail_execution_plan
        assert captured_run_kwargs["prompt_background_job_scheduled"] is True
        assert captured_run_kwargs["guardrail_run_id"] == "run_1"


def test_fresh_sub_agent_instances_reuse_schema_compilation_with_independent_definitions(monkeypatch):
    from framework.agents.sub_agent import _catalog_input_schema_openai
    from framework.tools.clean_validation import get_parameter_schema_clean

    _catalog_input_schema_openai.cache_clear()
    compile_schema = Mock(wraps=get_parameter_schema_clean)
    monkeypatch.setattr("framework.agents.sub_agent.get_parameter_schema_clean", compile_schema)
    first = TypedHandoffSubAgentForTest().get_tool_definition()
    second = TypedHandoffSubAgentForTest().get_tool_definition()
    assert first == second
    assert compile_schema.call_count == 1
    first["function"]["parameters"]["properties"]["account_id"]["description"] = "changed by consumer"
    third = TypedHandoffSubAgentForTest().get_tool_definition()
    assert third == second
    assert third["function"]["parameters"]["properties"]["account_id"]["description"] == "Account identifier"
    Draft202012Validator(third["function"]["parameters"]).validate({"account_id": "account", "action": "read"})


def test_schema_reuse_does_not_cache_editable_agent_metadata():
    before = TypedHandoffSubAgentForTest(name="ScopedHandoff", description="Original configuration")
    original = before.get_tool_definition()
    after = TypedHandoffSubAgentForTest(name="ScopedHandoff", description="Updated configuration")
    updated = after.get_tool_definition()
    assert updated["function"]["parameters"] == original["function"]["parameters"]
    assert updated["function"]["description"] == "Updated configuration"
    renamed = TypedHandoffSubAgentForTest(
        name="RenamedHandoff", description="Latest configuration"
    ).get_tool_definition()
    assert renamed["function"]["name"] == "RenamedHandoff"
    assert renamed["function"]["description"] == "Latest configuration"
