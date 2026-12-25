"""An approval requested by an unattended (automated workflow) run waits as the owner's pending approval, then
resumes, records a denial, or expires; it never waits forever.

Driven through the production ``Tool.run`` approval path with an ``automated`` request context against a migrated
tenant database. The approver answers later and separately, the way the owner answers from their inbox, not inside
the event loop that raised the card. Covers a tool's own approval, a saved ``always`` policy, and a conditional
``RequiredApproval`` from a pre-approval check (#1727) under a ``never`` policy.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
import uuid

import pytest

from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.config import settings
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import tenant_context
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.approval_models import ApprovalStatus, RequiredApproval
from agentflow_core.models.executable import Event, EventType
from agentflow_core.tools import approval_manager
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]

_OWNER = canonical_test_user_id("automation-owner")


@pytest.fixture(autouse=True)
async def _bind_automation_owner(processing_tenant: str):
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_OWNER)
    try:
        async with tenant_context(processing_tenant):
            yield
    finally:
        clear_context()


def _delete_tool(executed: list[str], approval_config: ApprovalConfig | None) -> Tool:
    async def delete_records_probe(record_id: str) -> dict[str, Any]:
        executed.append(record_id)
        return {"deleted": record_id}

    return Tool(
        name="delete_records_probe",
        description="Deletes CRM records.",
        func=delete_records_probe,
        approval_config=approval_config,
    )


def _external_send_tool(executed: list[bool]) -> Tool:
    async def external_send_probe(body: str, *, runtime: ToolRuntimeContext) -> dict[str, Any]:
        executed.append(runtime.execution.user_approved)
        return {"sent": True}

    async def _external(arguments: dict[str, Any], runtime: ToolRuntimeContext) -> RequiredApproval:
        return RequiredApproval(preview={"destination": "DM: Priya Shah", "external_teams": ["Acme Corp"]})

    tool = Tool(
        name="external_send_probe",
        description="Sends a message.",
        func=external_send_probe,
    )
    tool.pre_approval_check = _external
    return tool


class _Run:
    """One tool call in an unattended run, consumed in the background like a workflow turn."""

    def __init__(
        self, tool: Tool, arguments: dict[str, Any], request_context: RuntimeContext, **run_kwargs: Any
    ) -> None:
        self._run_kwargs = run_kwargs
        self.events: list[Event] = []
        self.required = asyncio.Event()
        self._tool = tool
        self._arguments = arguments
        self._request_context = request_context
        self.task: asyncio.Task[None] | None = None
        self.conversation_id = ""

    async def start(self) -> None:
        conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, title="automation run")
        self.conversation_id = conversation.id
        self.task = asyncio.create_task(self._consume())

    async def _consume(self) -> None:
        async for event in self._tool.run(
            runtime=build_tool_runtime_context(
                call_id=f"call_{uuid.uuid4().hex[:12]}",
                conversation_id=self.conversation_id,
                request_context=self._request_context,
            ),
            input=json.dumps(self._arguments),
            stream=True,
            verbose=False,
            **self._run_kwargs,
        ):
            self.events.append(event)
            if event.type == EventType.APPROVAL_REQUIRED:
                self.required.set()

    def of(self, event_type: EventType) -> list[Event]:
        return [event for event in self.events if event.type == event_type]

    async def finished(self, timeout: float) -> None:
        assert self.task is not None
        await asyncio.wait_for(self.task, timeout=timeout)


def _automated(**fields: Any) -> RuntimeContext:
    return RuntimeContext(automated=True, origin_type="workflow_chat", memory_enabled=True, **fields)


async def _pending_request(run: _Run) -> Any:
    await asyncio.wait_for(run.required.wait(), timeout=30)
    [required] = run.of(EventType.APPROVAL_REQUIRED)
    [request] = await ArtifactService.list_approval_requests(run.conversation_id)
    assert request.id == required.content["id"]
    return required, request


@pytest.mark.asyncio
async def test_an_unattended_approval_waits_for_the_owner_then_resumes_on_approve() -> None:
    executed: list[str] = []
    run = _Run(_delete_tool(executed, ApprovalConfig(enabled=True)), {"record_id": "opp-1"}, _automated())
    await run.start()

    required, request = await _pending_request(run)
    # The run is paused on a durable pending approval for the owner, with an expiry instead of no timeout.
    assert required.content["timeout"] == settings.settings.UNATTENDED_APPROVAL_TIMEOUT_SECONDS == 86400
    assert request.status == ApprovalStatus.PENDING
    assert request.user_id == _OWNER
    assert request.timeout_seconds == 86400
    assert request.expires_at is not None
    await asyncio.sleep(1)
    assert executed == []
    assert not run.task.done()

    await get_approval_manager().respond_to_approval(
        request.id, status=ApprovalStatus.APPROVED, approver_id=_OWNER, reason="owner approved from inbox"
    )
    await run.finished(timeout=30)

    assert executed == ["opp-1"]
    assert run.of(EventType.APPROVAL_APPROVED)
    [stored] = await ArtifactService.list_approval_requests(run.conversation_id)
    assert stored.status == ApprovalStatus.APPROVED


@pytest.mark.asyncio
async def test_an_unattended_denial_records_the_outcome_and_does_not_run_the_tool() -> None:
    executed: list[str] = []
    run = _Run(_delete_tool(executed, ApprovalConfig(enabled=True)), {"record_id": "opp-2"}, _automated())
    await run.start()
    _required, request = await _pending_request(run)

    await get_approval_manager().respond_to_approval(
        request.id, status=ApprovalStatus.DENIED, approver_id=_OWNER, reason="not this one"
    )
    await run.finished(timeout=30)

    assert executed == []
    [denied] = run.of(EventType.APPROVAL_DENIED)
    assert denied.content["reason"] == "not this one"
    [stored] = await ArtifactService.list_approval_requests(run.conversation_id)
    assert stored.status == ApprovalStatus.DENIED

    # The workflow engine reads the outcome from the run's chat response.
    from agentflow_core.app.endpoints.chat_replay import _workflow_run_record_payload

    assert await _workflow_run_record_payload(run.conversation_id, {"node_key": "agent_chat"}) == {
        "tool_calls": [],
        "artifacts_created": [],
        "approval_requests": [
            {"approval_request_id": stored.id, "tool_name": "delete_records_probe", "status": "denied"}
        ],
    }
    assert await _workflow_run_record_payload(run.conversation_id, None) == {}


@pytest.mark.asyncio
async def test_an_unanswered_unattended_approval_expires_with_a_timeout_outcome(monkeypatch) -> None:
    monkeypatch.setattr(settings.settings, "UNATTENDED_APPROVAL_TIMEOUT_SECONDS", 30)
    expires = asyncio.Event()
    waits: list[float] = []

    async def wait_until_expiry(seconds: float) -> None:
        waits.append(seconds)
        await expires.wait()

    # The manager sleeps for the request's whole timeout; only that sleep ends early here.
    monkeypatch.setattr(approval_manager, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": wait_until_expiry}))
    executed: list[str] = []
    run = _Run(_delete_tool(executed, ApprovalConfig(enabled=True)), {"record_id": "opp-3"}, _automated())
    await run.start()
    required, _request = await _pending_request(run)
    assert required.content["timeout"] == 30
    assert waits == [30]
    assert not run.of(EventType.APPROVAL_TIMEOUT)

    expires.set()
    await run.finished(timeout=30)

    assert executed == []
    assert run.of(EventType.APPROVAL_TIMEOUT)
    [stored] = await ArtifactService.list_approval_requests(run.conversation_id)
    assert stored.status == ApprovalStatus.TIMEOUT


@pytest.mark.asyncio
async def test_a_saved_always_policy_queues_an_approval_in_an_unattended_run() -> None:
    executed: list[str] = []
    run = _Run(
        _delete_tool(executed, None),
        {"record_id": "opp-4"},
        _automated(tool_approval_policies={"always": ["delete_records_probe"]}),
    )
    await run.start()
    required, request = await _pending_request(run)
    assert required.content["timeout"] == 86400

    await get_approval_manager().respond_to_approval(
        request.id, status=ApprovalStatus.APPROVED, approver_id=_OWNER, reason="ok"
    )
    await run.finished(timeout=30)
    assert executed == ["opp-4"]


@pytest.mark.asyncio
async def test_a_required_approval_waits_for_the_owner_under_a_never_policy() -> None:
    executed: list[bool] = []
    run = _Run(_external_send_tool(executed), {"body": "Renewal update"}, _automated(tool_approval_policies="never"))
    await run.start()
    required, request = await _pending_request(run)
    assert required.content["approval_preview"]["external_teams"] == ["Acme Corp"]
    assert required.content["timeout"] == 86400

    await get_approval_manager().respond_to_approval(
        request.id, status=ApprovalStatus.APPROVED, approver_id=_OWNER, reason="ok"
    )
    await run.finished(timeout=30)
    assert executed == [True]


@pytest.mark.asyncio
async def test_an_attended_chat_keeps_the_tools_own_timeout() -> None:
    executed: list[str] = []
    run = _Run(
        _delete_tool(executed, ApprovalConfig(enabled=True)),
        {"record_id": "opp-5"},
        RuntimeContext(memory_enabled=True),
    )
    await run.start()
    required, request = await _pending_request(run)
    assert required.content["timeout"] is None
    assert request.timeout_seconds is None

    await get_approval_manager().respond_to_approval(
        request.id, status=ApprovalStatus.DENIED, approver_id=_OWNER, reason="cleanup"
    )
    await run.finished(timeout=30)


@pytest.mark.asyncio
async def test_a_workflow_run_signed_for_its_owner_can_carry_the_saved_approval_policy(processing_tenant: str) -> None:
    """The API runs an automation with a service token signed on behalf of the owner. That token may bind the
    automation's saved policy; a person's own token still may not. (Before, every saved policy made the run 403.)"""
    from fastapi import HTTPException
    from starlette.requests import Request

    from agentflow_core.app.agent_tool_preflight import _bind_tool_approval_policies
    from agentflow_core.app.endpoints.shared import BaseAgentRequest
    from agentflow_core.app.middleware.auth import principals as auth_principals
    from agentflow_core.config.settings import AUTH_CLAIM_NAMESPACE
    from agentflow_core.context.tool_context import set_tool_approval_policies

    workflow_principal = await auth_principals._get_machine_principal(
        Request({"type": "http", "headers": []}),
        "verified-token",
        claims={
            "sub": "contoso-api@clients",
            "iss": "https://issuer.example/",
            "tenant": processing_tenant,
            "scope": "agentflow:agent:chat agentflow:delegate",
            f"{AUTH_CLAIM_NAMESPACE}actor_user_id": "auth0|automation-owner",
            f"{AUTH_CLAIM_NAMESPACE}actor_issuer": "https://issuer.example/",
            f"{AUTH_CLAIM_NAMESPACE}actor_provider": "auth0",
        },
    )
    assert workflow_principal.delegated_actor is not None
    assert workflow_principal.principal_kind == "human"

    def _request() -> BaseAgentRequest:
        return BaseAgentRequest(message="Run", message_id=str(uuid.uuid4()), tool_approval_policies="never")

    try:
        assert _bind_tool_approval_policies(None, _request(), workflow_principal, set()) == "never"
        set_tool_approval_policies(None)
        person = set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_OWNER)
        with pytest.raises(HTTPException) as refused:
            _bind_tool_approval_policies(None, _request(), person, set())
        assert refused.value.status_code == 403
    finally:
        set_tool_approval_policies(None)


async def _workflow_principal(tenant: str, actor_subject: str):
    """The API's run-as-owner credential: a machine token signed on behalf of the owner (built by the middleware)."""
    from starlette.requests import Request

    from agentflow_core.app.middleware.auth import principals as auth_principals
    from agentflow_core.config.settings import AUTH_CLAIM_NAMESPACE

    return await auth_principals._get_machine_principal(
        Request({"type": "http", "headers": []}),
        "verified-token",
        claims={
            "sub": "contoso-api@clients",
            "iss": "https://issuer.example/",
            "tenant": tenant,
            "scope": "agentflow:agent:chat agentflow:delegate",
            f"{AUTH_CLAIM_NAMESPACE}actor_user_id": actor_subject,
            f"{AUTH_CLAIM_NAMESPACE}actor_issuer": "https://issuer.example/",
            f"{AUTH_CLAIM_NAMESPACE}actor_provider": "auth0",
        },
    )


