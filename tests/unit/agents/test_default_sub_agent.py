from __future__ import annotations

from jsonschema import Draft202012Validator
import pytest

from agents.default_sub_agent import DefaultSubAgent
from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.models.approval_models import ApprovalConfig
from framework.models.executable import Event
from framework.registry import tool_registry
from framework.tools.tool import Tool
import tools.internal.ask_question  # noqa: F401

pytestmark = pytest.mark.unit


class _NestedSubAgent(SubAgent):
    def __init__(self):
        super().__init__(name="NestedSubAgent", description="Nested")


def test_default_sub_agent_does_not_require_approval_by_default():
    assert DefaultSubAgent().approval_config is None


def test_default_sub_agent_uses_standard_message_schema():
    sub_agent = DefaultSubAgent()
    removed_custom_handoff_fields = ("instructions", "display_name", "display_color", "tool_scope")

    fields = sub_agent.args_schema.model_fields
    assert "message" in fields
    for field_name in removed_custom_handoff_fields:
        assert field_name not in fields

    openai_schema = sub_agent.input_schema_openai
    assert openai_schema["required"] == ["message"]
    assert "message" in openai_schema["properties"]
    for field_name in removed_custom_handoff_fields:
        assert field_name not in openai_schema["properties"]


def test_default_sub_agent_compacts_nullable_tool_schema_without_dropping_constraints():
    schema = DefaultSubAgent().input_schema_openai

    assert "temperature" not in schema["properties"]
    assert schema["properties"]["model"]["type"] == ["string", "null"]
    effort = Draft202012Validator(schema["properties"]["reasoning_effort"])
    assert effort.is_valid(None)
    assert effort.is_valid("high")
    assert not effort.is_valid("extreme")
    voice = Draft202012Validator(schema["properties"]["voice"])
    assert voice.is_valid(None)
    assert voice.is_valid("professional")
    assert not voice.is_valid("unsupported")
    assert schema["properties"]["blocking"]["default"] is True


@pytest.mark.asyncio
async def test_default_sub_agent_forwards_plain_message_without_prompt_override(monkeypatch):
    sub_agent = DefaultSubAgent()
    captured: dict[str, object] = {}

    async def _capture_run(input, **kwargs):
        captured["input"] = input
        captured.update(kwargs)
        yield Event.end(call_id=kwargs["call_id"], result="done")

    monkeypatch.setattr(sub_agent, "run", _capture_run)

    events = [
        event async for event in sub_agent.execute_as_tool(message="Audit the current approach.", call_id="delegate_1")
    ]

    assert events[-1].content["result"] == "done"
    assert captured["input"] == "Audit the current approach."
    request_context = captured["request_context"]
    assert isinstance(request_context, RuntimeContext)
    assert request_context.system_prompt_override is None


def test_parent_scoped_default_sub_agent_inherits_only_plain_parent_tools():
    parent = Agent(name="ParentAgent", description="Parent")
    plain_tool = Tool(name="plain_tool", description="Plain", func=lambda: "ok")
    approval_config = ApprovalConfig(timeout_seconds=60)

    parent.register_tool(plain_tool)
    parent.register_tool(tool_registry.get_tool("ask_question"))
    parent.register_sub_agent(_NestedSubAgent())
    parent.tool_manager.set_approval_override("plain_tool", approval_config)
    parent.tool_manager.set_execution_timeout_override("plain_tool", 45)

    base = DefaultSubAgent()
    scoped = AgentFactory._parent_scoped_sub_agent(parent, base)

    assert scoped is not base
    assert scoped.tool_manager.get_tool("plain_tool") is plain_tool
    assert scoped.tool_manager.get_tool("NestedSubAgent") is None
    assert scoped.tool_manager.get_effective_approval_config("plain_tool") == approval_config
    assert scoped.tool_manager.get_effective_execution_timeout("plain_tool") == 45
    assert scoped.resolve_selected_tool_names(
        None,
        request_context=RuntimeContext(memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DELEGATED),
    ) == {"plain_tool"}
    assert parent.resolve_selected_tool_names(None) >= {"plain_tool", "ask_question"}


def test_parent_scoped_default_sub_agent_does_not_reclone_already_scoped_instance():
    parent = Agent(name="ParentAgent", description="Parent")
    base = DefaultSubAgent()

    scoped = AgentFactory._parent_scoped_sub_agent(parent, base)

    assert AgentFactory._parent_scoped_sub_agent(parent, scoped) is scoped
