from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.agents.artifact_follow_up import (
    trigger_artifact_action_follow_up,
    trigger_goal_progress_after_artifact_action,
)
from agentflow_core.agents.goal_follow_up_context import GoalFollowUpContext
from agentflow_core.agents.root_agent_follow_up_service import AgentFollowUpResult
from agentflow_core.artifacts.follow_up import (
    ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
    GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
    artifact_action_follow_up_call_id,
    artifact_action_follow_up_job_id,
    artifact_action_follow_up_part_id,
    build_artifact_action_follow_up_prompt,
    goal_progress_after_artifact_action_job_id,
)
from agentflow_core.batch.artifact_follow_up import (
    enqueue_artifact_action_follow_up_job,
    enqueue_goal_progress_after_artifact_action_job,
)
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.goals.models import GoalRunData, GoalSnapshot
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection


def _kb_scope() -> KnowledgeBaseScopeProjection:
    return KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),)
        )
    )


def _snapshot(status: str = "in_progress", version: int = 2) -> GoalSnapshot:
    now = datetime(2026, 6, 22, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_123",
            objective="Pick a plan",
            status=status,
            version=version,
            extra_metadata={"waiting_on_artifact": {"artifact_id": "art_123", "goal_version": version}},
            created_by_user_id="auth0|user_1",
            created_at=now,
            updated_at=now,
        ),
        criteria=[],
    )


def _follow_up_context(snapshot: GoalSnapshot) -> GoalFollowUpContext:
    request_context = RuntimeContext(memory_enabled=True)
    return GoalFollowUpContext(
        snapshot=snapshot,
        request_context=request_context,
    )


def test_artifact_action_follow_up_part_id_is_deterministic():
    assert (
        artifact_action_follow_up_part_id(
            artifact_id="art_123",
            action_name="choice_selected",
            event_id="evt_abc",
        )
        == "msg_art_art_123_choice_selected_evt_abc"
    )


def test_artifact_action_follow_up_call_id_is_deterministic():
    first = artifact_action_follow_up_call_id(
        artifact_id="art_123",
        action_name="choice_selected",
        event_id="evt_abc",
    )
    second = artifact_action_follow_up_call_id(
        artifact_id="art_123",
        action_name="choice_selected",
        event_id="evt_abc",
    )

    assert first == second
    assert first.startswith("artifact_follow_up_")


def test_artifact_action_follow_up_job_id_is_deterministic():
    first = artifact_action_follow_up_job_id(
        artifact_id="art_123",
        action_name="choice_selected",
        event_id="evt_abc",
    )
    second = artifact_action_follow_up_job_id(
        artifact_id="art_123",
        action_name="choice_selected",
        event_id="evt_abc",
    )

    assert first == second
    assert first.startswith("artifact_goal_follow_up_")


def test_goal_progress_after_artifact_action_job_id_is_deterministic():
    first = goal_progress_after_artifact_action_job_id(
        conversation_id="conv_123",
        artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
    )
    second = goal_progress_after_artifact_action_job_id(
        conversation_id="conv_123",
        artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
    )

    assert first == second
    assert first.startswith("artifact_goal_progress_")


async def test_enqueue_artifact_action_follow_up_job_uses_batch_jobs():
    session = object()
    with (
        patch("agentflow_core.batch.artifact_follow_up.get_current_tenant", return_value="tenant_1"),
        patch("agentflow_core.batch.artifact_follow_up.create_job", new=AsyncMock()) as create_job_mock,
    ):
        job_id = await enqueue_artifact_action_follow_up_job(
            conversation_id="conv_123",
            user_id="auth0|user_1",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id="msg_art_art_123_choice_selected_evt_abc",
            knowledge_base_scope=_kb_scope(),
            model_policy_overlay=None,
            runtime_scope_snapshot=None,
            budget_context=tenant_budget_context("tenant_1"),
            session=session,
        )

    create_job_mock.assert_awaited_once()
    created_job_id, user_id, items, metadata = create_job_mock.await_args.args
    assert create_job_mock.await_args.kwargs == {"session": session}
    assert created_job_id == job_id
    assert user_id == "auth0|user_1"
    assert items == []
    assert metadata.operation == ARTIFACT_ACTION_FOLLOW_UP_OPERATION
    assert metadata.budget_context == tenant_budget_context("tenant_1").model_dump(mode="json", by_alias=True)
    assert metadata.config == {
        "conversation_id": "conv_123",
        "artifact_id": "art_123",
        "artifact_type": "choice_card",
        "label": "Choice Card",
        "action_name": "choice_selected",
        "event_id": "evt_abc",
        "artifact_action_part_id": "ctx_action_art_123_choice_selected_evt_abc",
        "summary": {"choice": "Plan A"},
        "seed_part_id": "msg_art_art_123_choice_selected_evt_abc",
        "knowledge_base_scope": _kb_scope().to_payload(),
    }


