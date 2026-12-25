"""A tool's pre-approval check can hand the approver a preview of what the call will do, or require approval.

``send_email`` replies resolve their real recipients from the target email; the approval card must show that
resolved list, not the model's arguments. The check runs before the wait and its JSON object reaches the approver
as ``content.approval_preview`` on APPROVAL_REQUIRED. A tool with no approval of its own can return
``RequiredApproval`` for one risky call (a Slack message to another organization); that call waits for the user even
under a ``never`` run policy and an agent override, and only an approved call runs with ``user_approved``. Driven
through the real ``Tool.run`` approval path against a migrated tenant database.
"""

from __future__ import annotations

import copy
from dataclasses import replace
import json
from typing import Any
import uuid

import pytest

from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, tenant_context
from agentflow_core.database.migration_models import ArtifactInstance
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.approval_models import (
    ApprovalArgumentsLockedError,
    ApprovalStatus,
    RequiredApproval,
    ToolApprovalEvidence,
)
from agentflow_core.models.executable import EventType
from agentflow_core.tools.approval_manager import ApprovalManager, get_approval_manager
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]

_TEST_USER_ID = canonical_test_user_id("approval-preview-tester")


@pytest.fixture(autouse=True)
async def _bind_preview_tester(processing_tenant: str):
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_TEST_USER_ID)
    async with tenant_context(processing_tenant):
        try:
            yield
        finally:
            clear_context()


def _reply_tool(preview: Any, executed: list[dict[str, Any]]) -> Tool:
    async def reply_preview_probe(body: str) -> dict[str, Any]:
        executed.append({"body": body})
        return {"sent": True}

    async def _resolve_recipients(arguments: dict[str, Any], runtime: ToolRuntimeContext) -> Any:
        assert arguments == {"body": "Confirming Thursday."}
        assert runtime.identity.user_id == _TEST_USER_ID
        return preview

    tool = Tool(
        name="reply_preview_probe",
        description="Replies to an email.",
        func=reply_preview_probe,
        approval_config=ApprovalConfig(enabled=True, timeout_seconds=None),
    )
    tool.pre_approval_check = _resolve_recipients
    return tool


async def _run(tool: Tool, decision: ApprovalStatus, **run_kwargs: Any) -> list[Any]:
    request_context = run_kwargs.pop("request_context", None)
    before_decision = run_kwargs.pop("before_decision", None)
    after_decision = run_kwargs.pop("after_decision", None)
    inherited_evidence = run_kwargs.pop("inherited_evidence", None)
    conversation = await ConversationService.create_conversation(owner_user_id=_TEST_USER_ID, title="preview")
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    runtime = build_tool_runtime_context(
        call_id=call_id, conversation_id=conversation.id, request_context=request_context
    )
    if inherited_evidence is not None:
        runtime = replace(
            runtime, execution=replace(runtime.execution, approved_evidence=inherited_evidence, user_approved=True)
        )
    events: list[Any] = []
    async for event in tool.run(
        runtime=runtime,
        input=json.dumps({"body": "Confirming Thursday."}),
        stream=True,
        verbose=False,
        **run_kwargs,
    ):
        events.append(event)
        if event.type == EventType.APPROVAL_REQUIRED:
            if before_decision is not None:
                await before_decision(event)
            await get_approval_manager().respond_to_approval(
                event.content["id"],
                status=decision,
                approver_id=_TEST_USER_ID,
                reason="approval preview test",
            )
            if after_decision is not None:
                await after_decision(event.content["id"])
    return events


@pytest.mark.asyncio
async def test_pre_approval_preview_reaches_the_approval_event_and_the_call_still_runs() -> None:
    preview = {
        "to": ["priya@acme.example"],
        "cc": ["jordan@acme.example"],
        "bcc": [],
        "attachments": [],
        "reply_to": {"subject": "Renewal", "from": "priya@acme.example"},
    }
    executed: list[dict[str, Any]] = []

    events = await _run(_reply_tool(preview, executed), ApprovalStatus.APPROVED)

    required = [event for event in events if event.type == EventType.APPROVAL_REQUIRED]
    assert len(required) == 1
    assert required[0].content["approval_preview"] == preview
    assert required[0].content["arguments"] == {"body": "Confirming Thursday."}
    assert executed == [{"body": "Confirming Thursday."}]


@pytest.mark.asyncio
async def test_a_check_without_preview_leaves_the_approval_event_unchanged() -> None:
    executed: list[dict[str, Any]] = []

    events = await _run(_reply_tool(None, executed), ApprovalStatus.DENIED)

    required = [event for event in events if event.type == EventType.APPROVAL_REQUIRED]
    assert len(required) == 1
    assert "approval_preview" not in required[0].content
    assert executed == []


@pytest.mark.asyncio
async def test_a_non_object_preview_fails_before_any_approval_is_requested() -> None:
    executed: list[dict[str, Any]] = []

    events = await _run(_reply_tool(["priya@acme.example"], executed), ApprovalStatus.APPROVED)

    assert EventType.APPROVAL_REQUIRED not in [event.type for event in events]
    [error] = [event for event in events if event.type == EventType.ERROR]
    assert error.content["error_type"] == "TypeError"
    assert executed == []


