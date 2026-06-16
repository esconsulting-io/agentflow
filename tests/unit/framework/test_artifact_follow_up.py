from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from framework.artifacts.follow_up import (
    artifact_action_follow_up_part_id,
    build_artifact_action_follow_up_prompt,
    trigger_artifact_action_follow_up,
)
from framework.services.agent_follow_up_service import AgentFollowUpResult

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_artifact_action_follow_up_part_id_is_deterministic():
    assert (
        artifact_action_follow_up_part_id(
            artifact_id="art_123",
            action_name="choice_selected",
            event_id="evt_abc",
        )
        == "msg_art_art_123_choice_selected_evt_abc"
    )


def test_build_artifact_action_follow_up_prompt_is_self_contained():
    prompt = build_artifact_action_follow_up_prompt(
        artifact_id="art_123",
        artifact_type="choice_card",
        label="Choice Card",
        action_name="choice_selected",
        event_id="evt_abc",
        action_part_id="ctx_action_art_123_choice_selected_evt_abc",
        summary={"choice": "Plan A", "reason": "Fastest"},
    )

    assert "Choice Card (choice_card)" in prompt
    assert "Action: choice_selected" in prompt
    assert "Recorded context part ID: ctx_action_art_123_choice_selected_evt_abc" in prompt
    assert '"choice": "Plan A"' in prompt
    assert "Respond naturally to the user's action" in prompt


@pytest.mark.asyncio
async def test_trigger_artifact_action_follow_up_delegates_to_shared_runner():
    seed_part_id = "msg_art_art_123_choice_selected_evt_abc"

    with patch(
        "framework.artifacts.follow_up.trigger_agent_follow_up",
        new=AsyncMock(return_value=AgentFollowUpResult(seed_part_id=seed_part_id, skipped=False)),
    ) as runner_mock:
        result = await trigger_artifact_action_follow_up(
            conversation_id="conv_123",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id=seed_part_id,
        )

    assert result.seed_part_id == seed_part_id
    assert result.skipped is False
    runner_mock.assert_awaited_once()
    runner_kwargs = runner_mock.await_args.kwargs
    assert runner_kwargs["conversation_id"] == "conv_123"
    assert runner_kwargs["seed_part_id"] == seed_part_id
    assert runner_kwargs["trigger_type"] == "artifact_action_follow_up"
    assert runner_kwargs["trigger_display"] == "Choice Card: choice selected"
    assert runner_kwargs["call_id_prefix"] == "artifact_followup"
    assert runner_kwargs["extra_metadata"] == {
        "artifact_id": "art_123",
        "artifact_type": "choice_card",
        "action_name": "choice_selected",
        "event_id": "evt_abc",
        "action_part_id": "ctx_action_art_123_choice_selected_evt_abc",
    }
    assert '"choice": "Plan A"' in runner_kwargs["prompt"]
    assert result.error is None


@pytest.mark.asyncio
async def test_trigger_artifact_action_follow_up_propagates_run_failure():
    """A failed follow-up run must propagate its error onto the result so the
    fire-and-forget caller leaves an observable failure trail."""
    seed_part_id = "msg_art_art_123_choice_selected_evt_abc"
    error = {"error_type": "ChatError", "error_message": "boom"}

    with patch(
        "framework.artifacts.follow_up.trigger_agent_follow_up",
        new=AsyncMock(return_value=AgentFollowUpResult(seed_part_id=seed_part_id, skipped=False, error=error)),
    ):
        result = await trigger_artifact_action_follow_up(
            conversation_id="conv_123",
            artifact_id="art_123",
            artifact_type="choice_card",
            label="Choice Card",
            action_name="choice_selected",
            event_id="evt_abc",
            action_part_id="ctx_action_art_123_choice_selected_evt_abc",
            summary={"choice": "Plan A"},
            seed_part_id=seed_part_id,
        )

    assert result.skipped is False
    assert result.error == error
