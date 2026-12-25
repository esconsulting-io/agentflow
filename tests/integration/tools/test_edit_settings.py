"""Integration contract: ``edit_settings`` checks before it asks, fails fast when nobody can approve, and keeps the
chat background to colours and gradients.

Every tool case runs through ``Tool.run`` with an explicit ``ToolRuntimeContext`` on its own freshly provisioned,
migrated and bootstrapped tenant database, with the production settings, agent and approval code. Approval decisions
go through the process ``ApprovalManager``, exactly as the approval endpoint does. The HTTP cases call the real
settings router against the same tenant database.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
import os
import time
from typing import Any
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio

from agentflow_core.app.endpoints import settings as settings_endpoint
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.bundled.tools.settings.edit_settings import edit_settings
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import build_internal_proxy_principal, clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.approval_models import ApprovalDecisionOutcome, ApprovalStatus
from agentflow_core.models.executable import Event, EventType
from agentflow_core.settings.settings_service import get_settings_service
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from agentflow_core.utils.serialization import safe_json_serialize
from tests.fixtures.principals import (
    authenticated_principal_fixture,
    canonical_test_user_id,
    set_full_context_fixture,
)
from tests.fixtures.session_database import clone_migrated_tenant
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_TENANT_PREFIX = "processing-test-edit-settings-"
_GRADIENT = "linear-gradient(135deg, #eff6ff 0%, rgba(219, 234, 254, 0.8) 30%, hsl(190 90% 94%) 100%)"
_REMOTE_BACKGROUNDS = [
    "url(https://attacker.example/pixel.png)",
    'image-set("https://attacker.example/pixel.png" 1x)',
    "\\75rl(https://attacker.example/pixel.png)",
    "linear-gradient(red, blue), url(https://attacker.example/pixel.png)",
    "@import url(https://attacker.example/x.css)",
]
_APPROVAL_EVENT_TYPES = {
    EventType.APPROVAL_REQUIRED,
    EventType.APPROVAL_APPROVED,
    EventType.APPROVAL_DENIED,
    EventType.APPROVAL_TIMEOUT,
}


@dataclass(frozen=True)
class Tenant:
    name: str
    user_id: str
    main_agent_id: str

    def runtime(self, conversation_id: str, *, interactive: bool = True) -> ToolRuntimeContext:
        return build_tool_runtime_context(
            call_id=RealTestDataFactory.create_unique_id("edit-settings-call"),
            message_id=RealTestDataFactory.create_unique_id("edit-settings-message"),
            tenant_id=self.name,
            user_id=self.user_id,
            agent_id=self.main_agent_id,
            conversation_id=conversation_id,
            request_context=RuntimeContext(
                memory_enabled=True, interactive_client=interactive, budget_context=tenant_budget_context(self.name)
            ),
        )

    def bind(self, *, is_tenant_admin: bool = False, background_job: bool = False) -> None:
        set_full_context_fixture(
            bearer_token=None,
            tenant_id=self.name,
            user_id=self.user_id,
            agent_id=self.main_agent_id,
            is_tenant_admin=is_tenant_admin,
            auth_principal=(
                build_internal_proxy_principal(tenant_id=self.name, user_id=self.user_id) if background_job else None
            ),
        )

    async def run(
        self,
        arguments: dict[str, Any],
        runtime: ToolRuntimeContext,
        *,
        is_tenant_admin: bool = False,
        background_job: bool = False,
        approval: ApprovalStatus | None = None,
        while_waiting: Callable[[], Awaitable[None]] | None = None,
    ) -> list[Event]:
        """Run edit_settings through ``Tool.run``; ``approval`` plays the user deciding the approval card."""
        async with tenant_context(self.name):
            self.bind(is_tenant_admin=is_tenant_admin, background_job=background_job)
            try:
                events: list[Event] = []
                async for event in edit_settings.get().run(arguments, runtime=runtime):
                    events.append(event)
                    if event.type == EventType.APPROVAL_REQUIRED:
                        assert approval is not None, "edit_settings asked for approval; pass approval="
                        if while_waiting is not None:
                            await while_waiting()
                        outcome = await get_approval_manager().respond_to_approval(
                            request_id=event.content["id"], status=approval, approver_id=self.user_id
                        )
                        assert outcome == ApprovalDecisionOutcome.APPLIED
                return events
            finally:
                clear_context()

    async def create_conversation(self) -> str:
        async with tenant_context(self.name):
            set_full_context_fixture(bearer_token=None, tenant_id=self.name, user_id=self.user_id)
            try:
                conversation = await ConversationService.create_conversation(
                    owner_user_id=self.user_id, agent_id=self.main_agent_id, title="Edit settings"
                )
                return conversation.id
            finally:
                clear_context()

    async def stored_settings(self) -> dict[str, Any]:
        async with tenant_context(self.name):
            return await (await get_settings_service()).get_settings(self.user_id)

    async def agent_verbosity(self) -> str | None:
        async with tenant_context(self.name):
            agent = await AgentDefinitionStore(await get_database()).get_agent(self.main_agent_id)
        assert agent is not None
        return agent.verbosity


def _approval_events(events: list[Event]) -> list[EventType]:
    return [event.type for event in events if event.type in _APPROVAL_EVENT_TYPES]


def _result(events: list[Event]) -> Any:
    errors = [safe_json_serialize(event.content) for event in events if event.type == EventType.ERROR]
    assert errors == []
    [end] = [event for event in events if event.type == EventType.END]
    result = safe_json_serialize(end.content)
    return result["result"] if isinstance(result, dict) and "result" in result else result


def _error(events: list[Event]) -> dict[str, Any]:
    assert [event for event in events if event.type == EventType.END] == []
    [error] = [event.content for event in events if event.type == EventType.ERROR]
    return safe_json_serialize(error)


@pytest_asyncio.fixture(loop_scope="module")
async def edit_settings_tenant() -> AsyncIterator[Tenant]:
    """A disposable tenant database for one test: provisioned, migrated, bootstrapped, then dropped."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("edit_settings integration tests require DATABASE_URL for a disposable tenant database")
    provisioner = TenantProvisioner()
    name = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    await clone_migrated_tenant(name)
    try:
        async with tenant_context(name):
            db = await get_database()
            await bootstrap_tenant(db)
            main_agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
            assert main_agent is not None
        yield Tenant(
            name=name,
            user_id=canonical_test_user_id(RealTestDataFactory.create_unique_id("edit-settings-user")),
            main_agent_id=main_agent.id,
        )
    finally:
        clear_context()
        entry = _tenant_database_registry.detach_for_testing(name)
        if entry is not None:
            await entry.close()
        await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


