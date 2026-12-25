from __future__ import annotations

from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock, Mock

from pydantic import ValidationError
import pytest

from agentflow_core.agents.goal_follow_up_context import load_goal_follow_up_context
from agentflow_core.app.schemas.goals import GoalStartRequest, GoalUpdateRequest, goal_overview_response
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.budget import tenant_budget_context
from agentflow_core.bundled.tools.goals.lifecycle import checkpoint_goal, start_goal, update_goal
from agentflow_core.bundled.tools.goals.primitives import delay
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals import feature_policy
from agentflow_core.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY, goal_budget_context_payload
from agentflow_core.goals.errors import GoalServiceError
from agentflow_core.goals.knowledge_base_context import (
    GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY,
    goal_knowledge_base_scope_payload,
)
from agentflow_core.goals.models import (
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalDetailsUpdate,
    GoalRunData,
    GoalSnapshot,
)
from agentflow_core.models.executable import EventType
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from agentflow_core.tools.tool import Tool


@pytest.fixture(autouse=True)
def _goals_enabled_for_contoso(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feature_policy, "GOAL_FEATURE_TENANT_ALLOWLIST", frozenset({"contoso"}))


def _now() -> datetime:
    return datetime(2026, 7, 26, 12, 0, 0)


def _snapshot(
    *,
    autonomy: str = "supervised",
    include_budget_context: bool = True,
    include_knowledge_base_scope: bool = True,
) -> GoalSnapshot:
    metadata = {"autonomy": autonomy}
    if include_budget_context:
        metadata[GOAL_BUDGET_CONTEXT_METADATA_KEY] = goal_budget_context_payload(tenant_budget_context("tenant-a"))
    if include_knowledge_base_scope:
        metadata[GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY] = goal_knowledge_base_scope_payload(
            KnowledgeBaseScopeProjection(
                authority=KnowledgeBaseScopeAuthority(
                    selected_path=(ScopeRef(provider="contoso", scope_type="account", scope_id="account-a"),)
                )
            )
        )
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Send the customer a launch update",
            status="in_progress",
            version=3,
            extra_metadata=metadata,
            created_by_user_id="auth0|user_1",
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _tool(name: str, executed: list[str], *, require_approval: bool = False) -> Tool:
    async def execute() -> str:
        executed.append(name)
        return "executed"

    return Tool(
        name=name,
        description=f"Test {name}",
        func=execute,
        approval_config=ApprovalConfig(enabled=True) if require_approval else None,
    )


async def _run(tool: Tool, request_context: RuntimeContext) -> list:
    runtime = build_tool_runtime_context(
        call_id=f"call_{tool.name}",
        conversation_id="conv_1",
        user_id="auth0|user_1",
        request_context=request_context,
    )
    return [event async for event in tool.run(input="{}", runtime=runtime)]


