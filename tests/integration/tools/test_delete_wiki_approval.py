"""Integration contract for the ``delete_wiki`` approval gate, driven through the agent's ``ToolExecutor``.

Every case runs on its own freshly provisioned, migrated and bootstrapped tenant database. The MainAgent is built by
``AgentFactory.create_from_db`` (so its assignments, catalog approval defaults and ``agent_tools.config`` overrides are
hydrated by production code), and the tool call is dispatched through the same ``ToolExecutor`` the agent loop uses. The
approval decision is made through the process ``ApprovalManager``, exactly as the approval endpoint does, against a real
conversation whose approval artifact is persisted in the tenant database.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from typing import Any
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.execution.root_turn_authority import detached_root_turn
from agentflow_core.execution.runtime_partition import PersonalScopePartition
from agentflow_core.models.approval_models import ApprovalDecisionOutcome, ApprovalStatus
from agentflow_core.models.executable import Event, EventType, ExecutionContext
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.wiki import delete_wiki_page, get_wiki_page, upsert_wiki_page
from agentflow_core.wiki.wiki_service import wiki_version_token
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.session_database import clone_migrated_tenant
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_LEGACY = PersonalScopePartition(None)
_TENANT_PREFIX = "processing-test-delete-wiki-"
_PAGE_PATH = "projects/acme.md"
_PAGE_CONTENT = "# Acme\n\nRenewal closes in Q3."


@dataclass(frozen=True)
class Tenant:
    name: str
    user_id: str
    main_agent_id: str
    conversation_id: str


@dataclass(frozen=True)
class DeleteRun:
    events: list[Event]
    approval_requests: list[dict[str, Any]]
    # The decoded ``tool`` message the executor appended to the model's history for this call.
    tool_result: Any


@pytest_asyncio.fixture(loop_scope="module")
async def delete_wiki_tenant() -> AsyncIterator[Tenant]:
    """A disposable tenant database for one test: provisioned, migrated, bootstrapped, then dropped."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("delete_wiki integration tests require DATABASE_URL for a disposable tenant database")
    provisioner = TenantProvisioner()
    name = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    await clone_migrated_tenant(name)
    user_id = canonical_test_user_id(RealTestDataFactory.create_unique_id("delete-wiki-user"))
    try:
        async with tenant_context(name):
            db = await get_database()
            await bootstrap_tenant(db)
            main_agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
            assert main_agent is not None
            set_full_context_fixture(bearer_token=None, tenant_id=name, user_id=user_id, agent_id=main_agent.id)
            conversation = await ConversationService.create_conversation(
                owner_user_id=user_id,
                agent_id=main_agent.id,
                title="Wiki cleanup",
            )
            clear_context()
        yield Tenant(name=name, user_id=user_id, main_agent_id=main_agent.id, conversation_id=conversation.id)
    finally:
        clear_context()
        entry = _tenant_database_registry.detach_for_testing(name)
        if entry is not None:
            await entry.close()
        await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


def _bind(delete_wiki_tenant: Tenant) -> None:
    set_full_context_fixture(
        bearer_token=None,
        tenant_id=delete_wiki_tenant.name,
        user_id=delete_wiki_tenant.user_id,
        agent_id=delete_wiki_tenant.main_agent_id,
    )


async def _seed_page(delete_wiki_tenant: Tenant) -> str:
    """Write the page as the user would and return the CAS token ``load_wiki(read)`` hands the model."""
    async with tenant_context(delete_wiki_tenant.name):
        _bind(delete_wiki_tenant)
        try:
            page = await upsert_wiki_page(delete_wiki_tenant.user_id, _PAGE_PATH, _PAGE_CONTENT, partition=_LEGACY)
        finally:
            clear_context()
    return wiki_version_token(page.updated_at)


async def _page(delete_wiki_tenant: Tenant) -> tuple[str, str] | None:
    async with tenant_context(delete_wiki_tenant.name):
        _bind(delete_wiki_tenant)
        try:
            page = await get_wiki_page(delete_wiki_tenant.user_id, _PAGE_PATH, partition=_LEGACY)
        finally:
            clear_context()
    return None if page is None else (page.content, wiki_version_token(page.updated_at))


