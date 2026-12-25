"""Isolated queued snapshots cannot fall back from missing or stale fixtures to an action body."""

from uuid import uuid4

import pytest

from agentflow_core.evals.tool_behavior import EvaluationToolMock, tool_contract_hash
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.executable import EventType
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from agentflow_core.tools.tool import Tool


@pytest.mark.parametrize("fixture", ["saved", "missing", "stale"])
async def test_isolated_runtime_snapshot_replays_only_exact_saved_mock_without_running_an_action(fixture):
    effects = []

    async def action() -> dict[str, str]:
        effects.append("effect")
        return {"status": "live"}

    tool = Tool(
        name="isolated_action", description="Harmless effect sink", func=action, auth="service", side_effects="once"
    )
    mocks = (
        []
        if fixture == "missing"
        else [
            EvaluationToolMock(
                tool_id=str(tool.id),
                tool_name=tool.name,
                contract_hash=tool_contract_hash(tool) if fixture == "saved" else "0" * 64,
                response={"status": "saved fixture"},
            ).model_dump(mode="json")
        ]
    )
    request = RuntimeContext(memory_enabled=False, tool_effects_mode="isolated", eval_tool_mocks=mocks)
    snapshot = ToolRuntimeSnapshot.from_payload(ToolRuntimeSnapshot.from_request_context(request).to_payload())
    assert snapshot.client.tool_effects_mode == "isolated"
    runtime = build_tool_runtime_context(
        call_id=str(uuid4()), tenant_id="isolated-tool-test", request_context=snapshot.to_request_context()
    )
    events = [event async for event in tool.run("{}", runtime=runtime, verbose=False)]
    assert effects == []
    if fixture == "saved":
        [end] = [event for event in events if event.type == EventType.END]
        assert end.content["result"] == {"status": "saved fixture"}
    else:
        [error] = [event for event in events if event.type == EventType.ERROR]
        assert error.content["error_type"] == ("TOOL_MOCK_REQUIRED" if fixture == "missing" else "ValueError")


async def test_isolated_runtime_runs_explicit_read_only_tool_without_a_fixture():
    reads = []

    async def read() -> dict[str, str]:
        reads.append("read")
        return {"status": "real read"}

    tool = Tool(name="isolated_read", description="Read-only sink", func=read, auth="service", side_effects="none")
    runtime = build_tool_runtime_context(
        call_id=str(uuid4()),
        tenant_id="isolated-tool-test",
        request_context=RuntimeContext(memory_enabled=False, tool_effects_mode="isolated"),
    )
    events = [event async for event in tool.run("{}", runtime=runtime, verbose=False)]
    [end] = [event for event in events if event.type == EventType.END]
    assert end.content["result"] == {"status": "real read"}
    assert reads == ["read"]
