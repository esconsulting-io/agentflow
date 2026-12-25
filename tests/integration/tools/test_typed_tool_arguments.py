"""Integration contract: ``Tool.run`` calls tool functions with their declared argument types.

The model's arguments arrive as JSON. ``Tool.run`` validates them against the schema generated from the tool's
signature, keeps the plain-data record for approval, logging and persistence, and calls the function with the
validated values in their declared types (models, lists of models). Every case runs through ``Tool.run`` with an
explicit ``ToolRuntimeContext`` on its own freshly provisioned, migrated and bootstrapped tenant database, with the
production settings, goal, plan and approval code. The approval decision goes through the process ``ApprovalManager``,
exactly as the approval endpoint does.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import os
from typing import Any
import uuid

import pytest
import pytest_asyncio

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.bundled.tools.goals.lifecycle import (
    checkpoint_goal,
    complete_goal,
    start_goal,
    update_goal_criteria,
)
from agentflow_core.bundled.tools.goals.primitives import wait_for_any
from agentflow_core.bundled.tools.internal.planning import planning
from agentflow_core.bundled.tools.internal.update_artifact import update_artifact
from agentflow_core.bundled.tools.settings.edit_settings import edit_settings
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals import feature_policy
from agentflow_core.models.approval_models import ApprovalDecisionOutcome, ApprovalStatus
from agentflow_core.models.executable import Event, EventType
from agentflow_core.settings.settings_service import get_settings_service
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.serialization import safe_json_serialize
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.session_database import clone_migrated_tenant
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_TENANT_PREFIX = "processing-test-typed-args-"


@dataclass(frozen=True)
class Tenant:
    name: str
    user_id: str
    main_agent_id: str

    def runtime(
        self,
        conversation_id: str,
        *,
        goal_mode: bool = False,
        cancellation_token: asyncio.Event | None = None,
    ) -> ToolRuntimeContext:
        return build_tool_runtime_context(
            call_id=RealTestDataFactory.create_unique_id("typed-args-call"),
            message_id=RealTestDataFactory.create_unique_id("typed-args-message"),
            tenant_id=self.name,
            user_id=self.user_id,
            agent_id=self.main_agent_id,
            conversation_id=conversation_id,
            cancellation_token=cancellation_token,
            request_context=RuntimeContext(
                memory_enabled=True,
                goal_mode_active=goal_mode,
                budget_context=tenant_budget_context(self.name),
                interactive_client=True,
            ),
        )

    async def run(
        self,
        tool: Tool,
        arguments: dict[str, Any],
        runtime: ToolRuntimeContext,
        *,
        approval: ApprovalStatus | None = None,
    ) -> list[Event]:
        """Run ``tool`` through ``Tool.run``; ``approval`` plays the user deciding an approval-gated call."""
        async with tenant_context(self.name):
            set_full_context_fixture(
                bearer_token=None, tenant_id=self.name, user_id=self.user_id, agent_id=self.main_agent_id
            )
            try:
                events: list[Event] = []
                async for event in tool.run(arguments, runtime=runtime):
                    events.append(event)
                    if event.type == EventType.APPROVAL_REQUIRED:
                        assert approval is not None, f"{tool.name} asked for approval; pass approval="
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
                    owner_user_id=self.user_id, agent_id=self.main_agent_id, title="Typed tool arguments"
                )
                return conversation.id
            finally:
                clear_context()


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
async def typed_arguments_tenant(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Tenant]:
    """A disposable tenant database for one test: provisioned, migrated, bootstrapped, then dropped."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("typed tool argument integration tests require DATABASE_URL for a disposable tenant database")
    provisioner = TenantProvisioner()
    name = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    await clone_migrated_tenant(name)
    monkeypatch.setattr(feature_policy, "GOAL_FEATURE_TENANT_ALLOWLIST", frozenset({name}))
    try:
        async with tenant_context(name):
            db = await get_database()
            await bootstrap_tenant(db)
            main_agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
            assert main_agent is not None
        yield Tenant(
            name=name,
            user_id=canonical_test_user_id(RealTestDataFactory.create_unique_id("typed-args-user")),
            main_agent_id=main_agent.id,
        )
    finally:
        clear_context()
        entry = _tenant_database_registry.detach_for_testing(name)
        if entry is not None:
            await entry.close()
        await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


