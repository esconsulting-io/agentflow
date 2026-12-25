"""Unclassified foreground tools retain their ordinary no-journal execution path."""

from unittest.mock import Mock
from uuid import uuid4

import pytest

from agentflow_core.models.executable import EventType
from agentflow_core.tools import operation_receipts
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from agentflow_core.tools.tool import Tool


@pytest.mark.parametrize("policy", ["unclassified", "none", "idempotent"])
async def test_foreground_nonjournal_tool_has_no_receipt_io_and_receives_a_stable_operation_key(monkeypatch, policy):
    no_database = Mock(side_effect=AssertionError("Ordinary foreground calls must not query the operation journal"))
    monkeypatch.setattr(operation_receipts, "tenant_write_scope", no_database)
    seen = []

    async def body(*, runtime: ToolRuntimeContext):
        seen.append(runtime.execution.idempotency_key)
        return {"read": "complete"}

    call_id = str(uuid4())
    runtime = build_tool_runtime_context(call_id=call_id, tenant_id="ordinary-read-tenant")
    tool = Tool(name="ordinary_foreground", description="Read local state", func=body, side_effects=policy)
    events = [event async for event in tool.run("{}", runtime=runtime, verbose=False)]
    [end] = [event for event in events if event.type == EventType.END]
    assert end.content["result"] == {"read": "complete"}
    assert seen == [operation_receipts.operation_key(runtime)]
    no_database.assert_not_called()
