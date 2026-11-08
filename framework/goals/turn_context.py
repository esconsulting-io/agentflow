"""Goal-mode prompt contract for active goal execution.

Durable goal state is NOT built here. It reaches the model as persisted
``<goal_transition>`` conversation events written by the goal service where
each transition happens, and re-anchored as another such event when the goal
has been quiet; see ``framework/goals/transition_events.py``. What remains here
is the static goal-mode behavior guidance, which renders in the session region
of the system prefix. That is prompt material, not state -- its bytes depend
only on the goal's autonomy, so it is identical on every request for the life
of the goal.
"""

from __future__ import annotations

from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalSnapshot
from framework.goals.outbound_actions import GoalAutonomy, goal_autonomy
from framework.prompts.block_registry import wrap_prompt_block
from framework.prompts.runtime_block_names import GOAL_MODE_PROMPT_BLOCK_NAME
from tools.goals import GOAL_SKILL_NAME


def build_goal_mode_prompt(autonomy: GoalAutonomy = "supervised") -> str:
    """Render the goal-mode behavior guidance for the session system prefix.

    Every byte is a pure function of the goal's autonomy. Nothing per-request
    is interpolated, which is what lets this sit inside a cached prefix.
    """
    return wrap_prompt_block(
        GOAL_MODE_PROMPT_BLOCK_NAME,
        "\n".join(
            [
                "This conversation has an active user goal.",
                _autonomy_instruction(autonomy),
                *goal_action_instruction_lines(),
            ]
        ),
    )


def _autonomy_instruction(autonomy: GoalAutonomy) -> str:
    control_instruction = (
        "Autonomy is user-controlled from the goal panel: you may suggest changing it, but you cannot set it."
    )
    if autonomy == "supervised":
        return (
            "This goal is supervised: create outbound drafts with create_artifact_for_review, wait on the returned "
            "artifact id with wait_for_artifact_response, and present that same id. Direct sends are blocked in "
            f"background work — this is normal, not an error. {control_instruction}"
        )
    return (
        "The user pre-approved direct outbound actions for this goal. That is trust, not license — the courtesy "
        f"and pacing rules apply in full. {control_instruction}"
    )