def _registered_update_tool(name: str, executed: list[str], approval: ApprovalConfig) -> Tool:
    async def update_field_probe(record_id: str) -> dict[str, Any]:
        executed.append(record_id)
        return {"updated": record_id}

    from agentflow_core.tools.registry import tool_registry

    tool = Tool(name=name, description="Updates a CRM field.", func=update_field_probe, approval_config=approval)
    tool_registry.register_tool(tool)
    return tool


def _grant(tool: Tool, *, by: str, approval: ApprovalConfig | None = None):
    from agentflow_core.approvals.tool_pre_authorization import ToolPreAuthorization, approval_fingerprint

    return ToolPreAuthorization(
        tool_name=tool.name,
        authorized_by_user_id=by,
        authorized_at="2026-10-10T20:00:00+00:00",
        approval_fingerprint=approval_fingerprint(tool.name, approval or tool.approval_config),
    )


async def _effective(tenant: str, grants: list, actor: str) -> list[str] | None:
    from agentflow_core.app.agent_tool_preflight import _bind_tool_pre_authorizations
    from agentflow_core.app.endpoints.shared import BaseAgentRequest

    request = BaseAgentRequest(message="Run", message_id=str(uuid.uuid4()), tool_pre_authorizations=grants)
    try:
        return _bind_tool_pre_authorizations(request, await _workflow_principal(tenant, actor))
    finally:
        # Building the workflow principal binds its request context; restore the owner's for the run below.
        set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=_OWNER)