async def test_enqueue_goal_progress_after_artifact_action_job_uses_batch_jobs():
    session = object()
    with (
        patch("agentflow_core.batch.artifact_follow_up.get_current_tenant", return_value="tenant_1"),
        patch("agentflow_core.batch.artifact_follow_up.create_job", new=AsyncMock()) as create_job_mock,
    ):
        job_id = await enqueue_goal_progress_after_artifact_action_job(
            conversation_id="conv_123",
            user_id="auth0|user_1",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            knowledge_base_scope=_kb_scope(),
            model_policy_overlay=None,
            runtime_scope_snapshot=None,
            budget_context=tenant_budget_context("tenant_1"),
            session=session,
        )

    create_job_mock.assert_awaited_once()
    created_job_id, user_id, items, metadata = create_job_mock.await_args.args
    assert create_job_mock.await_args.kwargs == {"session": session}
    assert created_job_id == job_id
    assert user_id == "auth0|user_1"
    assert items == []
    assert metadata.operation == GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION
    assert metadata.budget_context == tenant_budget_context("tenant_1").model_dump(mode="json", by_alias=True)
    assert metadata.config == {
        "conversation_id": "conv_123",
        "artifact_action_part_id": "ctx_action_art_123_choice_selected_evt_abc",
        "knowledge_base_scope": _kb_scope().to_payload(),
    }


async def test_enqueue_artifact_action_follow_up_job_notes_and_propagates_create_failure():
    session = object()
    error = RuntimeError("database unavailable")
    with (
        patch("agentflow_core.batch.artifact_follow_up.get_current_tenant", return_value="tenant_1"),
        patch("agentflow_core.batch.artifact_follow_up.create_job", new=AsyncMock(side_effect=error)),
        patch.object(get_logger(), "error") as logger_error_mock,
        pytest.raises(RuntimeError, match="database unavailable") as raised,
    ):
        await enqueue_artifact_action_follow_up_job(
            conversation_id="conv_123",
            user_id="auth0|user_1",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id="msg_art_art_123_choice_selected_evt_abc",
            model_policy_overlay=None,
            runtime_scope_snapshot=None,
            budget_context=tenant_budget_context("tenant_1"),
            session=session,
        )

    # Logged once by whoever handles it (OBS-1); here the failure only gains context.
    logger_error_mock.assert_not_called()
    assert raised.value is error
    assert any("Failed to enqueue artifact goal batch job" in note for note in error.__notes__)


def test_build_artifact_action_follow_up_prompt_is_self_contained():
    prompt = build_artifact_action_follow_up_prompt(
        artifact_id="art_123",
        artifact_type="choice_card",
        label="Choice Card",
        action_name="choice_selected",
        event_id="evt_abc",
        artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
        summary={"choice": "Plan A", "reason": "Fastest"},
    )

    assert "Choice Card (choice_card)" in prompt
    assert "Action: choice_selected" in prompt
    assert "Recorded context part ID: ctx_action_art_123_choice_selected_evt_abc" in prompt
    assert '"choice": "Plan A"' in prompt
    assert "Respond naturally to the user's action" in prompt
    assert "durable goal continuation" in prompt


async def test_trigger_artifact_action_follow_up_delegates_to_shared_runner():
    seed_part_id = "msg_art_art_123_choice_selected_evt_abc"
    snapshot = _snapshot()

    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.trigger_agent_follow_up",
            new=AsyncMock(
                return_value=AgentFollowUpResult(seed_part_id=seed_part_id, skipped=False, root_call_id="root_1")
            ),
        ) as runner_mock,
        patch(
            "agentflow_core.agents.artifact_follow_up.load_goal_follow_up_context",
            new=AsyncMock(return_value=_follow_up_context(snapshot)),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.enforce_goal_turn_contract",
            new=AsyncMock(),
        ) as enforce_mock,
    ):
        result = await trigger_artifact_action_follow_up(
            conversation_id="conv_123",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id=seed_part_id,
            knowledge_base_scope=_kb_scope(),
        )

    assert result.seed_part_id == seed_part_id
    assert result.skipped is False
    runner_mock.assert_awaited_once()
    runner_kwargs = runner_mock.await_args.kwargs
    assert runner_kwargs["conversation_id"] == "conv_123"
    assert runner_kwargs["seed_part_id"] == seed_part_id
    assert runner_kwargs["trigger_type"] == "artifact_action_follow_up"
    assert runner_kwargs["trigger_display"] == "Choice Card: choice selected"
    assert runner_kwargs["call_id_prefix"] == "artifact_follow_up"
    assert runner_kwargs["root_call_id"] == artifact_action_follow_up_call_id(
        artifact_id="art_123",
        action_name="choice_selected",
        event_id="evt_abc",
    )
    assert runner_kwargs["run_on_incomplete_duplicate_seed"] is True
    assert runner_kwargs["background"] is True
    assert runner_kwargs["extra_metadata"] == {
        "fully_hidden": True,
        "artifact_id": "art_123",
        "artifact_type": "choice_card",
        "action_name": "choice_selected",
        "event_id": "evt_abc",
        "artifact_action_part_id": "ctx_action_art_123_choice_selected_evt_abc",
    }
    assert "request_context" in runner_kwargs["run_kwargs"]
    assert runner_kwargs["run_kwargs"]["request_context"].knowledge_base_scope == _kb_scope()
    assert '"choice": "Plan A"' in runner_kwargs["prompt"]
    enforce_mock.assert_awaited_once_with(snapshot.goal.id, "root_1")
    assert result.error is None