async def _opt_out_of_approval(delete_wiki_tenant: Tenant) -> None:
    """Persist the per-agent ``require_approval: false`` override the agent tool editor writes."""
    async with tenant_context(delete_wiki_tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            tool_id = await session.scalar(sa.text("SELECT id FROM tools WHERE name = 'delete_wiki'"))
        assert tool_id is not None
        assert await AgentCatalogStore(db).assign_tool_to_agent(
            delete_wiki_tenant.main_agent_id, str(tool_id), {"require_approval": False}
        )


async def _main_agent(delete_wiki_tenant: Tenant) -> Agent:
    async with tenant_context(delete_wiki_tenant.name):
        return await AgentFactory.create_from_db(delete_wiki_tenant.main_agent_id)


def _executor(agent: Agent) -> ToolExecutor:
    return ToolExecutor(
        tool_manager=agent.tool_manager,
        memory_manager=agent.memory_manager,
        agent_name=agent.name,
        agent_id=agent._db_agent_id,
        sub_agent_parent_id=agent._db_agent_id,
        expected_tool_fingerprints=agent._active_tool_policy_fingerprints,
    )


async def _delete(
    delete_wiki_tenant: Tenant,
    expected_updated_at: str,
    *,
    on_approval_required: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> DeleteRun:
    """Dispatch one model-issued ``delete_wiki`` call; ``on_approval_required`` plays the approving user."""
    agent = await _main_agent(delete_wiki_tenant)
    tool_call_id = f"call_{uuid.uuid4().hex[:16]}"
    tool_call = {
        "id": tool_call_id,
        "type": "function",
        "function": {
            "name": "delete_wiki",
            "arguments": json.dumps({"path": _PAGE_PATH, "expected_updated_at": expected_updated_at}),
        },
    }
    events: list[Event] = []
    approval_requests: list[dict[str, Any]] = []
    async with tenant_context(delete_wiki_tenant.name):
        _bind(delete_wiki_tenant)
        try:
            context = ExecutionContext(
                call_id=f"turn_{uuid.uuid4().hex[:16]}",
                conversation_id=delete_wiki_tenant.conversation_id,
                tenant_id=delete_wiki_tenant.name,
                user_id=delete_wiki_tenant.user_id,
            )
            context.root_call_id = context.call_id
            async with standalone_conversation_writer(
                conversation_id=delete_wiki_tenant.conversation_id,
                call_id=context.call_id,
                parent_call_id=None,
                user_id=delete_wiki_tenant.user_id,
                message_id=None,
                agent_id=delete_wiki_tenant.main_agent_id,
            ) as run:
                assert run is not None
                with bind_response_root(context.call_id):
                    async for event in _executor(agent).execute([tool_call], context):
                        events.append(event)
                        if event.type == EventType.APPROVAL_REQUIRED:
                            approval_requests.append(dict(event.content))
                            if on_approval_required is None:
                                pytest.fail("delete_wiki asked for approval although no approver was expected")

                            async def approve(
                                callback: Callable[[dict[str, Any]], Awaitable[None]], request: dict[str, Any]
                            ) -> None:
                                # The user's approval/UI request owns a separate task and no generated root.
                                with detached_root_turn():
                                    try:
                                        await callback(request)
                                    finally:
                                        clear_context()

                            await asyncio.create_task(approve(on_approval_required, dict(event.content)))
                    await drain_background_tasks()
                    assert await settle_conversation_run(run_id=run.id, status="completed") is None
        finally:
            clear_context()
    tool_messages = [
        message
        for message in context.conversation_history
        if message.get("role") == MessageRole.TOOL and message.get("tool_call_id") == tool_call_id
    ]
    assert len(tool_messages) == 1, context.conversation_history
    return DeleteRun(
        events=events,
        approval_requests=approval_requests,
        tool_result=json.loads(tool_messages[0]["content"]),
    )


def _decide(delete_wiki_tenant: Tenant, status: ApprovalStatus) -> Callable[[dict[str, Any]], Awaitable[None]]:
    async def respond(request: dict[str, Any]) -> None:
        _bind(delete_wiki_tenant)
        outcome = await get_approval_manager().respond_to_approval(
            request_id=request["id"],
            status=status,
            approver_id=delete_wiki_tenant.user_id,
            reason="Not this page" if status == ApprovalStatus.DENIED else None,
        )
        assert outcome == ApprovalDecisionOutcome.APPLIED

    return respond


@pytest.mark.protected_behavior("security-0091")
async def test_delete_wiki_pauses_for_approval_with_the_page_args_and_deletes_only_after_approval(
    delete_wiki_tenant: Tenant,
) -> None:
    token = await _seed_page(delete_wiki_tenant)
    page_while_pending: list[tuple[str, str] | None] = []

    async def approve_after_checking_page(request: dict[str, Any]) -> None:
        page_while_pending.append(await _page(delete_wiki_tenant))
        await _decide(delete_wiki_tenant, ApprovalStatus.APPROVED)(request)

    run = await _delete(delete_wiki_tenant, token, on_approval_required=approve_after_checking_page)

    [request] = run.approval_requests
    assert request["tool_name"] == "delete_wiki"
    assert request["arguments"] == {"path": _PAGE_PATH, "expected_updated_at": token}
    assert page_while_pending == [(_PAGE_CONTENT, token)]
    assert EventType.APPROVAL_APPROVED in [event.type for event in run.events]
    assert run.tool_result == f"Wiki page deleted: {_PAGE_PATH}. The user can restore it from Wiki › Trash for 30 days."
    assert await _page(delete_wiki_tenant) is None


@pytest.mark.protected_behavior("security-0090")
async def test_delete_wiki_denied_leaves_the_page_and_tells_the_model_it_was_not_executed(
    delete_wiki_tenant: Tenant,
) -> None:
    token = await _seed_page(delete_wiki_tenant)

    run = await _delete(
        delete_wiki_tenant, token, on_approval_required=_decide(delete_wiki_tenant, ApprovalStatus.DENIED)
    )

    assert len(run.approval_requests) == 1
    assert EventType.APPROVAL_DENIED in [event.type for event in run.events]
    assert run.tool_result == {
        "executed": False,
        "terminal_outcome": "approval_denied",
        "approval_request_id": run.approval_requests[0]["id"],
        "tool_name": "delete_wiki",
        "approver": delete_wiki_tenant.user_id,
        "reason": "Not this page",
    }
    assert await _page(delete_wiki_tenant) == (_PAGE_CONTENT, token)


@pytest.mark.protected_behavior("security-0093")
async def test_delete_wiki_rejects_a_page_edited_while_approval_was_pending(delete_wiki_tenant: Tenant) -> None:
    token = await _seed_page(delete_wiki_tenant)
    edited_content = _PAGE_CONTENT + "\n\nUser added this while the approval card was open."
    edited: list[str] = []

    async def edit_then_approve(request: dict[str, Any]) -> None:
        async with tenant_context(delete_wiki_tenant.name):
            _bind(delete_wiki_tenant)
            try:
                page = await upsert_wiki_page(
                    delete_wiki_tenant.user_id,
                    _PAGE_PATH,
                    edited_content,
                    expected_updated_at=datetime.fromisoformat(token).replace(tzinfo=timezone.utc),
                    partition=_LEGACY,
                )
            finally:
                clear_context()
        edited.append(wiki_version_token(page.updated_at))
        await _decide(delete_wiki_tenant, ApprovalStatus.APPROVED)(request)

    run = await _delete(delete_wiki_tenant, token, on_approval_required=edit_then_approve)

    assert len(run.approval_requests) == 1
    assert EventType.APPROVAL_APPROVED in [event.type for event in run.events]
    assert run.tool_result["error_type"] == "WIKI_PAGE_CONFLICT"
    [edited_token] = edited
    assert edited_token != token
    assert await _page(delete_wiki_tenant) == (edited_content, edited_token)


@pytest.mark.protected_behavior("security-0094")
async def test_delete_wiki_reports_a_page_removed_while_approval_was_pending(delete_wiki_tenant: Tenant) -> None:
    token = await _seed_page(delete_wiki_tenant)

    async def remove_then_approve(request: dict[str, Any]) -> None:
        # The user deletes the page from the Wiki UI (``DELETE /wiki/page``) while the card is still open.
        async with tenant_context(delete_wiki_tenant.name):
            _bind(delete_wiki_tenant)
            try:
                await delete_wiki_page(
                    delete_wiki_tenant.user_id,
                    _PAGE_PATH,
                    expected_updated_at=datetime.fromisoformat(token).replace(tzinfo=timezone.utc),
                    partition=_LEGACY,
                )
            finally:
                clear_context()
        await _decide(delete_wiki_tenant, ApprovalStatus.APPROVED)(request)

    run = await _delete(delete_wiki_tenant, token, on_approval_required=remove_then_approve)

    assert len(run.approval_requests) == 1
    assert run.tool_result["error_type"] == "WIKI_PAGE_NOT_FOUND"
    assert await _page(delete_wiki_tenant) is None


@pytest.mark.protected_behavior("security-0092")
async def test_delete_wiki_per_agent_opt_out_deletes_without_asking(delete_wiki_tenant: Tenant) -> None:
    token = await _seed_page(delete_wiki_tenant)
    await _opt_out_of_approval(delete_wiki_tenant)

    run = await _delete(delete_wiki_tenant, token)

    assert run.approval_requests == []
    assert not [event for event in run.events if event.type.value.startswith("approval_")]
    assert run.tool_result == f"Wiki page deleted: {_PAGE_PATH}. The user can restore it from Wiki › Trash for 30 days."
    assert await _page(delete_wiki_tenant) is None
