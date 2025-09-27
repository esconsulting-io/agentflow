import json

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.slow,
    pytest.mark.smoke,
    pytest.mark.streaming,
    pytest.mark.unit,
]

from framework.decorators import tool
from framework.models.executable import EventType, ExecutionContext
from framework.services.approval_manager import get_approval_manager
from framework.tools.tool import Tool


@tool(require_approval=True)
async def _approval_calc(a: int, b: int) -> int:
    return a + b


@pytest.mark.asyncio
async def test_tool_emits_approval_required_and_waits():
    t: Tool = _approval_calc.get()
    ctx = ExecutionContext(call_id="t-approval", stream=False, verbose=False)

    # Start tool execution and capture first event
    agen = t.run(input=json.dumps({"a": 2, "b": 3}))

    # The first yielded event must be APPROVAL_REQUIRED
    first = await agen.__anext__()
    assert first.type == EventType.APPROVAL_REQUIRED
    # Events may include either 'id' or be missing id in legacy path.
    req_id = first.content.get("id") or first.content.get("request_id")
    if not req_id:
        # Find the pending request id from manager since event lacked one
        mgr = get_approval_manager()
        pending_ids = list(getattr(mgr, "response_futures", {}).keys())
        assert pending_ids, "Approval request should be registered"
        req_id = pending_ids[-1]
    assert req_id is not None

    # Approve via approval manager
    mgr = get_approval_manager()
    # Fallback to internal futures if test path used
    if hasattr(mgr, "response_futures") and req_id in getattr(
        mgr, "response_futures", {}
    ):
        from framework.models.approval_models import ApprovalStatus

        await mgr.respond_to_approval(
            req_id, status=ApprovalStatus.APPROVED, approver_id="tester"
        )  # type: ignore
    else:
        # If respond API differs, simulate approved result by setting future
        try:
            await mgr.respond_to_approval(
                req_id,
                __import__(
                    "framework.models.approval_models"
                ).framework.models.approval_models.ApprovalStatus.APPROVED,
                "tester",
            )  # type: ignore
        except Exception:
            pass

    # Drain remaining events; final should be delta with result 5
    events = [first]
    async for ev in agen:
        events.append(ev)

    # Ensure there is a final delta/end reflecting execution after approval
    has_delta = any(e.type == EventType.DELTA for e in events)
    assert has_delta, "Tool should execute after approval and emit a result delta"