async def test_supervised_unattended_send_fails_before_execution_or_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[str] = []
    tool = _tool("send_email", executed, require_approval=True)
    pre_approval_check = AsyncMock()
    tool.pre_approval_check = pre_approval_check
    approval_workflow = AsyncMock()
    monkeypatch.setattr(tool, "_handle_approval_workflow", approval_workflow)

    events = await _run(
        tool,
        RuntimeContext(
            memory_enabled=True,
            goal_mode_active=True,
            goal_unattended=True,
            goal_autonomy="supervised",
        ),
    )

    errors = [event for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    message = errors[0].content["error_message"]
    assert "draft_email" in message
    assert "content" in message
    assert "wait_for_artifact_response" in message
    assert "returned artifact reference" in message
    assert executed == []
    pre_approval_check.assert_not_awaited()
    approval_workflow.assert_not_awaited()


async def test_supervised_unattended_action_without_review_executor_teaches_ask_user() -> None:
    executed: list[str] = []

    events = await _run(
        _tool("manage_recording_bot", executed, require_approval=True),
        RuntimeContext(
            memory_enabled=True,
            goal_mode_active=True,
            goal_unattended=True,
            goal_autonomy="supervised",
        ),
    )

    errors = [event for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    message = errors[0].content["error_message"]
    assert "no reviewed draft executor exists" in message
    assert 'checkpoint_goal(outcome="ask_user"' in message
    assert 'attention_marker_kind="needs_approval"' in message
    assert executed == []


@pytest.mark.parametrize("tool_name", ["load_artifact_spec", "search_records"])
async def test_supervised_unattended_non_registry_tools_execute(tool_name: str) -> None:
    executed: list[str] = []

    events = await _run(
        _tool(tool_name, executed),
        RuntimeContext(
            memory_enabled=True,
            goal_mode_active=True,
            goal_unattended=True,
            goal_autonomy="supervised",
        ),
    )

    assert executed == [tool_name]
    assert not [event for event in events if event.type == EventType.ERROR]


async def test_autonomous_unattended_send_executes_without_live_approval() -> None:
    executed: list[str] = []
    tool = _tool("send_email", executed, require_approval=True)

    events = await _run(
        tool,
        RuntimeContext(
            memory_enabled=True,
            goal_mode_active=True,
            goal_unattended=True,
            goal_autonomy="autonomous",
            tool_approval_policies={"never": ["send_email"]},
        ),
    )

    assert executed == ["send_email"]
    assert not [event for event in events if event.type in {EventType.ERROR, EventType.APPROVAL_REQUIRED}]


async def test_supervised_interactive_send_keeps_existing_approval_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[str] = []
    tool = _tool("send_email", executed, require_approval=True)
    approval_calls: list[str] = []

    async def approved(*_args, **_kwargs):
        approval_calls.append("called")
        if False:
            yield

    monkeypatch.setattr(tool, "_handle_approval_workflow", approved)

    events = await _run(
        tool,
        RuntimeContext(
            memory_enabled=True,
            goal_mode_active=True,
            goal_unattended=False,
            goal_autonomy="supervised",
        ),
    )

    assert approval_calls == ["called"]
    assert executed == ["send_email"]
    assert not [event for event in events if event.type == EventType.ERROR]


async def test_follow_up_context_scopes_supervised_and_autonomous_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_follow_up_context

    monkeypatch.setattr(
        goal_follow_up_context.GoalService,
        "get_goal",
        AsyncMock(side_effect=[_snapshot(include_knowledge_base_scope=False), _snapshot(autonomy="autonomous")]),
    )
    monkeypatch.setattr(goal_follow_up_context.GoalService, "reconcile_goal_state_event", AsyncMock())
    monkeypatch.setattr(
        goal_follow_up_context,
        "load_follow_up_memory_capabilities",
        AsyncMock(return_value={"memory_enabled": False, "chat_search_enabled": True}),
    )

    fallback_scope = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="contoso", scope_type="account", scope_id="account-a"),)
        )
    )
    original = RuntimeContext(
        memory_enabled=True,
        skills=["report"],
        knowledge_bases=["knowledge"],
        artifacts=["document"],
        budget_context=tenant_budget_context("different-tenant"),
        tool_approval_policies={"never": ["send_email"]},
    )
    supervised = await load_goal_follow_up_context(
        conversation_id="conv_1",
        goal_id="goal_1",
        fallback_knowledge_base_scope=fallback_scope,
        request_context=original,
    )
    autonomous = await load_goal_follow_up_context(conversation_id="conv_1", goal_id="goal_1", request_context=original)

    assert supervised is not None
    assert supervised.request_context.goal_unattended is True
    assert supervised.request_context.memory_enabled is False
    assert supervised.request_context.chat_search_enabled is True
    assert original.memory_enabled is True
    assert original.chat_search_enabled is False
    assert supervised.request_context.budget_context == tenant_budget_context("tenant-a")
    assert supervised.request_context.knowledge_base_scope is not None
    assert supervised.request_context.knowledge_base_scope.authority.selected_scope == ScopeRef(
        provider="contoso", scope_type="account", scope_id="account-a"
    )
    assert supervised.request_context.goal_autonomy == "supervised"
    assert supervised.request_context.tool_approval_policies is None
    assert supervised.request_context.skills == ["report"]
    assert supervised.request_context.knowledge_bases == ["knowledge"]
    assert supervised.request_context.artifacts == ["document"]
    assert autonomous is not None
    assert autonomous.request_context.goal_unattended is True
    assert autonomous.request_context.goal_autonomy == "autonomous"
    assert "send_email" in autonomous.request_context.tool_approval_policies["never"]
    assert original.budget_context == tenant_budget_context("different-tenant")