async def test_non_admin_agent_edit_fails_without_an_approval_request(edit_settings_tenant: Tenant) -> None:
    """Fails when the admin check runs only after the user has been asked to approve."""
    conversation_id = await edit_settings_tenant.create_conversation()
    before = await edit_settings_tenant.agent_verbosity()

    events = await edit_settings_tenant.run(
        {"scope": "agent", "changes": [{"path": "response.verbosity", "value": "low"}]},
        edit_settings_tenant.runtime(conversation_id),
        is_tenant_admin=False,
    )

    assert _approval_events(events) == []
    error = _error(events)
    assert error["error_type"] == "PERMISSION_DENIED"
    assert error["retryable"] is False
    assert await edit_settings_tenant.agent_verbosity() == before


async def test_unknown_target_agent_fails_without_an_approval_request(edit_settings_tenant: Tenant) -> None:
    """Fails when the target-agent check runs only after approval."""
    conversation_id = await edit_settings_tenant.create_conversation()

    events = await edit_settings_tenant.run(
        {
            "scope": "agent",
            "agent_id": str(uuid.uuid4()),
            "changes": [{"path": "response.verbosity", "value": "low"}],
        },
        edit_settings_tenant.runtime(conversation_id),
        is_tenant_admin=True,
    )

    assert _approval_events(events) == []
    error = _error(events)
    assert error["error_type"] == "AGENT_NOT_FOUND"
    assert error["retryable"] is False


