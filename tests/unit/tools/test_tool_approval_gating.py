import contextlib
import json

import pytest

from framework.context.tool_context import clear_context
from framework.execution.runtime_context import RuntimeContext
from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalDecisionOutcome,
    ApprovalInvalidStatusError,
    ApprovalResponse,
    ApprovalStatus,
)
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.services.approval_manager import get_approval_manager
from framework.services.executable_approval import approval_terminal_payload_from_event
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_APPROVAL_DENIED,
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
    TERMINAL_OUTCOME_USER_STOPPED,
)
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

# Mark all tests in this module
pytestmark = [
    pytest.mark.smoke,
    pytest.mark.streaming,
    pytest.mark.unit,
]

APPROVAL_TEST_USER_ID = canonical_test_user_id("tester")


def _set_approval_context() -> None:
    set_full_context_fixture(bearer_token=None, tenant_id="test-tenant", user_id=APPROVAL_TEST_USER_ID)


@pytest.fixture(autouse=True)
def approval_context():
    clear_context()
    _set_approval_context()
    try:
        yield
    finally:
        clear_context()


def test_side_effecting_product_tools_require_approval():
    from tools.emails import emails_tools
    from tools.meetings import meetings_tools
    from tools.research.account_research import account_recommendations
    from tools.slack import slack_tools
    from tools.tasks import tasks_tools

    modules = [account_recommendations, emails_tools, meetings_tools, slack_tools, tasks_tools]
    tool_approval_by_name = {
        tool.name: tool.requires_approval()
        for module in modules
        for obj in vars(module).values()
        if (tool := getattr(obj, "_tool", None)) is not None
    }

    approval_required = {
        "create_meeting",
        "create_linear_issue",
        "create_task",
        "delete_meeting",
        "delete_task",
        "edit_meeting_purpose",
        "generate_account_recommendations",
        "manage_email",
        "manage_recording_bot",
        "post_meeting_notes_to_slack",
        "send_email",
        "send_slack_dm",
        "send_slack_message",
        "set_task_completion",
        "update_meeting",
        "update_task",
    }
    approval_not_required = {
        "add_slack_reaction",
        "check_availability",
        "email_threads",
        "emails",
        "find_slack_users",
        "get_email",
        "get_email_attachment",
        "get_meeting_note",
        "get_slack_channel_history",
        "get_slack_thread_replies",
        "get_task",
        "get_thread_participants",
        "get_transcript",
        "get_transcript_summary",
        "list_slack_channels",
        "list_tasks",
        "meeting_purposes",
        "search_meetings",
        "search_slack_messages",
        "search_transcripts",
    }

    assert approval_required.isdisjoint(approval_not_required)
    assert set(tool_approval_by_name) == approval_required | approval_not_required
    assert {name for name, requires in tool_approval_by_name.items() if requires} == approval_required


def test_approval_terminal_payload_uses_terminal_event_type_without_metadata():
    event = Event(
        type=EventType.APPROVAL_DENIED,
        call_id="approval_1",
        content={"id": "approval_req_1", "tool_name": "send_email", "reason": "Not now"},
        metadata=None,
    )

    assert approval_terminal_payload_from_event(event) == {
        "executed": False,
        "terminal_outcome": TERMINAL_OUTCOME_APPROVAL_DENIED,
        "approval_request_id": "approval_req_1",
        "tool_name": "send_email",
        "reason": "Not now",
    }


@pytest.mark.asyncio
async def test_mismatched_approval_terminal_metadata_surfaces_as_tool_error(monkeypatch):
    """Malformed approval terminal metadata must not fall through to tool execution."""
    t = _approval_calc_tool()

    async def malformed_approval_workflow(**_kwargs):
        yield Event(
            type=EventType.APPROVAL_DENIED,
            call_id="approval_1",
            content={"id": "approval_req_1", "tool_name": "approval_calc"},
            metadata=EventMetadata(content_type="json").with_terminal_outcome(
                TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
                execution_status="completed",
            ),
        )

    monkeypatch.setattr("framework.tools.tool.handle_executable_approval_workflow", malformed_approval_workflow)

    events = [
        event
        async for event in t.run(
            runtime=build_tool_runtime_context(call_id="test_tool_run_146"),
            input=json.dumps({"a": 2, "b": 3}),
            stream=True,
            verbose=False,
        )
    ]

    assert not [event for event in events if event.type == EventType.DELTA and event.content == 5]
    error_events = [event for event in events if event.type == EventType.ERROR]
    assert len(error_events) == 1
    assert "does not match approval event type" in error_events[0].content["error_message"]