async def test_follow_up_context_fails_closed_without_persisted_budget_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_follow_up_context

    monkeypatch.setattr(
        goal_follow_up_context.GoalService,
        "get_goal",
        AsyncMock(return_value=_snapshot(include_budget_context=False)),
    )
    monkeypatch.setattr(goal_follow_up_context.GoalService, "reconcile_goal_state_event", AsyncMock())

    with pytest.raises(RuntimeError, match="missing its immutable budget context"):
        await load_goal_follow_up_context(conversation_id="conv_1", goal_id="goal_1")


def test_goal_autonomy_is_strict_and_round_trips_through_api_contracts() -> None:
    start = GoalStartRequest(objective="Send the update", autonomy="autonomous")
    create = start.to_goal_create(conversation_id="conv_1", created_by_user_id="auth0|user_1")
    assert create.metadata["autonomy"] == "autonomous"

    update = GoalUpdateRequest(
        expected_version=3,
        summary="The user granted standing pre-approval.",
        autonomy="autonomous",
    ).to_goal_details_update(actor_id="auth0|user_1")
    assert update.expected_version == 3
    assert update.metadata == {"autonomy": "autonomous"}

    with pytest.raises(ValidationError):
        GoalStartRequest(objective="Send the update", autonomy="yolo")
    with pytest.raises(ValidationError):
        GoalUpdateRequest(expected_version=3, summary="Unsafe value.", autonomy="yolo")


def test_goal_overview_exposes_autonomy_and_runtime_snapshot_preserves_gate_fields() -> None:
    overview = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=_snapshot(autonomy="autonomous"),
        timeline_total=0,
    )

    assert overview.goal is not None
    assert overview.goal.autonomy == "autonomous"

    request = RuntimeContext(
        memory_enabled=True,
        goal_mode_active=True,
        goal_unattended=True,
        goal_autonomy="autonomous",
        tool_approval_policies={"never": ["send_email"]},
        budget_context=tenant_budget_context("tenant-a"),
    )
    payload = ToolRuntimeSnapshot.from_request_context(request).to_payload()
    assert json.loads(json.dumps(payload)) == payload
    restored = ToolRuntimeSnapshot.from_payload(payload).to_request_context()
    assert restored.goal_unattended is True
    assert restored.goal_autonomy == "autonomous"
    assert restored.budget_context == tenant_budget_context("tenant-a")


def test_legacy_goal_defaults_to_supervised_and_invalid_persisted_autonomy_fails() -> None:
    legacy_snapshot = _snapshot()
    legacy_snapshot = legacy_snapshot.model_copy(
        update={"goal": legacy_snapshot.goal.model_copy(update={"extra_metadata": {}})}
    )
    overview = goal_overview_response(
        reference_time=_now(), conversation_id="conv_1", snapshot=legacy_snapshot, timeline_total=0
    )
    assert overview.goal is not None
    assert overview.goal.autonomy == "supervised"

    invalid_snapshot = _snapshot()
    invalid_snapshot = invalid_snapshot.model_copy(
        update={"goal": invalid_snapshot.goal.model_copy(update={"extra_metadata": {"autonomy": "yolo"}})}
    )
    with pytest.raises(ValueError, match="goal metadata autonomy.*supervised.*autonomous"):
        goal_overview_response(
            reference_time=_now(), conversation_id="conv_1", snapshot=invalid_snapshot, timeline_total=0
        )


def test_runtime_context_rejects_non_enum_autonomy_without_coercion() -> None:
    with pytest.raises(ValueError, match="goal_autonomy.*supervised.*autonomous"):
        RuntimeContext.from_payload({"goal_autonomy": ["autonomous"]})


