from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.endpoints import _artifact_action_helpers as action_helpers, artifacts
from framework.artifacts import follow_up
from framework.budget.providers import tenant_budget_context
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from framework.plugins.contracts import ScopeRef
from framework.services.outbox_handler_names import (
    HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
    HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
)
from tests.fixtures.principals import authenticated_principal_fixture


def _snapshot(status: str = "in_progress", *, extra_metadata: dict | None = None) -> GoalSnapshot:
    now = datetime(2026, 6, 22, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book a meeting with Sam",
            status=status,
            version=3,
            extra_metadata=(
                {"waiting_on_artifact": {"artifact_id": "art_1", "goal_version": 3}}
                if extra_metadata is None
                else extra_metadata
            ),
            created_by_user_id="auth0|user_1",
            created_at=now,
            updated_at=now,
        ),
        criteria=[],
    )


async def test_artifact_action_wakes_active_goal_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    run_goal_progress = AsyncMock()
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),)
        )
    )
    monkeypatch.setattr(follow_up.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(follow_up, "run_goal_progress_follow_up", run_goal_progress)

    await follow_up.trigger_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_sent",
        knowledge_base_scope=projection,
    )

    run_goal_progress.assert_awaited_once()
    snapshot_arg = run_goal_progress.await_args.args[0]
    assert snapshot_arg.goal.id == "goal_1"
    assert run_goal_progress.await_args.kwargs == {
        "reason_key": "artifact_action:ctx_action_art_1_sent",
        "allow_waiting_start": True,
        "fallback_knowledge_base_scope": projection,
    }


async def test_artifact_action_does_not_wake_waiting_goal_without_artifact_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_goal_progress = AsyncMock()
    monkeypatch.setattr(
        follow_up.GoalService,
        "get_active_goal",
        AsyncMock(return_value=_snapshot("waiting", extra_metadata={})),
    )
    monkeypatch.setattr(follow_up, "run_goal_progress_follow_up", run_goal_progress)

    await follow_up.trigger_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_sent",
    )

    run_goal_progress.assert_not_awaited()


async def test_artifact_action_does_not_wake_in_progress_goal_without_artifact_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_goal_progress = AsyncMock()
    monkeypatch.setattr(
        follow_up.GoalService,
        "get_active_goal",
        AsyncMock(return_value=_snapshot("in_progress", extra_metadata={})),
    )
    monkeypatch.setattr(follow_up, "run_goal_progress_follow_up", run_goal_progress)

    await follow_up.trigger_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_sent",
    )

    run_goal_progress.assert_not_awaited()


async def test_artifact_action_does_not_wake_terminal_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    run_goal_progress = AsyncMock()
    monkeypatch.setattr(follow_up.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("completed")))
    monkeypatch.setattr(follow_up, "run_goal_progress_follow_up", run_goal_progress)

    await follow_up.trigger_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_sent",
    )

    run_goal_progress.assert_not_awaited()


async def test_artifact_action_goal_progress_queue_uses_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    enqueue_outbox = AsyncMock(return_value="outbox_1")
    monkeypatch.setattr(action_helpers, "enqueue_outbox", enqueue_outbox)
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),)
        )
    )

    await action_helpers.queue_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_action_part_id="ctx_action_art_1_sent",
        knowledge_base_scope=projection,
        model_policy_overlay=None,
        budget_context=tenant_budget_context("tenant_1"),
    )

    enqueue_outbox.assert_awaited_once_with(
        HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
        {
            "conversation_id": "conv_1",
            "user_id": "auth0|user_1",
            "artifact_action_part_id": "ctx_action_art_1_sent",
            "knowledge_base_scope": projection.to_payload(),
            "model_policy_overlay": None,
            "runtime_scope_snapshot": None,
            "budget_context": tenant_budget_context("tenant_1").model_dump(mode="json", by_alias=True),
        },
    )


