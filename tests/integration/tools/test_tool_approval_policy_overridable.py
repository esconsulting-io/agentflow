"""A run-scoped approval policy cannot disable approval on a tool that declares it mandatory.

Journeys and automations may send ``tool_approval_policies="never"`` (every tool) or ``{"never": [...]}``. A tool
declared with ``ApprovalConfig(policy_overridable=False)`` must still pause for a human under either form; ordinary
approval tools keep skipping approval, and the artifact-reviewed path (no approval override, ``never`` for the
reviewed tool) keeps running without a second prompt. Driven through the real ``Tool.run`` approval path against a
migrated tenant database.
"""

from __future__ import annotations

import json
from typing import Any
import uuid

import pytest

from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import tenant_context
from agentflow_core.decorators.tool import _process_approval_config
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.models.executable import EventType
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]

_TEST_USER_ID = canonical_test_user_id("approval-policy-tester")
_MANDATORY = ApprovalConfig(enabled=True, policy_overridable=False)


@pytest.fixture(autouse=True)
async def _bind_policy_tester(processing_tenant: str):
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_TEST_USER_ID)
    try:
        async with tenant_context(processing_tenant):
            yield
    finally:
        clear_context()


def _delete_tool(approval_config: ApprovalConfig | None, executed: list[str]) -> Tool:
    name = f"delete_records_probe_{uuid.uuid4().hex[:8]}"

    async def delete_records_probe(record_id: str) -> dict[str, Any]:
        executed.append(record_id)
        return {"deleted": record_id}

    return Tool(
        name=name,
        description="Deletes a CRM record.",
        func=delete_records_probe,
        approval_config=approval_config,
    )


async def _run(
    tool: Tool,
    *,
    request_context: RuntimeContext,
    decision: ApprovalStatus | None,
    **run_kwargs: Any,
) -> list[Any]:
    conversation = await ConversationService.create_conversation(owner_user_id=_TEST_USER_ID, title="policy")
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    events: list[Any] = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(
            call_id=call_id,
            conversation_id=conversation.id,
            request_context=request_context,
        ),
        input=json.dumps({"record_id": "rec_1"}),
        stream=True,
        verbose=False,
        **run_kwargs,
    ):
        events.append(event)
        if event.type == EventType.APPROVAL_REQUIRED:
            assert decision is not None, "approval was requested but the test expected none"
            await get_approval_manager().respond_to_approval(
                event.content["id"], status=decision, approver_id=_TEST_USER_ID, reason="policy test"
            )
    return events


def _approval_requests(events: list[Any]) -> list[Any]:
    return [event for event in events if event.type == EventType.APPROVAL_REQUIRED]


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_form", ["string", "never_list"])
@pytest.mark.parametrize(
    "declared",
    [_MANDATORY, _process_approval_config({"enabled": True, "policy_overridable": False})],
    ids=["model", "decorator_dict"],
)
async def test_never_policy_cannot_skip_mandatory_approval(policy_form: str, declared: ApprovalConfig) -> None:
    executed: list[str] = []
    tool = _delete_tool(declared, executed)
    policy = "never" if policy_form == "string" else {"never": [tool.name]}

    approved = await _run(
        tool,
        request_context=RuntimeContext(memory_enabled=True, tool_approval_policies=policy),
        decision=ApprovalStatus.APPROVED,
    )

    assert len(_approval_requests(approved)) == 1
    assert executed == ["rec_1"]

    denied = await _run(
        tool,
        request_context=RuntimeContext(memory_enabled=True, tool_approval_policies=policy),
        decision=ApprovalStatus.DENIED,
    )

    assert len(_approval_requests(denied)) == 1
    assert executed == ["rec_1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_form", ["string", "never_list"])
async def test_never_policy_still_skips_ordinary_approval(policy_form: str) -> None:
    executed: list[str] = []
    tool = _delete_tool(ApprovalConfig(enabled=True), executed)
    policy = "never" if policy_form == "string" else {"never": [tool.name]}

    events = await _run(
        tool, request_context=RuntimeContext(memory_enabled=True, tool_approval_policies=policy), decision=None
    )

    assert _approval_requests(events) == []
    assert executed == ["rec_1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "approval_config",
    [None, ApprovalConfig(enabled=True), _MANDATORY],
    ids=["no_declared_approval", "ordinary", "mandatory"],
)
async def test_always_policy_requires_approval(approval_config: ApprovalConfig | None) -> None:
    executed: list[str] = []
    tool = _delete_tool(approval_config, executed)

    events = await _run(
        tool,
        request_context=RuntimeContext(memory_enabled=True, tool_approval_policies="always"),
        decision=ApprovalStatus.APPROVED,
    )

    assert len(_approval_requests(events)) == 1
    assert executed == ["rec_1"]


@pytest.mark.asyncio
async def test_artifact_reviewed_execution_of_a_mandatory_tool_does_not_prompt_again() -> None:
    """Mirrors ``agentflow_core/tools/artifact_actions.py``: the human approved the artifact already."""
    executed: list[str] = []
    tool = _delete_tool(_MANDATORY, executed)

    request_context = RuntimeContext(
        memory_enabled=True,
        interactive_client=False,
        automated=False,
        origin_type="artifact_action",
        tool_approval_policies={"never": [tool.name]},
    )

    events = await _run(tool, request_context=request_context, decision=None, approval_config_override=None)

    assert _approval_requests(events) == []
    assert executed == ["rec_1"]