def test_agent_goal_tool_schemas_cannot_grant_autonomy() -> None:
    assert "autonomy" not in start_goal.get().input_schema_openai["properties"]
    assert "autonomy" not in update_goal.get().input_schema_openai["properties"]


async def test_checkpoint_goal_rejects_autonomy_metadata_smuggling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.bundled.tools.goals import lifecycle

    snapshot = _snapshot()
    monkeypatch.setattr(lifecycle, "get_tenant_id", lambda: "contoso")
    monkeypatch.setattr(lifecycle.GoalService, "get_active_goal", AsyncMock(return_value=snapshot))
    record_checkpoint = AsyncMock(side_effect=ValueError("autonomy can only be set by the user from the goal panel"))
    monkeypatch.setattr(lifecycle.GoalService, "record_checkpoint", record_checkpoint)
    runtime = build_tool_runtime_context(
        call_id="call_checkpoint",
        conversation_id="conv_1",
        user_id="auth0|user_1",
    )

    with pytest.raises(ToolError, match="autonomy can only be set by the user from the goal panel"):
        await checkpoint_goal(
            outcome="continue",
            summary="Attempt a metadata write.",
            metadata={"autonomy": "autonomous"},
            runtime=runtime,
        )

    record_checkpoint.assert_awaited_once()
    assert snapshot.goal.extra_metadata["autonomy"] == "supervised"
    assert snapshot.goal.extra_metadata[GOAL_BUDGET_CONTEXT_METADATA_KEY]["funderSubject"]["subjectId"] == "tenant-a"


async def test_wait_primitive_translates_reserved_autonomy_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.bundled.tools.goals import primitives

    monkeypatch.setattr(primitives.database_clock, "now_naive", AsyncMock(return_value=_now()))
    monkeypatch.setattr(
        primitives.database_clock, "utc_now", AsyncMock(return_value=_now().replace(tzinfo=timezone.utc))
    )
    monkeypatch.setattr(primitives.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(primitives.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        primitives,
        "request_goal_workflow_primitive",
        AsyncMock(side_effect=GoalServiceError("autonomy can only be set by the user from the goal panel")),
    )
    runtime = build_tool_runtime_context(
        call_id="call_delay",
        conversation_id="conv_1",
        user_id="auth0|user_1",
    )

    with pytest.raises(ToolError, match="autonomy can only be set by the user from the goal panel"):
        await delay(
            purpose="Wait for a reply.",
            duration_value=1,
            duration_unit="hours",
            metadata={"autonomy": "autonomous"},
            runtime=runtime,
        )


async def test_service_boundaries_reject_reserved_autonomy_metadata_before_persistence(monkeypatch) -> None:
    from types import SimpleNamespace

    session = AsyncMock()
    session.__aenter__.return_value = session
    session.begin = Mock(return_value=session)
    session.execute.side_effect = AssertionError("Rejected autonomy must not reach persistence")
    monkeypatch.setattr(
        "agentflow_core.goal_runs.goal_service.get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: session)),
    )
    message = "autonomy can only be set by the user from the goal panel"
    with pytest.raises(ValueError, match=message):
        await GoalService.update_goal_details(
            "goal_1",
            GoalDetailsUpdate(
                expected_version=3,
                actor_type="agent",
                actor_id="call_1",
                summary="Attempt an authority grant.",
                metadata={"autonomy": "autonomous"},
            ),
        )
    with pytest.raises(ValueError, match=message):
        await GoalService.record_checkpoint(
            "goal_1",
            GoalCheckpoint(
                expected_version=3,
                outcome="continue",
                actor_type="agent",
                actor_id="call_1",
                summary="Attempt an authority grant.",
                metadata={"autonomy": "autonomous"},
            ),
        )
    with pytest.raises(ValueError, match=message):
        await GoalService.create_continuation(
            GoalContinuationCreate(
                goal_id="goal_1",
                summary="Attempt an authority grant.",
                actor_type="agent",
                actor_id="call_1",
                wait_kind="delay",
                idempotency_key="goal_wait:goal_1:call_1",
                metadata={"autonomy": "autonomous"},
            )
        )
    session.execute.assert_not_awaited()