async def test_artifact_action_resolves_scope_before_committing_follow_up_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = SimpleNamespace(id="art_1", artifact_type="choice_card", conversation_id="conv_1")
    current_user = SimpleNamespace(user_id="auth0|user_1", runtime_budget_context=tenant_budget_context("tenant_1"))
    effective_config = {"settings": {"model": {"selectedChatAgentId": "agent-scoped"}}}
    scoped_user = authenticated_principal_fixture(
        user_id="auth0|user_1",
        tenant_name="tenant_1",
        runtime_provider="fabrikam",
        runtime_scope_path=({"provider": "fabrikam", "scopeType": "account", "scopeId": "account-a"},),
        runtime_effective_config=effective_config,
        runtime_context={"provider": "fabrikam"},
    )
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),)
        )
    )
    write_action = AsyncMock(return_value=("ctx_action_art_1_choice_selected_evt_1", True))
    bind_scope = AsyncMock(side_effect=[RuntimeError("scope provider unavailable"), None])
    monkeypatch.setattr(artifacts, "_require_artifact", AsyncMock(return_value=artifact))
    monkeypatch.setattr(artifacts.ArtifactService, "is_internal_artifact_type", lambda _artifact_type: False)
    monkeypatch.setattr(artifacts, "require_conversation_access", AsyncMock())
    monkeypatch.setattr(artifacts, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        artifacts, "_lookup_artifact", AsyncMock(return_value=SimpleNamespace(label="Choice", mdx_source=None))
    )
    monkeypatch.setattr(artifacts, "get_event_actions", lambda _artifact_type: frozenset({"choice_selected"}))
    monkeypatch.setattr(artifacts, "get_event_action_triggers_follow_up", lambda *_args: True)
    monkeypatch.setattr(artifacts, "_validate_action_summary", lambda **kwargs: kwargs["summary"])
    monkeypatch.setattr(artifacts, "artifact_review_marker_projection", lambda _spec: None)
    monkeypatch.setattr(artifacts, "_set_request_tool_context", AsyncMock())
    monkeypatch.setattr(artifacts, "get_execution_principal", AsyncMock(return_value=scoped_user))
    monkeypatch.setattr(artifacts, "bind_knowledge_base_scope_authority", bind_scope)
    monkeypatch.setattr(artifacts, "get_knowledge_base_scope", lambda: projection)
    monkeypatch.setattr(artifacts, "write_artifact_action_part", write_action)
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {}})
    body = artifacts.ArtifactActionRequest(
        action_name="choice_selected",
        event_id="evt_1",
        summary={"choice": "A"},
    )

    with pytest.raises(RuntimeError, match="scope provider unavailable"):
        await artifacts.record_artifact_action(request, "art_1", body, current_user, None)
    write_action.assert_not_awaited()

    response = await artifacts.record_artifact_action(request, "art_1", body, current_user, None)

    assert response.follow_up_part_id == "msg_art_art_1_choice_selected_evt_1"
    write_action.assert_awaited_once()
    # The follow-up is queued atomically with the action part and carries the resolved scope.
    assert write_action.await_args.kwargs["outbox_intent"] == (
        HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
        {
            "conversation_id": "conv_1",
            "user_id": scoped_user.user_id,
            "artifact_id": "art_1",
            "artifact_type": "choice_card",
            "label": "Choice",
            "action_name": "choice_selected",
            "event_id": "evt_1",
            "artifact_action_part_id": "ctx_action_art_1_choice_selected_evt_1",
            "summary": {"choice": "A"},
            "seed_part_id": "msg_art_art_1_choice_selected_evt_1",
            "knowledge_base_scope": projection.to_payload(),
            "model_policy_overlay": None,
            "runtime_scope_snapshot": {
                "runtime_provider": "fabrikam",
                "runtime_scope_path": [{"provider": "fabrikam", "scopeType": "account", "scopeId": "account-a"}],
                "runtime_effective_config": effective_config,
                "runtime_context": {"provider": "fabrikam"},
            },
            "budget_context": tenant_budget_context("tenant_1").model_dump(mode="json", by_alias=True),
        },
    )


async def test_artifact_state_resolves_scope_before_committing_action_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current_user = SimpleNamespace(user_id="auth0|user_1")
    update_state = AsyncMock()
    queue_goal_progress = AsyncMock()
    monkeypatch.setattr(artifacts, "_set_request_tool_context", AsyncMock())
    monkeypatch.setattr(
        artifacts,
        "bind_knowledge_base_scope_authority",
        AsyncMock(side_effect=RuntimeError("scope provider unavailable")),
    )
    monkeypatch.setattr(
        artifacts.ArtifactService,
        "update_artifact_state_for_user_with_action_events",
        update_state,
    )
    monkeypatch.setattr(
        artifacts,
        "_queue_goal_progress_for_artifact_state_actions",
        queue_goal_progress,
    )
    request = Request({"type": "http", "method": "PATCH", "path": "/", "headers": [], "state": {}})

    with pytest.raises(RuntimeError, match="scope provider unavailable"):
        await artifacts.update_artifact_state(
            request,
            "art_1",
            artifacts.ArtifactStateUpdate(state={"sent": True}),
            current_user,
            None,
        )

    update_state.assert_not_awaited()
    queue_goal_progress.assert_not_awaited()


async def test_prepared_artifact_state_context_is_not_re_resolved_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_goal_progress = AsyncMock()
    set_context = AsyncMock(side_effect=AssertionError("post-commit context resolution"))
    monkeypatch.setattr(action_helpers, "set_request_tool_context", set_context)
    monkeypatch.setattr(
        action_helpers,
        "try_queue_goal_progress_after_artifact_action",
        queue_goal_progress,
    )

    await action_helpers.queue_goal_progress_for_artifact_state_actions(
        conversation_id="conv_1",
        action_events=({"part_id": "ctx_action_art_1_sent"},),
        current_user=SimpleNamespace(
            user_id="auth0|user_1",
            runtime_budget_context=tenant_budget_context("tenant_1"),
            runtime_model_policy_overlay=None,
            runtime_provider=None,
            runtime_context={},
            runtime_scope_path=(),
        ),
        credentials=None,
        source="state_patch",
        context_already_prepared=True,
    )

    set_context.assert_not_awaited()
    queue_goal_progress.assert_awaited_once()