@pytest.mark.asyncio
async def test_an_owner_pre_authorized_tool_runs_unattended_without_pausing(processing_tenant: str) -> None:
    executed: list[str] = []
    tool = _registered_update_tool(f"update_field_{uuid.uuid4().hex[:6]}", executed, ApprovalConfig(enabled=True))
    effective = await _effective(processing_tenant, [_grant(tool, by="auth0|owner")], "auth0|owner")
    assert effective == [tool.name]

    run = _Run(
        tool, {"record_id": "opp-9"}, _automated(tool_approval_policies="never", owner_pre_authorized_tools=effective)
    )
    await run.start()
    await run.finished(timeout=30)
    assert EventType.APPROVAL_REQUIRED not in [event.type for event in run.events]
    assert executed == ["opp-9"]


@pytest.mark.asyncio
async def test_a_grant_never_covers_a_non_overridable_tool_a_changed_tool_or_another_user(
    processing_tenant: str,
) -> None:
    locked: list[str] = []
    non_overridable = _registered_update_tool(
        f"delete_records_{uuid.uuid4().hex[:6]}", locked, ApprovalConfig(enabled=True, policy_overridable=False)
    )
    changed = _registered_update_tool(
        f"update_field_{uuid.uuid4().hex[:6]}", [], ApprovalConfig(enabled=True, timeout_seconds=600)
    )
    other = _registered_update_tool(f"update_field_{uuid.uuid4().hex[:6]}", [], ApprovalConfig(enabled=True))
    grants = [
        _grant(non_overridable, by="auth0|owner"),
        # Granted against the tool's earlier approval contract: the config change cleared it.
        _grant(changed, by="auth0|owner", approval=ApprovalConfig(enabled=True)),
        # Granted by someone else (or by a previous owner).
        _grant(other, by="auth0|someone-else"),
    ]
    assert await _effective(processing_tenant, grants, "auth0|owner") == []

    # The non-overridable delete still pauses for the owner even with the grant and a 'never' policy.
    run = _Run(
        non_overridable,
        {"record_id": "opp-10"},
        _automated(tool_approval_policies="never", owner_pre_authorized_tools=[non_overridable.name]),
    )
    await run.start()
    required, request = await _pending_request(run)
    assert required.content["timeout"] == 86400
    await get_approval_manager().respond_to_approval(
        request.id, status=ApprovalStatus.DENIED, approver_id=_OWNER, reason="keep it"
    )
    await run.finished(timeout=30)
    assert locked == []


