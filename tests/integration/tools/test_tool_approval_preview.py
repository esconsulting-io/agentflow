"""A tool's pre-approval check can hand the approver a preview of what the call will do.

``send_email`` replies resolve their real recipients from the target email; the approval card must show that
resolved list, not the model's arguments. The check runs before the wait and its JSON object reaches the approver
as ``content.approval_preview`` on APPROVAL_REQUIRED. Driven through the real ``Tool.run`` approval path against a
migrated tenant database.
"""

from __future__ import annotations

import json
from typing import Any
import uuid

import pytest

from framework.context.tool_context import clear_context
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.executable import EventType
from framework.services.approval_manager import get_approval_manager
from framework.services.conversation_service import ConversationService
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from framework.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]

_TEST_USER_ID = canonical_test_user_id("approval-preview-tester")


@pytest.fixture(autouse=True)
async def _principal_context(processing_tenant: str):
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_TEST_USER_ID)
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


async def _run(tool: Tool, decision: ApprovalStatus) -> list[Any]:
    conversation = await ConversationService.create_conversation(owner_user_id=_TEST_USER_ID, title="preview")
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    events: list[Any] = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id=call_id, conversation_id=conversation.id),
        input=json.dumps({"body": "Confirming Thursday."}),
        stream=True,
        verbose=False,
    ):
        events.append(event)
        if event.type == EventType.APPROVAL_REQUIRED:
            await get_approval_manager().respond_to_approval(
                event.content["id"], status=decision, approver_id=_TEST_USER_ID, reason="approval preview test"
            )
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
    assert "approval_preview must be a string-keyed JSON object" in repr([event.content for event in events])
    assert executed == []