async def test_artifact_action_follow_up_without_goal_runs_as_direct_agent():
    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.trigger_agent_follow_up",
            new=AsyncMock(
                return_value=AgentFollowUpResult(seed_part_id="msg_seed", skipped=False, root_call_id="root_1")
            ),
        ) as runner_mock,
        patch("agentflow_core.agents.artifact_follow_up.load_goal_follow_up_context", new=AsyncMock(return_value=None)),
        patch(
            "agentflow_core.agents.artifact_follow_up.load_follow_up_memory_capabilities",
            new=AsyncMock(return_value={"memory_enabled": False, "chat_search_enabled": False}),
        ),
    ):
        await trigger_artifact_action_follow_up(
            conversation_id="conv_123",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id="msg_seed",
            knowledge_base_scope=_kb_scope(),
        )

    request_context = runner_mock.await_args.kwargs["run_kwargs"]["request_context"]
    assert request_context.agent_invocation_mode is AgentInvocationMode.DIRECT
    assert request_context.knowledge_base_scope == _kb_scope()
    assert request_context.memory_enabled is False


async def test_trigger_artifact_action_follow_up_checkpoints_active_goal():
    seed_part_id = "msg_art_art_123_choice_selected_evt_abc"
    snapshot = _snapshot()
    checkpoint_snapshot = _snapshot(version=3)

    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.trigger_agent_follow_up",
            new=AsyncMock(
                return_value=AgentFollowUpResult(
                    seed_part_id=seed_part_id,
                    skipped=False,
                    root_call_id="root_1",
                )
            ),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.load_goal_follow_up_context",
            new=AsyncMock(return_value=_follow_up_context(snapshot)),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.enforce_goal_turn_contract",
            new=AsyncMock(return_value=checkpoint_snapshot),
        ) as checkpoint_mock,
    ):
        result = await trigger_artifact_action_follow_up(
            conversation_id="conv_123",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id=seed_part_id,
        )

    assert result.error is None
    checkpoint_mock.assert_awaited_once_with("goal_1", "root_1")


async def test_trigger_artifact_action_follow_up_propagates_run_failure():
    """A failed follow-up run must propagate its error onto the result so the
    fire-and-forget caller leaves an observable failure trail."""
    seed_part_id = "msg_art_art_123_choice_selected_evt_abc"
    error = {"error_type": "ChatError", "error_message": "boom"}

    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.trigger_agent_follow_up",
            new=AsyncMock(return_value=AgentFollowUpResult(seed_part_id=seed_part_id, skipped=False, error=error)),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.load_goal_follow_up_context",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.load_follow_up_memory_capabilities",
            new=AsyncMock(return_value={"memory_enabled": True, "chat_search_enabled": True}),
        ),
    ):
        result = await trigger_artifact_action_follow_up(
            conversation_id="conv_123",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id=seed_part_id,
        )

    assert result.skipped is False
    assert result.error == error


async def test_trigger_artifact_action_follow_up_blocks_active_goal_on_run_failure():
    seed_part_id = "msg_art_art_123_choice_selected_evt_abc"
    error = {"error_type": "ChatError", "error_message": "boom"}
    snapshot = _snapshot()
    blocked_snapshot = _snapshot(status="blocked", version=3)

    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.trigger_agent_follow_up",
            new=AsyncMock(return_value=AgentFollowUpResult(seed_part_id=seed_part_id, skipped=False, error=error)),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.load_goal_follow_up_context",
            new=AsyncMock(return_value=_follow_up_context(snapshot)),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.GoalService.record_checkpoint",
            new=AsyncMock(return_value=blocked_snapshot),
        ) as record_checkpoint_mock,
    ):
        result = await trigger_artifact_action_follow_up(
            conversation_id="conv_123",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id=seed_part_id,
        )

    assert result.error == error
    record_checkpoint_mock.assert_awaited_once()
    goal_id, checkpoint = record_checkpoint_mock.await_args.args
    assert goal_id == "goal_1"
    assert checkpoint.expected_version == 2
    assert checkpoint.outcome == "block"
    assert checkpoint.actor_id == "artifact_action_follow_up"