async def test_invalid_value_fails_without_an_approval_request(edit_settings_tenant: Tenant) -> None:
    """Fails when an out-of-range value reaches the approval card."""
    conversation_id = await edit_settings_tenant.create_conversation()

    events = await edit_settings_tenant.run(
        {"scope": "user", "changes": [{"path": "autocomplete.triggerThreshold", "value": -5}]},
        edit_settings_tenant.runtime(conversation_id),
    )

    assert _approval_events(events) == []
    error = _error(events)
    assert error["retryable"] is False
    assert "triggerThreshold" in error["error_message"]
    assert (await edit_settings_tenant.stored_settings())["autocomplete"]["triggerThreshold"] != -5


async def test_admin_agent_edit_succeeds_after_approval_and_persists(edit_settings_tenant: Tenant) -> None:
    """Fails when a checked, approved agent change does not reach the stored agent."""
    conversation_id = await edit_settings_tenant.create_conversation()
    assert await edit_settings_tenant.agent_verbosity() != "low"

    events = await edit_settings_tenant.run(
        {"scope": "agent", "changes": [{"path": "response.verbosity", "value": "low"}]},
        edit_settings_tenant.runtime(conversation_id),
        is_tenant_admin=True,
        approval=ApprovalStatus.APPROVED,
    )

    assert _approval_events(events) == [EventType.APPROVAL_REQUIRED, EventType.APPROVAL_APPROVED]
    result = _result(events)
    assert result["scope"] == "agent"
    assert result["agent_id"] == edit_settings_tenant.main_agent_id
    assert result["values"] == [{"path": "response.verbosity", "value": "low"}]
    assert await edit_settings_tenant.agent_verbosity() == "low"


async def test_permission_revoked_while_waiting_is_rechecked_at_execution(edit_settings_tenant: Tenant) -> None:
    """Fails when the approved call trusts the pre-approval check instead of re-checking at execution."""
    conversation_id = await edit_settings_tenant.create_conversation()
    before = await edit_settings_tenant.agent_verbosity()
    assert before != "low"

    async def revoke_admin() -> None:
        edit_settings_tenant.bind(is_tenant_admin=False)

    events = await edit_settings_tenant.run(
        {"scope": "agent", "changes": [{"path": "response.verbosity", "value": "low"}]},
        edit_settings_tenant.runtime(conversation_id),
        is_tenant_admin=True,
        approval=ApprovalStatus.APPROVED,
        while_waiting=revoke_admin,
    )

    assert _approval_events(events) == [EventType.APPROVAL_REQUIRED, EventType.APPROVAL_APPROVED]
    assert _error(events)["error_type"] == "PERMISSION_DENIED"
    assert await edit_settings_tenant.agent_verbosity() == before


async def test_headless_call_fails_fast_without_an_approval_request(edit_settings_tenant: Tenant) -> None:
    """Fails when a run nobody can approve registers an approval and waits for it."""
    conversation_id = await edit_settings_tenant.create_conversation()

    started = time.monotonic()
    events = await edit_settings_tenant.run(
        {"scope": "user", "changes": [{"path": "personalization.role", "value": "Headless"}]},
        edit_settings_tenant.runtime(conversation_id, interactive=False),
    )
    elapsed = time.monotonic() - started

    assert elapsed < 5.0
    assert _approval_events(events) == []
    error = _error(events)
    assert error["error_type"] == "APPROVAL_REQUIRES_INTERACTIVE_USER"
    assert error["retryable"] is False
    async with tenant_context(edit_settings_tenant.name):
        assert await get_approval_manager().get_pending_approvals(approver_id=edit_settings_tenant.user_id) == []
    assert (await edit_settings_tenant.stored_settings())["personalization"]["role"] != "Headless"


