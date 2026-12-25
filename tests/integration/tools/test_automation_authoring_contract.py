"""What automation authoring and run history read from core.

- The agent manifest publishes each tool's approval contract (``none`` / ``always`` / ``conditional``, whether a saved
  ``never`` policy can waive it, a fingerprint that changes with it) and whether automated runs may use it, so the
  automation API can refuse pre-authorizing a mandatory approval and refuse automation tools at save time.
- A tool declared ``automated_runs=False`` is never offered to an automated run and refuses to run in one.

Driven through the production ``Tool.run`` path, the real manifest builder and a real ``Agent``, against a migrated
tenant database.
"""

from __future__ import annotations

import json
from typing import Any
import uuid

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.app.endpoints import manifests
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.approvals.tool_pre_authorization import approval_fingerprint
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import tenant_context
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.executable import EventType
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]

_OWNER = canonical_test_user_id("automation-author")


@pytest.fixture(autouse=True)
async def _bind_automation_author(processing_tenant: str):
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_OWNER)
    try:
        async with tenant_context(processing_tenant):
            yield
    finally:
        clear_context()


def _tool(name: str, executed: list[str], **kwargs: Any) -> Tool:
    async def probe(note: str) -> dict[str, Any]:
        executed.append(note)
        return {"ok": note}

    return Tool(name=name, description=f"{name} probe.", func=probe, **kwargs)


def _agent(*tools: Tool) -> Agent:
    agent = Agent(
        name=f"AuthoringAgent{uuid.uuid4().hex[:8]}",
        description="Automation authoring contract agent",
        llm_config={"model": "openai/gpt-5.4-mini"},
    )
    for tool in tools:
        agent.tool_manager.register_tool(tool)
    return agent


async def _run_tool(tool: Tool, arguments: dict[str, Any], request_context: RuntimeContext) -> list[Any]:
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, title="authoring")
    events: list[Any] = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(
            call_id=f"call_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation.id,
            request_context=request_context,
        ),
        input=json.dumps(arguments),
        stream=True,
        verbose=False,
    ):
        events.append(event)
    return events


def _final_result(events: list[Any]) -> Any:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    [end] = [event for event in events if event.type == EventType.END]
    return end.content["result"]


def _tool_error(events: list[Any]) -> dict[str, Any]:
    assert [event for event in events if event.type == EventType.END] == []
    [error] = [event.content for event in events if event.type == EventType.ERROR]
    return error


# --- CORE-A1: approval contract in the manifest -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manifest_publishes_each_tools_approval_contract_and_automated_runs() -> None:
    executed: list[str] = []
    plain = _tool("get_record_probe", executed)
    overridable = _tool("send_email_probe", executed, approval_config=ApprovalConfig(enabled=True))
    mandatory = _tool(
        "delete_records_probe", executed, approval_config=ApprovalConfig(enabled=True, policy_overridable=False)
    )
    conditional = _tool(
        "send_slack_message_probe",
        executed,
        approval_condition="posting to a channel shared with another company",
    )
    automation_tool = _tool("create_automation_probe", executed, automated_runs=False)
    agent = _agent(plain, overridable, mandatory, conditional, automation_tool)

    by_name = {entry["name"]: entry for entry in manifests.tools(agent)}

    assert {name: entry["approval"]["mode"] for name, entry in by_name.items()} == {
        "get_record_probe": "none",
        "send_email_probe": "always",
        "delete_records_probe": "always",
        "send_slack_message_probe": "conditional",
        "create_automation_probe": "none",
    }
    assert by_name["send_email_probe"]["approval"] == {
        "mode": "always",
        "pre_authorizable": True,
        "asks_when": None,
        "fingerprint": approval_fingerprint("send_email_probe", ApprovalConfig(enabled=True)),
    }
    assert by_name["delete_records_probe"]["approval"]["pre_authorizable"] is False
    assert by_name["send_slack_message_probe"]["approval"] == {
        "mode": "conditional",
        "pre_authorizable": False,
        "asks_when": "posting to a channel shared with another company",
        "fingerprint": None,
    }
    assert by_name["get_record_probe"]["approval"]["asks_when"] is None
    assert {name: entry["automated_runs"] for name, entry in by_name.items()} == {
        "get_record_probe": True,
        "send_email_probe": True,
        "delete_records_probe": True,
        "send_slack_message_probe": True,
        "create_automation_probe": False,
    }

    # An agent override that turns the approval off: the tool no longer asks in this agent, so there is nothing
    # to pre-authorize; the fingerprint stays the tool's declared contract (the one a grant records).
    agent.tool_manager.set_approval_override("send_email_probe", None)
    after = {entry["name"]: entry for entry in manifests.tools(agent)}["send_email_probe"]["approval"]
    assert after["mode"] == "none"
    assert after["pre_authorizable"] is False
    assert after["fingerprint"] == by_name["send_email_probe"]["approval"]["fingerprint"]


# --- CORE-A3: tools unavailable in automated runs ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_tool_kept_out_of_automated_runs_is_neither_offered_nor_run() -> None:
    executed: list[str] = []
    automation_tool = _tool("create_automation_probe", executed, automated_runs=False)
    reader = _tool("get_record_probe", executed)
    agent = _agent(automation_tool, reader)

    def offered(request_context: RuntimeContext) -> set[str]:
        definitions = agent._resolve_selected_tool_definitions(None, request_context=request_context)
        return {definition["function"]["name"] for definition in definitions}

    automated = RuntimeContext(memory_enabled=True, automated=True, origin_type="workflow_chat")
    assert "create_automation_probe" not in offered(automated)
    assert "get_record_probe" in offered(automated)
    assert "create_automation_probe" in offered(RuntimeContext(memory_enabled=True))
    # Naming it in a run's selected tools does not bring it back.
    assert {
        definition["function"]["name"]
        for definition in agent._resolve_selected_tool_definitions(
            ["create_automation_probe", "get_record_probe"], request_context=automated
        )
    } == {"get_record_probe"}

    refused = _tool_error(await _run_tool(automation_tool, {"note": "from a run"}, automated))
    assert refused["error_type"] == "TOOL_UNAVAILABLE_IN_AUTOMATED_RUN"
    assert executed == []

    assert _final_result(
        await _run_tool(automation_tool, {"note": "from chat"}, RuntimeContext(memory_enabled=True))
    ) == {"ok": "from chat"}
    assert executed == ["from chat"]