def test_approval_gated_tools_do_not_use_read_like_get_prefix():
    from framework.registry import tool_registry
    from framework.tools.discovery import import_tool_modules

    import_tool_modules("tools")

    get_prefixed_mutators = sorted(
        registered_tool.name
        for registered_tool in tool_registry.list_all_tools()
        if registered_tool.requires_approval() and registered_tool.name.startswith("get_")
    )

    assert get_prefixed_mutators == []


def _approval_calc_tool() -> Tool:
    async def approval_calc(a: int, b: int) -> int:
        return a + b

    return Tool(
        name="approval_calc",
        description="approval calc",
        func=approval_calc,
        approval_config=ApprovalConfig(enabled=True, timeout_seconds=30),
    )


def _approval_optional_tool() -> Tool:
    async def approval_optional(a: int, b: int) -> int:
        return a + b

    return Tool(
        name="approval_optional",
        description="approval optional",
        func=approval_optional,
        approval_config=None,
    )


@pytest.mark.asyncio
async def test_tool_emits_approval_required_and_waits():
    t = _approval_calc_tool()
    ExecutionContext(call_id="t-approval", stream=False, verbose=False)

    # Start tool execution and find the APPROVAL_REQUIRED event.
    # Executable.run() emits START first, then _do() yields APPROVAL_REQUIRED.
    agen = t.run(runtime=build_tool_runtime_context(call_id="test_tool_run_200"), input=json.dumps({"a": 2, "b": 3}))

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
        await mgr.respond_to_approval(
            req_id, status=ApprovalStatus.APPROVED, approver_id=canonical_test_user_id("tester")
        )  # type: ignore
    else:
        # If respond API differs, simulate approved result by setting future
        with contextlib.suppress(Exception):
            await mgr.respond_to_approval(
                req_id,
                __import__("framework.models.approval_models").framework.models.approval_models.ApprovalStatus.APPROVED,
                canonical_test_user_id("tester"),
            )  # type: ignore

    # Drain remaining events; final should be delta with result 5
    events = [first]
    async for ev in agen:
        events.append(ev)

    # Ensure there is a final delta/end reflecting execution after approval
    has_delta = any(e.type == EventType.DELTA for e in events)
    assert has_delta, "Tool should execute after approval and emit a result delta"


@pytest.mark.asyncio
async def test_interactive_approval_emits_pending_heartbeat(monkeypatch):
    from framework.services import executable_approval

    monkeypatch.setattr(executable_approval, "APPROVAL_PENDING_HEARTBEAT_SECONDS", 0.01)
    t = _approval_calc_tool()
    agen = t.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_253"),
        input=json.dumps({"a": 2, "b": 3}),
        stream=True,
        verbose=False,
    )

    approval_event = None
    pending_event = None
    async for event in agen:
        if event.type == EventType.APPROVAL_REQUIRED:
            approval_event = event
        if event.type == EventType.APPROVAL_PENDING:
            pending_event = event
            break

    assert approval_event is not None
    assert pending_event is not None
    assert pending_event.content["id"] == approval_event.content["id"]
    await agen.aclose()


@pytest.mark.asyncio
async def test_tool_skips_approval_when_current_run_policy_is_never():
    clear_context()
    _set_approval_context()
    t = _approval_calc_tool()

    try:
        events = [
            event
            async for event in t.run(
                input=json.dumps({"a": 2, "b": 3}),
                stream=True,
                verbose=False,
                runtime=build_tool_runtime_context(
                    call_id="approval_never",
                    request_context=RuntimeContext(tool_approval_policies={"never": ["approval_calc"]}),
                ),
            )
        ]
    finally:
        clear_context()

    assert not any(event.type == EventType.APPROVAL_REQUIRED for event in events)
    result_delta = next(event for event in events if event.type == EventType.DELTA)
    assert result_delta.content == 5


