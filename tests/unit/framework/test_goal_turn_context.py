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


def test_goal_mode_adds_no_runtime_state_block_to_the_request() -> None:
    """Replaces the old ``active_goal`` user-turn-context contract.

    Durable goal state is persisted as ``<goal_transition>`` events, so goal
    mode must contribute nothing to the request-scoped runtime blocks that ride
    ahead of the conversation history and change the cached prefix. The static
    guidance it does add is a session-region system block, which is excluded
    from the user-turn context keys by construction.
    """
    request_context = RuntimeContext(
        memory_enabled=True, runtime_prompt_blocks={"page": "<page_context>Account</page_context>"}
    )

    add_goal_prompt_blocks(request_context, snapshot=_snapshot())

    assert request_context.goal_mode_active is True
    assert "active_goal" not in request_context.runtime_prompt_blocks
    assert "active_goal" not in PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS
    assert GOAL_MODE_PROMPT_BLOCK_NAME not in PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS
    assert extract_persisted_runtime_user_context_blocks(request_context) == ["<page_context>Account</page_context>"]


def test_add_goal_prompt_blocks_puts_guidance_in_the_system_prefix_and_nothing_on_the_user_turn() -> None:
    """Goal mode contributes one session-region system block and no reminder.

    Anything rendered from live goal state onto the user turn is absent from
    that turn's persisted replay input, so the request and its own replay
    disagree -- the periodic re-anchor is a persisted ``goal_transition`` event
    for exactly that reason. Repeating the call must not duplicate the block.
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
    """Byte-stability is the whole reason it can live in a cached prefix."""
    assert build_goal_mode_prompt("supervised") != build_goal_mode_prompt("autonomous")

    # Goal identity, version, status and criteria are state, not guidance: none
    # of them may reach the block, or it would change mid-goal.
    snapshot = _snapshot()
    request_context = RuntimeContext(memory_enabled=True)
    add_goal_prompt_blocks(request_context, snapshot=snapshot)
    guidance = request_context.runtime_prompt_blocks[GOAL_MODE_PROMPT_BLOCK_NAME]
    for volatile in (snapshot.goal.id, snapshot.goal.objective, snapshot.goal.status, str(snapshot.goal.version)):
        assert volatile not in guidance
