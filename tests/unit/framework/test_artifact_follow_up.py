from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.agents.artifact_follow_up import (
    trigger_artifact_action_follow_up,
)
from agentflow_core.agents.root_agent_follow_up_service import AgentFollowUpResult
from agentflow_core.artifacts.follow_up import (
    ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
    artifact_action_follow_up_call_id,
    artifact_action_follow_up_job_id,
    artifact_action_follow_up_part_id,
    build_artifact_action_follow_up_prompt,
)
from agentflow_core.batch.artifact_follow_up import (
    enqueue_artifact_action_follow_up_job,
)
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection


def _kb_scope() -> KnowledgeBaseScopeProjection:
    return KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),)
        )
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
    assert first.startswith("artifact_action_follow_up_")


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
    assert any("Failed to enqueue artifact action batch job" in note for note in error.__notes__)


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


async def test_trigger_artifact_action_follow_up_delegates_to_shared_runner():
    seed_part_id = "msg_art_art_123_choice_selected_evt_abc"

    with (
        patch(
            "agentflow_core.agents.artifact_follow_up.trigger_agent_follow_up",
            new=AsyncMock(
                return_value=AgentFollowUpResult(seed_part_id=seed_part_id, skipped=False, root_call_id="root_1")
            ),
        ) as runner_mock,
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
    assert result.error is None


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