@pytest.mark.asyncio
async def test_tool_requires_approval_when_current_run_policy_is_always():
    clear_context()
    _set_approval_context()
    t = _approval_optional_tool()

    try:
        agen = t.run(
            input=json.dumps({"a": 2, "b": 3}),
            stream=True,
            verbose=False,
            runtime=build_tool_runtime_context(
                call_id="approval_always",
                request_context=RuntimeContext(tool_approval_policies={"always": ["approval_optional"]}),
            ),
        )
        approval_event = None
        async for ev in agen:
            if ev.type == EventType.APPROVAL_REQUIRED:
                approval_event = ev
                break

        assert approval_event is not None
        req_id = approval_event.content.get("id")
        assert req_id is not None

        await get_approval_manager().respond_to_approval(
            req_id,
            status=ApprovalStatus.APPROVED,
            approver_id=canonical_test_user_id("tester"),
        )
        events = [approval_event]
        async for ev in agen:
            events.append(ev)
    finally:
        clear_context()

    result_delta = next(event for event in events if event.type == EventType.DELTA)
    assert result_delta.content == 5


@pytest.mark.asyncio
async def test_approval_modified_arguments_are_validated_and_executed():
    t = _approval_calc_tool()
    agen = t.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_341"),
        input=json.dumps({"a": 2, "b": 3}),
        stream=True,
        verbose=False,
    )

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None
    req_id = approval_event.content.get("id")
    assert req_id is not None

    mgr = get_approval_manager()
    await mgr.respond_to_approval(
        req_id,
        status=ApprovalStatus.APPROVED,
        approver_id=canonical_test_user_id("tester"),
        modified_arguments={"a": 10, "b": 5},
    )

    events = [approval_event]
    async for ev in agen:
        events.append(ev)

    result_delta = next(e for e in events if e.type == EventType.DELTA)
    assert result_delta.content == 15


@pytest.mark.asyncio
async def test_approval_modified_arguments_ignore_hidden_credentials_only_params():
    def credential_only(credentials: dict) -> str:
        return credentials["token"]

    t = Tool(
        name="approval_credential_only",
        description="approval credential only",
        func=credential_only,
        credentials={"token": "secret-token"},
        approval_config=ApprovalConfig(enabled=True, timeout_seconds=30),
    )
    agen = t.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_381"),
        input=json.dumps({}),
        stream=True,
        verbose=False,
    )

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None
    req_id = approval_event.content.get("id")
    assert req_id is not None

    mgr = get_approval_manager()
    await mgr.respond_to_approval(
        req_id,
        status=ApprovalStatus.APPROVED,
        approver_id=canonical_test_user_id("tester"),
        modified_arguments={"credentials": {"token": "user-supplied"}, "ignored": "extra"},
    )

    events = [approval_event]
    async for ev in agen:
        events.append(ev)

    result_delta = next(e for e in events if e.type == EventType.DELTA)
    assert result_delta.content == "secret-token"


@pytest.mark.asyncio
async def test_tool_emits_denial_reason_as_terminal_result():
    t = _approval_calc_tool()
    agen = t.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_412"),
        input=json.dumps({"a": 2, "b": 3}),
        stream=True,
        verbose=False,
    )

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None
    req_id = approval_event.content.get("id") or approval_event.content.get("request_id")
    assert req_id is not None

    mgr = get_approval_manager()
    denial_reason = "User declined execution"
    await mgr.respond_to_approval(
        req_id,
        status=ApprovalStatus.DENIED,  # type: ignore[arg-type]
        approver_id=canonical_test_user_id("tester"),
        reason=denial_reason,
    )

    events = [approval_event]
    async for ev in agen:
        events.append(ev)

    denied_events = [e for e in events if e.type == EventType.APPROVAL_DENIED]
    assert len(denied_events) == 1
    assert denied_events[0].content["reason"] == denial_reason
    assert denied_events[0].metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_APPROVAL_DENIED

    error_events = [e for e in events if e.type == EventType.ERROR]
    assert not error_events
    end_event = [e for e in events if e.type == EventType.END][-1]
    assert end_event.metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_APPROVAL_DENIED
    assert end_event.metadata.additional_data["execution_status"] == "completed"
    result = end_event.content["result"]
    assert result["executed"] is False
    assert result["terminal_outcome"] == TERMINAL_OUTCOME_APPROVAL_DENIED
    assert result["reason"] == denial_reason