async def test_approved_edit_settings_applies_the_change_set(typed_arguments_tenant: Tenant) -> None:
    """Fails when edit_settings receives its ``changes`` as plain dicts and the approved write never happens."""
    conversation_id = await typed_arguments_tenant.create_conversation()

    events = await typed_arguments_tenant.run(
        edit_settings.get(),
        {
            "scope": "user",
            "changes": [
                {"path": "personalization.nickname", "value": "Uma"},
                {"path": "appearance.chatBackgroundCss", "value": "#0b1f3a"},
            ],
        },
        typed_arguments_tenant.runtime(conversation_id),
        approval=ApprovalStatus.APPROVED,
    )

    assert [event.type for event in events if event.type.name.startswith("APPROVAL")] == [
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_APPROVED,
    ]
    assert _result(events)["values"] == [
        {"path": "personalization.nickname", "value": "Uma"},
        {"path": "appearance.chatBackgroundCss", "value": "#0b1f3a"},
    ]
    async with tenant_context(typed_arguments_tenant.name):
        stored = await (await get_settings_service()).get_settings(typed_arguments_tenant.user_id)
    assert stored["personalization"]["nickname"] == "Uma"
    assert stored["appearance"]["chatBackgroundCss"] == "#0b1f3a"


async def test_goal_tools_receive_their_criterion_and_evidence_models(typed_arguments_tenant: Tenant) -> None:
    """Fails when update_goal_criteria, wait_for_any, checkpoint_goal or complete_goal receive dicts."""
    conversation_id = await typed_arguments_tenant.create_conversation()
    started = _result(
        await typed_arguments_tenant.run(
            start_goal.get(),
            {"objective": "Confirm the ACME renewal terms.", "criteria": ["Renewal date confirmed"]},
            typed_arguments_tenant.runtime(conversation_id),
        )
    )
    goal_id = started["goal_id"]
    async with tenant_context(typed_arguments_tenant.name):
        snapshot = await GoalService.get_goal(goal_id)
    assert snapshot is not None
    [criterion] = snapshot.criteria

    updated = _result(
        await typed_arguments_tenant.run(
            update_goal_criteria.get(),
            {
                "summary": "Renewal date work started and pricing is now tracked.",
                "added_criteria": ["Pricing confirmed"],
                "updates": [
                    {"criterion_id": criterion.id, "status": "in_progress", "note": "Asked the account owner."}
                ],
            },
            typed_arguments_tenant.runtime(conversation_id, goal_mode=True),
        )
    )
    assert updated["criteria_count"] == 2
    async with tenant_context(typed_arguments_tenant.name):
        snapshot = await GoalService.get_goal(goal_id)
    assert snapshot is not None
    [pricing] = [item for item in snapshot.criteria if item.title == "Pricing confirmed"]

    waiting = _result(
        await typed_arguments_tenant.run(
            wait_for_any.get(),
            {
                "purpose": "Wait for the account owner to reply, or check back tomorrow.",
                "branches": [
                    {"id": "quick_check", "wait_type": "timer", "duration_value": 2, "duration_unit": "hours"},
                    {"id": "tomorrow", "wait_type": "timer", "duration_value": 1, "duration_unit": "days"},
                ],
            },
            typed_arguments_tenant.runtime(conversation_id, goal_mode=True),
        )
    )
    assert waiting["status"] == "waiting"
    async with tenant_context(typed_arguments_tenant.name):
        [continuation] = await GoalService.list_continuations(goal_id)
    branches = continuation.extra_metadata["waitSignature"]["config"]["branches"]
    assert [branch["id"] for branch in branches] == ["quick_check", "tomorrow"]

    checkpointed = _result(
        await typed_arguments_tenant.run(
            checkpoint_goal.get(),
            {
                "outcome": "block",
                "summary": "Blocked until the account owner replies.",
                "status_message": "Waiting on the account owner to confirm the renewal date.",
                "criterion_updates": [
                    {
                        "criterion_id": criterion.id,
                        "status": "in_progress",
                        "evidence": [
                            {
                                "source_type": "tool_result",
                                "source_id": "call_crm_lookup",
                                "summary": "CRM shows the renewal date is unconfirmed.",
                            }
                        ],
                    }
                ],
                "evidence": [
                    {"source_type": "tool_result", "source_id": "call_crm_lookup", "summary": "Owner not replied."}
                ],
            },
            typed_arguments_tenant.runtime(conversation_id, goal_mode=True),
        )
    )
    assert checkpointed["outcome"] == "block"

    completed = _result(
        await typed_arguments_tenant.run(
            complete_goal.get(),
            {
                "summary": "Renewal terms confirmed by the account owner.",
                "evidence": [
                    {
                        "source_type": "user_confirmation",
                        "source_id": "msg_owner_reply",
                        "summary": "Owner confirmed renewal on 2027-03-01 at list price.",
                    }
                ],
                "criterion_updates": [
                    {
                        "criterion_id": criterion.id,
                        "status": "satisfied",
                        "evidence": [
                            {
                                "source_type": "user_confirmation",
                                "source_id": "msg_owner_reply",
                                "summary": "Owner confirmed the renewal date.",
                            }
                        ],
                    },
                    {"criterion_id": pricing.id, "status": "skipped", "note": "Pricing is unchanged at list."},
                ],
            },
            typed_arguments_tenant.runtime(conversation_id, goal_mode=True),
        )
    )
    assert completed["status"] == "completed"
    async with tenant_context(typed_arguments_tenant.name):
        final = await GoalService.get_goal(goal_id)
    assert final is not None
    assert {item.title: item.status for item in final.criteria} == {
        "Renewal date confirmed": "satisfied",
        "Pricing confirmed": "skipped",
    }
    assert [evidence.source_id for evidence in final.criteria[0].evidence] == ["call_crm_lookup", "msg_owner_reply"]


