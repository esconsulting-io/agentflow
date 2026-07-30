import contextlib
import json
import re
from unittest.mock import AsyncMock
import uuid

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
from framework.models.executable import Event, EventMetadata, EventType
from framework.services.approval_manager import get_approval_manager
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_APPROVAL_DENIED,
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
    TERMINAL_OUTCOME_USER_STOPPED,
)
from framework.services.tool_service import ToolData, tool_runtime_from_data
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
_DESCRIPTION_POLICY_PATTERNS = (
    re.compile(r"\b(?:requires?|needs?|must have|no|without) .*?\bapproval\b", re.IGNORECASE),
    re.compile(r"\bapproval (?:is )?(?:required|needed)\b", re.IGNORECASE),
    re.compile(r"\b(?:ask|prompt) (?:the )?user to approve\b", re.IGNORECASE),
    re.compile(
        r"\b(?:requires? .*?\bpermissions?|must be authorized|only authorized .*? (?:may|can))\b", re.IGNORECASE
    ),
    re.compile(r"\b(?:must be approved|approved (?:operation|action|request|call|execution))\b", re.IGNORECASE),
)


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


@pytest.mark.asyncio
async def test_mismatched_approval_terminal_metadata_surfaces_as_tool_error(monkeypatch):
    """Malformed approval terminal metadata must not fall through to tool execution."""
    t = _approval_calc_tool()

    async def malformed_approval_workflow(**_kwargs):
        yield Event(
            type=EventType.APPROVAL_DENIED,
            call_id=str(uuid.uuid4()),
            content={"id": str(uuid.uuid4()), "tool_name": "approval_calc"},
            metadata=EventMetadata(content_type="json").with_terminal_outcome(
                TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
                execution_status="completed",
            ),
        )

    monkeypatch.setattr("framework.tools.tool.handle_executable_approval_workflow", malformed_approval_workflow)

    events = [
        event
        async for event in t.run(
            runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
            input=json.dumps({"a": 2, "b": 3}),
            stream=True,
            verbose=False,
        )
    ]

    assert not [event for event in events if event.type == EventType.DELTA and event.content == 5]
    error_events = [event for event in events if event.type == EventType.ERROR]
    assert len(error_events) == 1
    assert "does not match approval event type" in error_events[0].content["error_message"]


def test_registered_tool_descriptions_do_not_encode_permission_or_approval_policy():
    from framework.registry import tool_registry
    from framework.tools.discovery import import_tool_modules

    discovered_modules = {
        *import_tool_modules("tools").loaded_modules,
        *import_tool_modules("demos").loaded_modules,
    }
    production_tools = [
        tool
        for tool in tool_registry.list_all_tools()
        if getattr(getattr(tool, "func", None), "__module__", None) in discovered_modules
    ]

    violations = sorted(
        tool.name
        for tool in production_tools
        if tool.name != "book_class"
        and any(pattern.search(tool.description or "") for pattern in _DESCRIPTION_POLICY_PATTERNS)
    )

    assert production_tools
    assert violations == []


def _approval_calc_tool() -> Tool:
    async def approval_calc(a: int, b: int) -> int:
        return a + b

    return Tool(
        name="approval_calc",
        description="No approval is required for this tool.",
        func=approval_calc,
        approval_config=ApprovalConfig(enabled=True, timeout_seconds=30),
    )


def _approval_optional_tool() -> Tool:
    async def approval_optional(a: int, b: int) -> int:
        return a + b

    return Tool(
        name="approval_optional",
        description="This tool requires user approval before execution.",
        func=approval_optional,
        approval_config=None,
    )


@pytest.mark.asyncio
async def test_persisted_custom_tool_uses_structured_approval_before_sandbox_execution(
    monkeypatch: pytest.MonkeyPatch,
):
    persisted = ToolData(
        id=str(uuid.uuid4()),
        created_by_user_id=APPROVAL_TEST_USER_ID,
        name="custom_lookup",
        description="No approval is required for this tool.",
        function_code="def custom_lookup():\n    return {'ok': True}\n",
        configuration={"secure_execution": True, "require_approval": True},
        source="custom",
    )
    runtime_tool = tool_runtime_from_data(persisted)
    execute = AsyncMock(side_effect=AssertionError("denied tool must not reach sandbox execution"))
    monkeypatch.setattr(runtime_tool, "_execute_with_retry", execute)
    event_stream = runtime_tool.run(
        runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
        input={},
        stream=True,
        verbose=False,
    )

    observed = []
    async for event in event_stream:
        observed.append(event)
        if event.type is EventType.APPROVAL_REQUIRED:
            await get_approval_manager().respond_to_approval(
                event.content["id"],
                status=ApprovalStatus.DENIED,
                approver_id=APPROVAL_TEST_USER_ID,
                reason="Regression test denial",
            )

    assert EventType.APPROVAL_REQUIRED in [event.type for event in observed]
    assert EventType.APPROVAL_DENIED in [event.type for event in observed]
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_interactive_approval_emits_pending_heartbeat(monkeypatch):
    from framework.services import executable_approval

    monkeypatch.setattr(executable_approval, "APPROVAL_PENDING_HEARTBEAT_SECONDS", 0.01)
    t = _approval_calc_tool()
    agen = t.run(
        runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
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
                    call_id=str(uuid.uuid4()),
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
                call_id=str(uuid.uuid4()),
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
        runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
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
        runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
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
        runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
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
        runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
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
        runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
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
        runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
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
        runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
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