@pytest.mark.asyncio
async def test_tool_emits_approval_timeout_as_terminal_result():
    t = _approval_calc_tool()
    agen = t.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_456"),
        input=json.dumps({"a": 2, "b": 3}),
        stream=True,
        verbose=False,
    )

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None
    req_id = approval_event.content.get("id") or approval_event.content.get("request_id")
    assert req_id is not None

    mgr = get_approval_manager()
    request = await mgr.get_approval_request(req_id)
    assert request is not None
    await mgr._resolve_request(
        request,
        ApprovalResponse(request_id=req_id, status=ApprovalStatus.TIMEOUT, approver="system"),
    )

    events = [approval_event]
    async for ev in agen:
        events.append(ev)

    timeout_events = [e for e in events if e.type == EventType.APPROVAL_TIMEOUT]
    assert len(timeout_events) == 1
    end_event = [e for e in events if e.type == EventType.END][-1]
    assert end_event.metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_APPROVAL_TIMEOUT
    assert end_event.metadata.additional_data["execution_status"] == "completed"
    assert timeout_events[0].content["id"] == req_id
    assert timeout_events[0].metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_APPROVAL_TIMEOUT

    error_events = [e for e in events if e.type == EventType.ERROR]
    assert not error_events
    result = [e for e in events if e.type == EventType.END][-1].content["result"]
    assert result["executed"] is False
    assert result["terminal_outcome"] == TERMINAL_OUTCOME_APPROVAL_TIMEOUT
    assert result["timeout"] == 30


@pytest.mark.asyncio
async def test_cancelled_approval_does_not_execute_tool():
    """A cancelled approval must fail closed, not fall through to execution."""
    t = _approval_calc_tool()
    agen = t.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_500"),
        input=json.dumps({"a": 2, "b": 3}),
        stream=True,
        verbose=False,
    )

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None
    req_id = approval_event.content.get("id") or approval_event.content.get("request_id")
    assert req_id is not None

    mgr = get_approval_manager()
    cancelled = await mgr.cancel_approval(req_id, reason="run cancelled", canceller_id=canonical_test_user_id("tester"))
    assert cancelled == ApprovalDecisionOutcome.APPLIED

    events = [approval_event]
    async for ev in agen:
        events.append(ev)

    # The tool's add(2, 3) must never run for a cancelled approval.
    result_deltas = [e for e in events if e.type == EventType.DELTA and e.content == 5]
    assert not result_deltas, "Cancelled approval must not execute the tool"

    cancelled_events = [e for e in events if e.type == EventType.APPROVAL_CANCELLED]
    assert len(cancelled_events) == 1
    assert cancelled_events[0].metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED

    error_events = [e for e in events if e.type == EventType.ERROR]
    assert not error_events
    result = [e for e in events if e.type == EventType.END][-1].content["result"]
    assert result["executed"] is False
    assert result["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED


@pytest.mark.asyncio
async def test_human_response_rejects_backend_owned_status():
    """A non-decision lifecycle status must be rejected at the response boundary."""
    t = _approval_calc_tool()
    agen = t.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_539"),
        input=json.dumps({"a": 2, "b": 3}),
        stream=True,
        verbose=False,
    )

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None
    req_id = approval_event.content.get("id") or approval_event.content.get("request_id")
    assert req_id is not None

    mgr = get_approval_manager()
    with pytest.raises(ApprovalInvalidStatusError):
        await mgr.respond_to_approval(
            req_id, status=ApprovalStatus.PENDING, approver_id=canonical_test_user_id("tester")
        )
    await mgr.cancel_approval(req_id, reason="cleanup", canceller_id=canonical_test_user_id("tester"))
    with contextlib.suppress(Exception):
        async for _event in agen:
            pass


@pytest.mark.asyncio
async def test_tool_runtime_scope_is_released_while_waiting_for_approval(monkeypatch):
    """ContextVar tokens must not span the approval wait (cross-Context reset bug)."""
    import framework.tools.tool as tool_mod

    depth = {"n": 0}
    real_scope = tool_mod.tool_runtime_scope

    @contextlib.contextmanager
    def tracking_scope(runtime):
        depth["n"] += 1
        try:
            with real_scope(runtime):
                yield
        finally:
            depth["n"] -= 1

    monkeypatch.setattr(tool_mod, "tool_runtime_scope", tracking_scope)

    t = _approval_calc_tool()
    agen = t.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_scope"),
        input=json.dumps({"a": 2, "b": 3}),
        stream=True,
        verbose=False,
    )

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None
    assert depth["n"] == 0

    mgr = get_approval_manager()
    req_id = approval_event.content.get("id") or approval_event.content.get("request_id")
    await mgr.cancel_approval(req_id, reason="cleanup", canceller_id=canonical_test_user_id("tester"))
    with contextlib.suppress(Exception):
        async for _event in agen:
            pass