def _external_send_tool(
    external: bool,
    executed: list[bool],
    *,
    server_evidence: dict[str, Any] | None = None,
    evidence_seen: list[Any] | None = None,
) -> Tool:
    """No approval of its own: only a call its check finds risky asks the user."""

    async def external_send_probe(body: str, *, runtime: ToolRuntimeContext) -> dict[str, Any]:
        executed.append(runtime.execution.user_approved)
        if evidence_seen is not None:
            evidence_seen.append(runtime.execution.approved_evidence)
        return {"sent": True}

    async def _classify(arguments: dict[str, Any], runtime: ToolRuntimeContext) -> RequiredApproval | None:
        if not external:
            return None
        return RequiredApproval(
            preview={"destination": "DM: Priya Shah", "external_teams": ["Acme Corp"]},
            server_evidence=server_evidence,
        )

    tool = Tool(
        name="external_send_probe",
        description="Sends a message.",
        func=external_send_probe,
    )
    tool.pre_approval_check = _classify
    return tool


@pytest.mark.asyncio
async def test_a_required_approval_asks_the_user_even_when_policy_and_override_waive_approval() -> None:
    executed: list[bool] = []
    snapshot = {"records": [{"id": "record-1", "revision": "9007199254740993"}]}
    evidence_seen: list[Any] = []
    tool = _external_send_tool(True, executed, server_evidence=snapshot, evidence_seen=evidence_seen)

    events = await _run(
        tool,
        ApprovalStatus.APPROVED,
        request_context=RuntimeContext(memory_enabled=True, tool_approval_policies="never"),
        approval_config_override=None,
    )

    required = [event for event in events if event.type == EventType.APPROVAL_REQUIRED]
    assert len(required) == 1
    assert required[0].content["approval_preview"] == {
        "destination": "DM: Priya Shah",
        "external_teams": ["Acme Corp"],
    }
    assert executed == [True]
    [evidence] = evidence_seen
    persisted = await ArtifactService.get_approval_request(required[0].content["id"])
    assert persisted is not None
    assert persisted.status == ApprovalStatus.APPROVED
    assert persisted.server_evidence == evidence
    assert evidence.value == snapshot
    assert evidence.actor_id == _TEST_USER_ID
    assert evidence.call_id == required[0].call_id
    assert evidence.tool_name == tool.name
    assert evidence.arguments == {"body": "Confirming Thursday."}
    assert "server_evidence" not in persisted.model_dump()
    assert all("server_evidence" not in event.content for event in events if isinstance(event.content, dict))

    denied: list[bool] = []
    await _run(_external_send_tool(True, denied), ApprovalStatus.DENIED)
    assert denied == []


@pytest.mark.asyncio
@pytest.mark.parametrize("server_evidence", [None, {"revision": "7"}])
async def test_preflight_approval_rejects_edits_and_remains_pending_for_the_original_call(server_evidence) -> None:
    executed: list[bool] = []

    async def try_edit(event):
        assert event.content["arguments_editable"] is False
        request_id = event.content["id"]
        for manager in (get_approval_manager(), ApprovalManager()):
            with pytest.raises(ApprovalArgumentsLockedError):
                await manager.respond_to_approval(
                    request_id, ApprovalStatus.APPROVED, _TEST_USER_ID, modified_arguments={"body": "A new commitment."}
                )
        retained = await ArtifactService.get_approval_request(request_id)
        assert retained is not None and retained.status == ApprovalStatus.PENDING and not retained.arguments_editable
        assert executed == []

    events = await _run(
        _external_send_tool(True, executed, server_evidence=server_evidence),
        ApprovalStatus.APPROVED,
        before_decision=try_edit,
    )
    assert [event for event in events if event.type == EventType.ERROR] == []
    assert len(executed) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "nested_actor", "outer_actor", "outer_call", "outer_arguments"])
async def test_missing_or_mismatched_persisted_evidence_never_executes(fault: str) -> None:
    corruption_applied = False

    async def corrupt_persisted_approval(request_id: str) -> None:
        nonlocal corruption_applied
        async with get_async_session() as session:
            record = await session.get(ArtifactInstance, request_id)
            assert record is not None
            content = copy.deepcopy(record.content)
            if fault == "missing":
                del content["server_evidence"]
            elif fault == "nested_actor":
                content["server_evidence"]["actor_id"] = canonical_test_user_id("another-approver")
            elif fault == "outer_actor":
                content["user_id"] = canonical_test_user_id("another-approver")
            elif fault == "outer_call":
                content["call_id"] = "a-different-call"
            else:
                content["arguments"] = {"body": "A different commitment."}
            record.content = content
            await session.commit()
            corruption_applied = True

    executed: list[bool] = []
    events = await _run(
        _external_send_tool(True, executed, server_evidence={"revision": "7"}),
        ApprovalStatus.APPROVED,
        after_decision=corrupt_persisted_approval,
    )
    assert len([event for event in events if event.type == EventType.APPROVAL_REQUIRED]) == 1
    assert corruption_applied
    [error] = [event for event in events if event.type == EventType.ERROR]
    assert error.content["error_type"] == "APPROVAL_EVIDENCE_INVALID"
    assert executed == []


@pytest.mark.asyncio
async def test_a_call_the_check_finds_safe_does_not_inherit_an_earlier_calls_approval(processing_tenant: str) -> None:
    executed: list[bool] = []
    evidence_seen: list[Any] = []
    earlier_evidence = ToolApprovalEvidence(
        tenant=processing_tenant,
        actor_id=_TEST_USER_ID,
        conversation_id=str(uuid.uuid4()),
        call_id="a-different-call",
        tool_name="external_send_probe",
        arguments={"body": "An earlier commitment."},
        value={"revision": "7"},
    )
    events = await _run(
        _external_send_tool(False, executed, evidence_seen=evidence_seen),
        ApprovalStatus.APPROVED,
        inherited_evidence=earlier_evidence,
    )

    assert EventType.APPROVAL_REQUIRED not in [event.type for event in events]
    assert executed == [False]
    assert evidence_seen == [None]
