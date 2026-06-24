from __future__ import annotations

import json

import pytest

from agents.default_sub_agent import DEFAULT_SUB_AGENT_ICON, DefaultSubAgent, DefaultSubAgentInput
from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import RuntimeContext
from framework.models.approval_models import ApprovalConfig
from framework.models.executable import Event
from framework.tools.tool import Tool

pytestmark = pytest.mark.unit


class _NestedSubAgent(SubAgent):
    def __init__(self):
        super().__init__(name="NestedSubAgent", description="Nested")


def test_default_sub_agent_does_not_require_approval_by_default():
    assert DefaultSubAgent().approval_config is None


@pytest.mark.asyncio
async def test_default_sub_agent_applies_dynamic_instructions_and_no_tools_scope(monkeypatch):
    sub_agent = DefaultSubAgent()
    captured: dict[str, object] = {}

    async def _capture_run(input, **kwargs):
        captured["input"] = input
        captured.update(kwargs)
        yield Event.end(call_id=kwargs["call_id"], result="done")

    monkeypatch.setattr(sub_agent, "run", _capture_run)

    payload = {
        "instructions": "Act as a skeptical reviewer.",
        "message": "Audit the current approach.",
        "display_name": "Architecture reviewer",
        "display_color": "purple",
        "tool_scope": "no_tools",
    }

    events = [event async for event in sub_agent.execute_as_tool(message=json.dumps(payload), call_id="delegate_1")]

    assert events[-1].content["result"] == "done"
    assert captured["input"] == "Audit the current approach."
    assert captured["selected_tools"] == []
    request_context = captured["request_context"]
    assert isinstance(request_context, RuntimeContext)
    assert "Act as a skeptical reviewer." in (request_context.system_prompt_override or "")
    assert "<delegated_instructions>" in (request_context.system_prompt_override or "")


@pytest.mark.asyncio
async def test_default_sub_agent_strips_runtime_controls_from_structured_payload(monkeypatch):
    sub_agent = DefaultSubAgent()
    captured: dict[str, object] = {}

    async def _capture_run(input, **kwargs):
        captured["input"] = input
        captured.update(kwargs)
        yield Event.end(call_id=kwargs["call_id"], result="done")

    monkeypatch.setattr(sub_agent, "run", _capture_run)

    payload = {
        "instructions": "Summarize only the relevant facts.",
        "message": "Review my calendar context.",
        "temperature": 0.2,
        "voice": "professional",
        "style": "bullet-pointed",
        "verbosity": "high",
        "blocking": True,
    }

    events = [
        event
        async for event in sub_agent.execute_as_tool(
            message=json.dumps(payload),
            call_id="delegate_with_controls",
            temperature=0.2,
            voice="professional",
            style="bullet-pointed",
            verbosity="high",
            blocking=True,
        )
    ]

    assert events[-1].content["result"] == "done"
    assert captured["input"] == "Review my calendar context."
    assert captured["temperature"] == 0.2
    assert captured["verbosity"] == "high"
    request_context = captured["request_context"]
    assert isinstance(request_context, RuntimeContext)
    assert request_context.agent_response_preferences == {
        "voice": "professional",
        "style": "bullet-pointed",
        "verbosity": "high",
    }


def test_default_sub_agent_rejects_per_call_display_icon():
    with pytest.raises(ValueError):
        DefaultSubAgentInput(
            instructions="Review the work.",
            message="Check the timeline metadata.",
            display_icon="alternate_email",
        )


def test_default_sub_agent_rejects_unsupported_display_color():
    with pytest.raises(ValueError):
        DefaultSubAgentInput(
            instructions="Review the work.",
            message="Check the timeline metadata.",
            display_color="teal",
        )


def test_default_sub_agent_rejects_display_name_with_boundary_whitespace():
    with pytest.raises(ValueError):
        DefaultSubAgentInput(
            instructions="Review the work.",
            message="Check the timeline metadata.",
            display_name=" Architecture reviewer ",
        )


def test_default_sub_agent_call_display_metadata_overrides_label_and_color():
    sub_agent = DefaultSubAgent()

    metadata = sub_agent.get_display_metadata_for_call(
        tool_args={
            "instructions": "Review the implementation.",
            "message": "Check for edge cases.",
            "display_name": "Implementation reviewer",
            "display_color": "purple",
        },
        display_metadata=sub_agent.get_display_metadata(),
    )

    assert metadata["display_name"] == "Implementation reviewer"
    assert metadata["icon"] == DEFAULT_SUB_AGENT_ICON
    assert metadata["icon_color"] == "purple"
    assert metadata["description"] == "Handles general delegated work with parent-supplied instructions."


@pytest.mark.asyncio
async def test_default_sub_agent_rejects_malformed_structured_payload_even_with_instruction_override():
    sub_agent = DefaultSubAgent()

    with pytest.raises(ValueError):
        async for _ in sub_agent.execute_as_tool(
            message=json.dumps(
                {
                    "instructions": "Use the provided instructions.",
                    "message": "Do the task.",
                    "tool_scope": "invalid",
                }
            ),
            instructions="Do not hide the bad tool scope.",
            call_id="delegate_bad_scope",
        ):
            pass


def test_parent_scoped_default_sub_agent_inherits_only_plain_parent_tools():
    parent = Agent(name="ParentAgent", description="Parent")
    plain_tool = Tool(name="plain_tool", description="Plain", func=lambda: "ok")
    approval_config = ApprovalConfig(timeout_seconds=60)

    parent.register_tool(plain_tool)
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


def test_parent_scoped_default_sub_agent_does_not_reclone_already_scoped_instance():
    parent = Agent(name="ParentAgent", description="Parent")
    base = DefaultSubAgent()

    scoped = AgentFactory._parent_scoped_sub_agent(parent, base)

    assert AgentFactory._parent_scoped_sub_agent(parent, scoped) is scoped