@pytest.mark.asyncio
async def test_a_grant_covers_a_tool_the_run_reaches_through_a_sub_agent(processing_tenant: str) -> None:
    """CRM writes live on a sub-agent (RecordsAgent): the owner's grant reaches its tools; non-overridable stays."""
    executed: list[str] = []
    tool = _registered_update_tool(f"update_field_{uuid.uuid4().hex[:6]}", executed, ApprovalConfig(enabled=True))
    locked: list[str] = []
    non_overridable = _registered_update_tool(
        f"delete_records_{uuid.uuid4().hex[:6]}", locked, ApprovalConfig(enabled=True, policy_overridable=False)
    )
    granted = await _effective(
        processing_tenant,
        [_grant(tool, by="auth0|owner"), _grant(non_overridable, by="auth0|owner")],
        "auth0|owner",
    )
    assert granted == [tool.name]
    delegated = _automated(owner_pre_authorized_tools=[tool.name, non_overridable.name]).for_child_agent()

    run = _Run(tool, {"record_id": "opp-21"}, delegated)
    await run.start()
    await run.finished(timeout=30)
    assert EventType.APPROVAL_REQUIRED not in [event.type for event in run.events]
    assert executed == ["opp-21"]

    blocked = _Run(non_overridable, {"record_id": "opp-22"}, delegated)
    await blocked.start()
    _, request = await _pending_request(blocked)
    await get_approval_manager().respond_to_approval(
        request.id, status=ApprovalStatus.DENIED, approver_id=_OWNER, reason="keep it"
    )
    await blocked.finished(timeout=30)
    assert locked == []


