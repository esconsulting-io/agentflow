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
    goal_action_instruction_lines,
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


def test_goal_mode_prompt_contains_stable_goal_instructions() -> None:
    prompt = build_goal_mode_prompt()

    assert prompt.startswith(f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>")
    assert "This conversation has an active user goal." in prompt
    assert (
        "The goal journal and criteria are your plan. Do not create separate plan artifacts for goal work; "
        "revise the journal (`update_goal_journal`) and criteria instead."
    ) in prompt
    assert prompt.index("create_artifact_for_review") < prompt.index("If attention is present")
    assert "Load the goal-management skill" in prompt
    assert "checkpoint_goal for progress/evidence/user-attention/block/cancel states" in prompt
    assert "complete_goal only with completion-grade evidence" in prompt
    assert "Use durable wait primitives for outside-world timing" in prompt
    assert "call list_goal_wait_events before event waits" in prompt
    assert "copy catalog event_id/filter fields exactly" in prompt
    assert "wait_for_any with an external branch plus a scheduled branch for races" in prompt
    assert "deadline_at" not in prompt
    assert "After scheduling a wait, stop" in prompt
    assert "the most recent goal_transition event already lists that wait under Active waits" in prompt
    assert "list_goal_continuation_options" not in prompt
    assert "request_goal_continuation" not in prompt
    assert "continuation_key" not in prompt
    assert "sleep" not in prompt


def test_goal_mode_prompt_teaches_that_events_carry_current_goal_state() -> None:
    """The static convention line replacing the deleted per-turn state block."""
    prompt = build_goal_mode_prompt()

    assert (
        "Goal status updates appear as goal_transition events in this conversation, newest last: the most recent "
        "one is the goal's current state, and the ones before it are its timeline. Read the goal from those events, "
        "not from memory of earlier turns."
    ) in prompt
    # The line has to precede the rules that tell the agent to act on goal state.
    assert prompt.index("goal_transition events in this conversation") < prompt.index("Use the goal state to choose")


def test_goal_mode_prompt_contains_outbound_touch_pacing() -> None:
    prompt = build_goal_mode_prompt()

    pacing_lines = [
        "An outbound touch is any email, calendar invite, chat message, task, or scheduled message you send or draft. "
        "After an outbound touch, the professional default is to arm one durable wait and stop; do not send or draft "
        "a second related touch in the same turn unless an immediate-follow-up exception below applies.",
        "Outbound actions are irreversible and visible to real people. Sending is not success; success is the "
        "response or outcome the goal actually needs.",
        "People need hours or days to respond. A pending reply, unaccepted invite, or unreviewed draft is not a "
        "reason to act again; it is the reason to wait.",
        "Immediate follow-up is justified only when the prior action failed or bounced, the recipient asked for it, "
        "the user explicitly requested it, or an imminent deadline makes waiting harmful.",
    ]

    assert all(line in prompt for line in pacing_lines)
    assert [prompt.index(line) for line in pacing_lines] == sorted(prompt.index(line) for line in pacing_lines)


def test_goal_action_instruction_lines_include_durable_wait_contract() -> None:
    lines = goal_action_instruction_lines()
    prompt = "\n".join(lines)

    assert len(lines) <= 20
    for required_term in (
        "goal-management",
        "update_goal",
        "checkpoint_goal",
        "complete_goal",
        "cancel_wait",
        "list_goal_wait_events",
        "goal_transition",
        "durable wait",
        "duplicate wait",
        "Blocked goals",
        "artifact",
        "declared state",
        "hourly re-check",
    ):
        assert required_term in prompt
    assert all("list_goal_continuation_options" not in line for line in lines)
    assert all("request_goal_continuation" not in line for line in lines)
    assert all("continuation_key" not in line for line in lines)
    assert all("sleep" not in line for line in lines)
    # The block that once carried an ``active_continuations`` field is gone, so
    # no rule may still point the agent at it.
    assert "active_continuations" not in prompt
    assert "loop for a bounded recurring recheck" not in prompt
    assert "create_artifact_for_review" in prompt
    assert 'present that same ID with <artifact ref="..." />' in prompt
    assert "Do not also checkpoint the same review request" in prompt
    assert "Use cancel_wait only when Active waits in the most recent goal_transition event contains the wait" in prompt
    assert "Artifact review actions resolve their own review wait" in prompt


def test_goal_mode_adds_no_runtime_state_block_to_the_request() -> None:
    """Replaces the old ``active_goal`` user-turn-context contract.

    Durable goal state is persisted as ``<goal_transition>`` events, so goal
    mode must contribute nothing to the request-scoped runtime blocks that ride
    ahead of the conversation history and change the cached prefix. The static
    guidance it does add is a session-region system block, which is excluded
    from the user-turn context keys by construction.
    """
    request_context = RuntimeContext(runtime_prompt_blocks={"page": "<page_context>Account</page_context>"})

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
    request_context = RuntimeContext()

    add_goal_prompt_blocks(request_context, snapshot=_snapshot())
    add_goal_prompt_blocks(request_context, snapshot=_snapshot())

    assert request_context.goal_mode_active is True
    guidance = request_context.runtime_prompt_blocks[GOAL_MODE_PROMPT_BLOCK_NAME]
    assert guidance == build_goal_mode_prompt("supervised")
    assert list(request_context.runtime_prompt_blocks) == [GOAL_MODE_PROMPT_BLOCK_NAME]
    assert request_context.user_prompt_reminder_blocks == []
    assert request_context.user_prompt_prefix_blocks == []


def test_goal_mode_guidance_interpolates_nothing_per_request() -> None:
    """Byte-stability is the whole reason it can live in a cached prefix."""
    assert build_goal_mode_prompt("supervised") == build_goal_mode_prompt("supervised")
    assert build_goal_mode_prompt("autonomous") == build_goal_mode_prompt("autonomous")
    assert build_goal_mode_prompt("supervised") != build_goal_mode_prompt("autonomous")

    # Goal identity, version, status and criteria are state, not guidance: none
    # of them may reach the block, or it would change mid-goal.
    snapshot = _snapshot()
    request_context = RuntimeContext()
    add_goal_prompt_blocks(request_context, snapshot=snapshot)
    guidance = request_context.runtime_prompt_blocks[GOAL_MODE_PROMPT_BLOCK_NAME]
    for volatile in (snapshot.goal.id, snapshot.goal.objective, snapshot.goal.status, str(snapshot.goal.version)):
        assert volatile not in guidance