async def test_trigger_artifact_action_follow_up_raises_when_failure_checkpoint_cannot_be_recorded():
    seed_part_id = "msg_art_art_123_choice_selected_evt_abc"
    error = {"error_type": "ChatError", "error_message": "boom"}
    snapshot = _snapshot()

    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.trigger_agent_follow_up",
            new=AsyncMock(return_value=AgentFollowUpResult(seed_part_id=seed_part_id, skipped=False, error=error)),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.load_goal_follow_up_context",
            new=AsyncMock(return_value=_follow_up_context(snapshot)),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.GoalService.record_checkpoint",
            new=AsyncMock(side_effect=RuntimeError("checkpoint failed")),
        ) as record_checkpoint_mock,
        pytest.raises(RuntimeError, match="Failed to record blocked goal state"),
    ):
        await trigger_artifact_action_follow_up(
            conversation_id="conv_123",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id=seed_part_id,
        )

    record_checkpoint_mock.assert_awaited_once()


async def test_trigger_goal_progress_after_artifact_action_blocks_goal_when_progress_returns_none():
    snapshot = _snapshot(status="waiting")
    blocked_snapshot = _snapshot(status="blocked", version=3)

    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.GoalService.get_active_goal", new=AsyncMock(return_value=snapshot)
        ),
        patch("agentflow_core.agents.artifact_follow_up.run_goal_progress_follow_up", new=AsyncMock(return_value=None)),
        patch(
            "agentflow_core.agents.artifact_follow_up.GoalService.record_checkpoint",
            new=AsyncMock(return_value=blocked_snapshot),
        ) as record_checkpoint_mock,
    ):
        await trigger_goal_progress_after_artifact_action(
            conversation_id="conv_123",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
        )

    record_checkpoint_mock.assert_awaited_once()
    goal_id, checkpoint = record_checkpoint_mock.await_args.args
    assert goal_id == "goal_1"
    assert checkpoint.expected_version == 2
    assert checkpoint.outcome == "block"
    assert checkpoint.actor_id == "artifact_action_follow_up"
    assert checkpoint.metadata["error"]["error_type"] == "MissingGoalProgressSnapshot"


async def test_trigger_goal_progress_after_artifact_action_raises_when_missing_progress_checkpoint_fails():
    snapshot = _snapshot(status="waiting")

    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.GoalService.get_active_goal", new=AsyncMock(return_value=snapshot)
        ),
        patch("agentflow_core.agents.artifact_follow_up.run_goal_progress_follow_up", new=AsyncMock(return_value=None)),
        patch(
            "agentflow_core.agents.artifact_follow_up.GoalService.record_checkpoint",
            new=AsyncMock(side_effect=RuntimeError("checkpoint failed")),
        ) as record_checkpoint_mock,
        pytest.raises(RuntimeError, match="Failed to record blocked goal state"),
    ):
        await trigger_goal_progress_after_artifact_action(
            conversation_id="conv_123",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
        )

    record_checkpoint_mock.assert_awaited_once()


async def test_trigger_goal_progress_after_artifact_action_blocks_goal_when_progress_raises():
    snapshot = _snapshot(status="waiting")
    blocked_snapshot = _snapshot(status="blocked", version=3)

    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.GoalService.get_active_goal", new=AsyncMock(return_value=snapshot)
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.run_goal_progress_follow_up",
            new=AsyncMock(side_effect=RuntimeError("progress failed")),
        ),
        patch(
            "agentflow_core.agents.artifact_follow_up.GoalService.record_checkpoint",
            new=AsyncMock(return_value=blocked_snapshot),
        ) as record_checkpoint_mock,
        pytest.raises(RuntimeError, match="progress failed"),
    ):
        await trigger_goal_progress_after_artifact_action(
            conversation_id="conv_123",
            artifact_action_part_id="ctx_action_art_123_choice_selected_evt_abc",
        )

    record_checkpoint_mock.assert_awaited_once()
    goal_id, checkpoint = record_checkpoint_mock.await_args.args
    assert goal_id == "goal_1"
    assert checkpoint.expected_version == 2
    assert checkpoint.outcome == "block"
    assert checkpoint.metadata["error"]["error_type"] == "RuntimeError"