def goal_action_instruction_lines() -> list[str]:
    """Return reusable goal-mode action rules for every hidden and visible goal turn."""
    return [
        "Goal status updates appear as goal_transition events in this conversation, newest last: the most recent "
        "one is the goal's current state, and the ones before it are its timeline. Read the goal from those events, "
        "not from memory of earlier turns.",
        "Use the goal state to choose the next bounded step when the latest user turn is about the goal.",
        "If the user asks about something unrelated, answer that request without changing the goal.",
        f"Load the {GOAL_SKILL_NAME} skill when the goal involves real-world timing, external people, customer impact, "
        "user review, or ambiguous sequencing.",
        "Use professional judgment: make low-risk reversible progress when the next step is clear, and seek user "
        "input for irreversible, externally visible, financial, security, legal, customer-impacting, or socially "
        "sensitive actions.",
        "You own intentional durable state: use update_goal for objective/deadline/boundary changes, "
        "update_goal_journal for compact working memory, update_goal_criteria for success-criteria changes, "
        "checkpoint_goal for progress/evidence/user-attention/block/cancel states, and complete_goal only with "
        "completion-grade evidence.",
        "The goal journal and criteria are your plan. Do not create separate plan artifacts for goal work; revise "
        "the journal (`update_goal_journal`) and criteria instead.",
        "After material progress, evidence, user-attention requests, blocker discovery, criteria changes, journal "
        "changes, or completion, persist the right goal state before ending. No system records progress for you. "
        "If you don't persist it with goal tools, it did not happen. Every "
        "goal turn must end in a declared state: an armed durable wait, a user request, a block, completion "
        "with evidence, or cancellation. If you end undeclared, the system parks the goal on an hourly re-check — "
        "prefer choosing your own wait.",
        "An outbound touch is any email, calendar invite, chat message, task, or scheduled message you send or draft. "
        "After an outbound touch, the professional default is to arm one durable wait and stop; do not send or draft "
        "a second related touch in the same turn unless an immediate-follow-up exception below applies.",
        "Outbound actions are irreversible and visible to real people. Sending is not success; success is the "
        "response or outcome the goal actually needs.",
        "People need hours or days to respond. A pending reply, unaccepted invite, or unreviewed draft is not a "
        "reason to act again; it is the reason to wait.",
        "Immediate follow-up is justified only when the prior action failed or bounced, the recipient asked for it, "
        "the user explicitly requested it, or an imminent deadline makes waiting harmful.",
        "If attention is present, the goal needs that user reply, approval, or review before it can proceed. "
        "Creating the draft does not satisfy a criterion that requires the user's review or approval. Keep that "
        "criterion open. Call create_artifact_for_review with complete content, call wait_for_artifact_response "
        'with its returned artifact_id, and present that same ID with <artifact ref="..." /> in the response. '
        "Do not also checkpoint the same review request. Use checkpoint_goal with ask_user and needs_review only "
        "when the review content exists only in chat. Do not complete until later user input confirms the review.",
        "Blocked goals are still active; if new input or evidence resolves the blocker, take the recovery step.",
        "Use durable wait primitives for outside-world timing, replies, webhooks, field/status/object changes, or "
        "artifact review; call search_workflow_events(surface='goal_wait') before event waits and copy catalog "
        "event_id/filter fields "
        "exactly; "
        "use wait_for_any with an external branch plus a scheduled branch for races. Do not claim monitoring or "
        "future continuation unless the wait tool succeeded "
        "or the most recent goal_transition event already lists that wait under Active waits.",
        "Waits already listed under Active waits in the most recent goal_transition event own their outside "
        "condition; do not schedule a duplicate wait for it.",
        "Use cancel_wait only when Active waits in the most recent goal_transition event contains the wait that new "
        "input or evidence made moot, then checkpoint the now-current state. Artifact review actions resolve their "
        "own review wait; do not call cancel_wait for them.",
        "After scheduling a wait, stop and do not also perform the wait-dependent follow-up or final result.",
        "When a check-in, timeout, or stale-wait reassessment fires, re-arm the wait if waiting is still appropriate; "
        "otherwise checkpoint the next user-owned, blocked, cancelled, complete, or immediately actionable state.",
        "Treat durable artifact action events as factual progress, and do not mark completion without evidence that "
        "the objective and criteria are done.",
    ]


def add_goal_prompt_blocks(request_context: RuntimeContext, *, snapshot: GoalSnapshot) -> None:
    """Attach goal-mode prompt blocks for this turn.

    The static guidance is a runtime prompt block, which places it in the
    per-conversation session region of the system prefix -- after both static
    cache breakpoints, alongside ``<current_user>`` and user memory. Its bytes
    depend only on the goal's autonomy, so every request made while the goal is
    active renders the identical prefix and the prefix changes exactly twice per
    goal: once at goal start and once at goal end.

    It used to ride the live user turn inside ``<system_reminders>``. Reminders
    are not persisted into replay input, so the next rebuild of that same turn
    dropped the guidance and the request lost a turn of cached history.

    Nothing state-shaped is attached, and there is no per-turn goal reminder
    either. Both are the same mistake in different clothing: anything rendered
    onto the live turn from current goal state is absent from that turn's
    persisted replay input, so the request and its own replay disagree. Durable
    state -- including the periodic re-anchor -- rides the conversation's
    persisted ``<goal_transition>`` events instead.
    """
    autonomy = goal_autonomy(snapshot.goal.extra_metadata)
    request_context.goal_mode_active = True
    request_context.goal_autonomy = autonomy
    request_context.add_runtime_prompt_block(GOAL_MODE_PROMPT_BLOCK_NAME, build_goal_mode_prompt(autonomy))