async def test_background_job_for_a_delegated_user_still_requests_approval(edit_settings_tenant: Tenant) -> None:
    """Fails when the headless fail-fast also cuts off background jobs whose approvals reach their user."""
    conversation_id = await edit_settings_tenant.create_conversation()

    events = await edit_settings_tenant.run(
        {"scope": "user", "changes": [{"path": "personalization.role", "value": "Background"}]},
        edit_settings_tenant.runtime(conversation_id, interactive=False),
        background_job=True,
        approval=ApprovalStatus.DENIED,
    )

    assert _approval_events(events) == [EventType.APPROVAL_REQUIRED, EventType.APPROVAL_DENIED]
    assert (await edit_settings_tenant.stored_settings())["personalization"]["role"] != "Background"


async def test_remote_background_is_rejected_before_approval(edit_settings_tenant: Tenant) -> None:
    """Fails when edit_settings accepts a chat background that would load remote content."""
    for background in _REMOTE_BACKGROUNDS:
        conversation_id = await edit_settings_tenant.create_conversation()

        events = await edit_settings_tenant.run(
            {"scope": "user", "changes": [{"path": "appearance.chatBackgroundCss", "value": background}]},
            edit_settings_tenant.runtime(conversation_id),
        )

        assert _approval_events(events) == [], background
        assert "chatBackgroundCss must be a CSS colour" in _error(events)["error_message"], background
        assert (await edit_settings_tenant.stored_settings())["appearance"]["chatBackgroundCss"] == "", background


async def test_gradient_background_is_applied_after_approval(edit_settings_tenant: Tenant) -> None:
    """Fails when the background allowlist rejects a colour-only gradient."""
    conversation_id = await edit_settings_tenant.create_conversation()

    events = await edit_settings_tenant.run(
        {"scope": "user", "changes": [{"path": "appearance.chatBackgroundCss", "value": _GRADIENT}]},
        edit_settings_tenant.runtime(conversation_id),
        approval=ApprovalStatus.APPROVED,
    )

    assert _result(events)["values"] == [{"path": "appearance.chatBackgroundCss", "value": _GRADIENT}]
    assert (await edit_settings_tenant.stored_settings())["appearance"]["chatBackgroundCss"] == _GRADIENT


async def test_settings_patch_applies_the_same_background_allowlist(edit_settings_tenant: Tenant) -> None:
    """Fails when the HTTP settings PATCH stores a background that edit_settings would reject."""
    principal = authenticated_principal_fixture(
        user_id=edit_settings_tenant.user_id, tenant_name=edit_settings_tenant.name
    )
    app = FastAPI()
    app.include_router(settings_endpoint.router)
    app.dependency_overrides[get_current_user] = lambda: principal

    async with (
        tenant_context(edit_settings_tenant.name),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client,
    ):
        for background in _REMOTE_BACKGROUNDS:
            rejected = await client.patch(
                "/settings", json={"settings": {"appearance": {"chatBackgroundCss": background}}}
            )
            assert rejected.status_code == 422, (background, rejected.text)
            assert "chatBackgroundCss must be a CSS colour" in rejected.text
        accepted = await client.patch("/settings", json={"settings": {"appearance": {"chatBackgroundCss": _GRADIENT}}})
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["settings"]["appearance"]["chatBackgroundCss"] == _GRADIENT

    assert (await edit_settings_tenant.stored_settings())["appearance"]["chatBackgroundCss"] == _GRADIENT