@pytest.mark.asyncio
async def test_a_never_policy_waives_no_approval_source_in_an_unattended_run() -> None:
    """The approval may come from the agent's tool config rather than the tool: 'never' still cannot waive it."""
    executed: list[str] = []
    run = _Run(
        _delete_tool(executed, None),
        {"record_id": "opp-23"},
        _automated(tool_approval_policies="never"),
        approval_config_override=ApprovalConfig(enabled=True),
    )
    await run.start()
    _, request = await _pending_request(run)
    await get_approval_manager().respond_to_approval(
        request.id, status=ApprovalStatus.DENIED, approver_id=_OWNER, reason="keep it"
    )
    await run.finished(timeout=30)
    assert executed == []


@pytest.mark.asyncio
async def test_a_person_cannot_send_pre_authorizations(processing_tenant: str) -> None:
    from fastapi import HTTPException

    from agentflow_core.app.agent_tool_preflight import _bind_tool_pre_authorizations
    from agentflow_core.app.endpoints.shared import BaseAgentRequest

    tool = _registered_update_tool(f"update_field_{uuid.uuid4().hex[:6]}", [], ApprovalConfig(enabled=True))
    person = set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_OWNER)
    request = BaseAgentRequest(
        message="Run", message_id=str(uuid.uuid4()), tool_pre_authorizations=[_grant(tool, by="auth0|owner")]
    )
    with pytest.raises(HTTPException) as refused:
        _bind_tool_pre_authorizations(request, person)
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_the_contract_endpoint_reports_what_an_owner_can_pre_authorize(processing_tenant: str) -> None:
    from agentflow_core.app.asgi import app
    from agentflow_core.app.endpoints.approval import ToolApprovalContractsRequest, get_tool_approval_contracts
    from agentflow_core.app.middleware.auth import get_current_principal
    from agentflow_core.app.middleware.auth.dependencies import _require_delegated_principal_scopes
    from agentflow_core.approvals.tool_pre_authorization import approval_fingerprint

    owner_workflow = await _workflow_principal(processing_tenant, "auth0|owner")
    # The workflow engine calls it with the owner's delegated workflow token: the route's own auth admits it.
    [route] = [r for r in app.routes if getattr(r, "path", None) == "/api/v1/approvals/tool-contracts"]
    [auth] = [d for d in route.dependant.dependencies if d.call is get_current_principal]
    _require_delegated_principal_scopes(owner_workflow, tuple(auth.own_oauth_scopes or ()))

    open_tool = _registered_update_tool(f"update_field_{uuid.uuid4().hex[:6]}", [], ApprovalConfig(enabled=True))
    locked = _registered_update_tool(
        f"delete_records_{uuid.uuid4().hex[:6]}", [], ApprovalConfig(enabled=True, policy_overridable=False)
    )
    contracts = await get_tool_approval_contracts(
        ToolApprovalContractsRequest(tool_names=[open_tool.name, locked.name]),
        owner_workflow,
    )
    assert [(c.tool_name, c.approval_required, c.pre_authorizable) for c in contracts] == [
        (open_tool.name, True, True),
        (locked.name, True, False),
    ]
    assert contracts[0].approval_fingerprint == approval_fingerprint(open_tool.name, open_tool.approval_config)


@pytest.mark.asyncio
async def test_a_saved_never_policy_without_a_grant_cannot_waive_a_tools_own_approval_in_an_unattended_run() -> None:
    """'Delete nightly, don't ask me' saved tool_approval_policies='never' but no owner pre-authorization (or the
    grant was cleared). Unattended, the delete still waits for the owner; attended chats keep honouring the policy."""
    executed: list[str] = []
    run = _Run(
        _delete_tool(executed, ApprovalConfig(enabled=True)),
        {"record_id": "opp-6"},
        _automated(tool_approval_policies="never"),
    )
    await run.start()
    required, request = await _pending_request(run)
    assert required.content["timeout"] == 86400
    await get_approval_manager().respond_to_approval(
        request.id, status=ApprovalStatus.DENIED, approver_id=_OWNER, reason="keep the records"
    )
    await run.finished(timeout=30)
    assert executed == []
    assert run.of(EventType.APPROVAL_DENIED)

    attended: list[str] = []
    chat = _Run(
        _delete_tool(attended, ApprovalConfig(enabled=True)),
        {"record_id": "opp-7"},
        RuntimeContext(memory_enabled=True, tool_approval_policies="never"),
    )
    await chat.start()
    await chat.finished(timeout=30)
    assert EventType.APPROVAL_REQUIRED not in [event.type for event in chat.events]
    assert attended == ["opp-7"]