async def test_plan_is_updated_through_ordinary_artifact_edits(typed_arguments_tenant: Tenant) -> None:
    """A plan edit must preserve its artifact identity, step IDs and server version."""
    conversation_id = await typed_arguments_tenant.create_conversation()
    created = _result(
        await typed_arguments_tenant.run(
            planning.get(),
            {"title": "Onboard ACME", "steps": ["Pull ACME's ARR", "Compute the health score"]},
            typed_arguments_tenant.runtime(conversation_id),
        )
    )
    [artifact_id] = created["artifact_ids"]

    _result(
        await typed_arguments_tenant.run(
            update_artifact.get(),
            {
                "artifact_id": artifact_id,
                "expected_content_hash": created["content_hash"],
                "patch": {
                    "format": "json_patch",
                    "operations": [
                        {"op": "replace", "path": "/steps/0/status", "value": "completed"},
                        {"op": "replace", "path": "/steps/1/status", "value": "in_progress"},
                        {
                            "op": "add",
                            "path": "/steps/-",
                            "value": {
                                "id": "step_3",
                                "content": "Share the score with the CSM",
                                "status": "pending",
                                "order": 2,
                            },
                        },
                    ],
                },
            },
            typed_arguments_tenant.runtime(conversation_id),
        )
    )

    async with tenant_context(typed_arguments_tenant.name):
        artifact = await ArtifactService.get_artifact(artifact_id)
    assert artifact is not None
    assert artifact.content["version"] == 2
    assert [step["id"] for step in artifact.content["steps"]] == ["step_1", "step_2", "step_3"]
    assert [(step["content"], step["status"]) for step in artifact.content["steps"]] == [
        ("Pull ACME's ARR", "completed"),
        ("Compute the health score", "in_progress"),
        ("Share the score with the CSM", "pending"),
    ]


async def _lookup_record(record_id: str, *, runtime: ToolRuntimeContext) -> dict[str, Any]:
    """Look up one CRM record by exact ID."""
    raise LookupError(f"record {record_id} vanished while {runtime.execution.call_id} was reading it")


async def test_a_failing_tool_surfaces_its_own_error(typed_arguments_tenant: Tenant) -> None:
    """Fails when the failure handler serialises the injected runtime and replaces the tool's error."""
    conversation_id = await typed_arguments_tenant.create_conversation()
    lookup_record = Tool(
        name="typed_args_lookup_record",
        description="Look up one CRM record by exact ID.",
        func=_lookup_record,
        auth="internal",
        supports_async=False,
    )
    runtime = typed_arguments_tenant.runtime(conversation_id, cancellation_token=asyncio.Event())

    error = _error(await typed_arguments_tenant.run(lookup_record, {"record_id": "rec_42"}, runtime))

    assert "record rec_42 vanished" in error["error_message"]
    assert error["retryable"] is False