@pytest.mark.parametrize("change_while_waiting", [False, True])
async def test_resource_approval_names_scope_changes_and_refuses_stale_replacement(
    edit_settings_tenant: Tenant, change_while_waiting
):
    from agentflow_core.artifacts.artifact_service import ArtifactService
    from agentflow_core.database.migration_models import SkillModel

    skill_a, skill_b, skill_c = [str(uuid.uuid4()) for _ in range(3)]
    async with tenant_context(edit_settings_tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    SkillModel(
                        id=uuid.UUID(ident), name=name, description="Approval scope fixture", body="Use evidence."
                    )
                    for ident, name in [
                        (skill_a, "original-procedure"),
                        (skill_b, "new-procedure"),
                        (skill_c, "concurrent-procedure"),
                    ]
                ]
            )
            await session.commit()
        await AgentCatalogStore(db).assign_skill(edit_settings_tenant.main_agent_id, skill_a)
        initial = await AgentAssignmentStore(db).get_skills(edit_settings_tenant.main_agent_id)

    async def concurrent_change():
        db = await get_database()
        await AgentCatalogStore(db).assign_skill(edit_settings_tenant.main_agent_id, skill_c)

    conversation_id = await edit_settings_tenant.create_conversation()
    requested = [ident for ident in initial if ident != skill_a] + [skill_b]
    events = await edit_settings_tenant.run(
        {"scope": "agent", "changes": [{"path": "resources.skillIds", "value": requested}]},
        edit_settings_tenant.runtime(conversation_id),
        is_tenant_admin=True,
        approval=ApprovalStatus.APPROVED,
        while_waiting=concurrent_change if change_while_waiting else None,
    )
    assert EventType.APPROVAL_REQUIRED in _approval_events(events), [
        (event.type, safe_json_serialize(event.content)) for event in events
    ]
    required = next(event for event in events if event.type == EventType.APPROVAL_REQUIRED)
    assert required.content["approval_preview"]["changes"] == [
        {
            "path": "resources.skillIds",
            "added": [{"id": skill_b, "name": "new-procedure"}],
            "removed": [{"id": skill_a, "name": "original-procedure"}],
            "before_count": len(initial),
            "after_count": len(requested),
        }
    ]
    async with tenant_context(edit_settings_tenant.name):
        approval = await ArtifactService.get_approval_request(required.content["id"])
        assert approval.server_evidence.value["resources"] == {"resources.skillIds": sorted(initial)}
        actual = set(await AgentAssignmentStore(await get_database()).get_skills(edit_settings_tenant.main_agent_id))
    if change_while_waiting:
        assert _error(events)["error_type"] == "APPROVAL_SCOPE_CHANGED"
        assert actual == set(initial) | {skill_c}
    else:
        _result(events)
        assert actual == set(requested)


