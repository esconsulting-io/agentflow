from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from framework.database.base import ConversationMarkerData
from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import (
    GoalContinuationData,
    GoalCriterionData,
    GoalEvidence,
    GoalRunData,
    GoalSnapshot,
)
from framework.goals.turn_context import (
    add_goal_prompt_blocks,
    build_goal_mode_prompt,
)
from framework.prompts.runtime_block_names import (
    GOAL_MODE_PROMPT_BLOCK_NAME,
)
from framework.prompts.runtime_blocks import (
    PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS,
    extract_persisted_runtime_user_context_blocks,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 18, 12, 0, 0)


def _snapshot(
    *,
    objective: str = "Book a meeting with Contact A at Account 1",
    status: str = "in_progress",
    version: int = 3,
    extra_metadata: dict[str, Any] | None = None,
) -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective=objective,
            status=status,
            version=version,
            current_summary="Drafted outreach and waiting on availability.",
            current_status_message="Waiting on a reply from Contact A.",
            extra_metadata=extra_metadata or {},
            created_at=_now(),
            updated_at=_now(),
        ),
        criteria=[
            GoalCriterionData(
                id="gcrit_2",
                goal_id="goal_1",
                title="Confirm meeting time",
                status="pending",
                ordinal=2,
                created_at=_now(),
                updated_at=_now(),
            ),
            GoalCriterionData(
                id="gcrit_1",
                goal_id="goal_1",
                title="Send outreach",
                status="satisfied",
                ordinal=1,
                note="Email sent through the approved account.",
                evidence=[
                    GoalEvidence(
                        source_type="tool_result",
                        source_id="mail_1",
                        summary="Outbound email was accepted by the provider.",
                        metadata={"internal_trace": "trace_1"},
                    )
                ],
                created_at=_now(),
                updated_at=_now(),
            ),
        ],
    )


def _attention_marker() -> ConversationMarkerData:
    return ConversationMarkerData(
        id="cm_goal_1",
        conversation_id="conv_1",
        kind="needs_reply",
        source_type="goal",
        source_id="goal_1",
        created_at=_now(),
        updated_at=_now(),
    )


def _continuation(status: str = "active") -> GoalContinuationData:
    return GoalContinuationData(
        id="gcont_1",
        goal_id="goal_1",
        conversation_id="conv_1",
        goal_version=3,
        status=status,
        summary="Waiting for Contact A to reply",
        workflow_id="workflow_1",
        workflow_run_id="run_1",
        created_at=_now(),
        updated_at=_now(),
    )


def test_goal_mode_adds_its_guidance_to_the_persisted_turn_and_no_state() -> None:
    """Fails when goal mode adds live goal state to the request, or when its guidance stops riding the turn's
    persisted user-turn context (the conversation's stored system prompt never changes when a goal starts or ends).
    """
    request_context = RuntimeContext(
        memory_enabled=True, runtime_prompt_blocks={"page": "<page_context>Account</page_context>"}
    )

    add_goal_prompt_blocks(request_context, snapshot=_snapshot())

    assert request_context.goal_mode_active is True
    assert "active_goal" not in request_context.runtime_prompt_blocks
    assert "active_goal" not in PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS
    assert extract_persisted_runtime_user_context_blocks(request_context) == [
        "<page_context>Account</page_context>",
        build_goal_mode_prompt("supervised"),
    ]


def test_add_goal_prompt_blocks_adds_one_guidance_block_and_no_reminder() -> None:
    """Goal mode contributes one runtime guidance block and no reminder; repeating the call must not duplicate it.

    A reminder is not persisted into the turn's replay input, so the next rebuild of that turn would drop it.
    """
    request_context = RuntimeContext(memory_enabled=True)

    add_goal_prompt_blocks(request_context, snapshot=_snapshot())
    add_goal_prompt_blocks(request_context, snapshot=_snapshot())

    assert request_context.goal_mode_active is True
    guidance = request_context.runtime_prompt_blocks[GOAL_MODE_PROMPT_BLOCK_NAME]
    assert guidance == build_goal_mode_prompt("supervised")
    assert guidance.startswith(f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>")
    assert list(request_context.runtime_prompt_blocks) == [GOAL_MODE_PROMPT_BLOCK_NAME]
    assert request_context.user_prompt_reminder_blocks == []
    assert request_context.user_prompt_prefix_blocks == []


def test_goal_mode_guidance_interpolates_nothing_per_request() -> None:
    """The guidance is persisted on every goal turn, so its bytes must not depend on the request."""
    assert build_goal_mode_prompt("supervised") != build_goal_mode_prompt("autonomous")

    # Goal identity, version, status and criteria are state, not guidance: none
    # of them may reach the block, or it would change mid-goal.
    snapshot = _snapshot()
    request_context = RuntimeContext(memory_enabled=True)
    add_goal_prompt_blocks(request_context, snapshot=snapshot)
    guidance = request_context.runtime_prompt_blocks[GOAL_MODE_PROMPT_BLOCK_NAME]
    for volatile in (snapshot.goal.id, snapshot.goal.objective, snapshot.goal.status, str(snapshot.goal.version)):
        assert volatile not in guidance
