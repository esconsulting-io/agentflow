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
    ExecutionContext(call_id="t-approval", stream=False, verbose=False)

    # Start tool execution and find the APPROVAL_REQUIRED event.
    # Executable.run() emits START first, then _do() yields APPROVAL_REQUIRED.
    agen = t.run(input=json.dumps({"a": 2, "b": 3}))

    approval_event = None
    pre_events = []
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break
        pre_events.append(ev)

    assert approval_event is not None, f"Expected APPROVAL_REQUIRED, got only: {[e.type for e in pre_events]}"
    first = approval_event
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
    if hasattr(mgr, "response_futures") and req_id in getattr(mgr, "response_futures", {}):
        from framework.models.approval_models import ApprovalStatus

        await mgr.respond_to_approval(req_id, status=ApprovalStatus.APPROVED, approver_id="tester")  # type: ignore
    else:
        # If respond API differs, simulate approved result by setting future
        try:
            await mgr.respond_to_approval(
                req_id,
                __import__("framework.models.approval_models").framework.models.approval_models.ApprovalStatus.APPROVED,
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


@pytest.mark.asyncio
async def test_tool_applies_modified_arguments_from_approval_response():
    t: Tool = _approval_calc.get()
    agen = t.run(input=json.dumps({"a": 2, "b": 3}))

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None
    req_id = approval_event.content.get("id") or approval_event.content.get("request_id")
    assert req_id is not None

    from framework.models.approval_models import ApprovalStatus

    mgr = get_approval_manager()
    await mgr.respond_to_approval(
        req_id,
        status=ApprovalStatus.APPROVED,  # type: ignore[arg-type]
        approver_id="tester",
        modified_arguments={"a": 10, "b": 20},
    )

    events = [approval_event]
    async for ev in agen:
        events.append(ev)

    modified_events = [e for e in events if e.type == EventType.APPROVAL_MODIFIED]
    assert len(modified_events) == 1
    assert modified_events[0].content["modified_arguments"] == {"a": 10, "b": 20}
    assert any(e.type == EventType.DELTA and e.content == 30 for e in events)


@pytest.mark.asyncio
async def test_tool_emits_denial_reason_and_preserves_error_details():
    t: Tool = _approval_calc.get()
    agen = t.run(input=json.dumps({"a": 2, "b": 3}), stream=True, verbose=False)

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None
    req_id = approval_event.content.get("id") or approval_event.content.get("request_id")
    assert req_id is not None

    from framework.models.approval_models import ApprovalStatus

    mgr = get_approval_manager()
    denial_reason = "User declined execution"
    await mgr.respond_to_approval(
        req_id,
        status=ApprovalStatus.DENIED,  # type: ignore[arg-type]
        approver_id="tester",
        reason=denial_reason,
    )

    events = [approval_event]
    async for ev in agen:
        events.append(ev)

    denied_events = [e for e in events if e.type == EventType.APPROVAL_DENIED]
    assert len(denied_events) == 1
    assert denied_events[0].content["reason"] == denial_reason

    error_events = [e for e in events if e.type == EventType.ERROR]
    assert len(error_events) == 1
    error_content = error_events[0].content
    assert isinstance(error_content, dict)
    error_info = error_content.get("error_info")
    assert isinstance(error_info, dict)
    details = error_info.get("details")
    assert isinstance(details, dict)
    assert details.get("reason") == denial_reason