async def test_an_edit_under_an_evaluated_setup_saves_only_the_edit(edit_settings_tenant: Tenant) -> None:
    """An agent running with a proposed setup edits its saved assignments, not the proposed ones."""
    from agentflow_core.app.candidate_setup import resolve_candidate_setup
    from agentflow_core.database.migration_models import SkillModel
    from agentflow_core.database.proposed_assignments import proposed_setup_scope
    from agentflow_core.models.candidate_config_overrides import ResourceChange, ResourceChanges, SkillChange
    from agentflow_core.tools.tool_service import ToolService

    saved_skill, proposed_skill, edited_skill = [str(uuid.uuid4()) for _ in range(3)]
    tenant = edit_settings_tenant
    async with tenant_context(tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    SkillModel(id=uuid.UUID(ident), name=name, description="Setup fixture", body="Use evidence.")
                    for ident, name in [
                        (saved_skill, "saved-procedure"),
                        (proposed_skill, "proposed-procedure"),
                        (edited_skill, "edited-procedure"),
                    ]
                ]
            )
            await session.commit()
        await AgentCatalogStore(db).assign_skill(tenant.main_agent_id, saved_skill)
        skills, tools = (
            await AgentAssignmentStore(db).get_skills(tenant.main_agent_id),
            await _saved_tool_rows(tenant.main_agent_id),
        )
        (calculator,) = [str(tool.id) for tool in await ToolService.list_tools_by_names(["calculator"])]
        assert calculator not in str(tools)
        admin = authenticated_principal_fixture(
            user_id=tenant.user_id, tenant_name=tenant.name, token_scopes=("agentflow:admin",)
        )
        resolved = await resolve_candidate_setup(
            ResourceChanges(tools=ResourceChange(add=[calculator]), skills=SkillChange(add=[proposed_skill])),
            [],
            [],
            db=db,
            agent_id=tenant.main_agent_id,
            principal=admin,
            location="candidates.1.overrides",
            saved_on="source",
        )
        assert resolved is not None
        setup = resolved.recorded
        assert setup.proposed is not None
        with proposed_setup_scope(setup.proposed):
            assert {proposed_skill, saved_skill} <= set(await AgentAssignmentStore(db).get_skills(tenant.main_agent_id))

    conversation_id = await tenant.create_conversation()
    requested = [*skills, edited_skill]
    with proposed_setup_scope(setup.proposed):
        events = await tenant.run(
            {"scope": "agent", "changes": [{"path": "resources.skillIds", "value": requested}]},
            tenant.runtime(conversation_id),
            is_tenant_admin=True,
            approval=ApprovalStatus.APPROVED,
        )
    _result(events)
    required = next(event for event in events if event.type == EventType.APPROVAL_REQUIRED)
    assert required.content["approval_preview"]["changes"] == [
        {
            "path": "resources.skillIds",
            "added": [{"id": edited_skill, "name": "edited-procedure"}],
            "removed": [],
            "before_count": len(skills),
            "after_count": len(requested),
        }
    ]
    async with tenant_context(tenant.name):
        db = await get_database()
        assert set(await AgentAssignmentStore(db).get_skills(tenant.main_agent_id)) == set(requested)
        assert await _saved_tool_rows(tenant.main_agent_id) == tools


async def _saved_tool_rows(agent_id: str) -> list[str]:
    import sqlalchemy as sa

    async with (await get_database()).async_session_factory() as session:
        rows = await session.execute(
            sa.text(
                "SELECT (to_jsonb(a) - 'updated_at')::text FROM agent_tools a WHERE agent_id = :agent ORDER BY tool_id"
            ),
            {"agent": agent_id},
        )
        return list(rows.scalars())


async def test_an_edit_cannot_put_another_creators_private_tool_on_the_agent(edit_settings_tenant: Tenant) -> None:
    """Fails when the approved edit saves, or fails with anything but a refusal naming the tool, for a private tool
    whose creator did not create the agent."""
    from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
    from agentflow_core.tools.tool_service import ToolService

    async with tenant_context(edit_settings_tenant.name):
        private = await ToolService.create_tool(
            is_public=False,
            user_id=canonical_test_user_id("auth0|edit-settings-tool-owner"),
            name=f"private_edit_{uuid.uuid4().hex[:10]}",
            description="Private to its creator",
            function_code="export function run() { return 0; }",
            auth="service",
            sandbox_mode="sugarbun",
            export_name="run",
            param_names=[],
            args_schema={"type": "object", "properties": {}, "additionalProperties": False},
        )
        before = await _saved_tool_rows(edit_settings_tenant.main_agent_id)
        db = await get_database()
        assignments = await get_active_agent_tool_assignments(db, [edit_settings_tenant.main_agent_id])
        assigned = list(assignments[edit_settings_tenant.main_agent_id].tool_ids)
    conversation_id = await edit_settings_tenant.create_conversation()

    events = await edit_settings_tenant.run(
        {"scope": "agent", "changes": [{"path": "resources.toolIds", "value": [*assigned, private.id]}]},
        edit_settings_tenant.runtime(conversation_id),
        is_tenant_admin=True,
        approval=ApprovalStatus.APPROVED,
    )

    error = _error(events)
    assert error["error_type"] == "TOOL_PRIVATE_TO_CREATOR"
    assert private.id in error["error_message"]
    async with tenant_context(edit_settings_tenant.name):
        assert await _saved_tool_rows(edit_settings_tenant.main_agent_id) == before
