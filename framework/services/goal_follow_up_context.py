"""Shared context loading for hidden goal follow-up turns."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from framework.evals.context import active_fixture_set
from framework.evals.reference import eval_fixture_operation_reminder
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.goals.budget_context import goal_budget_context_from_metadata
from framework.goals.conversation_markers import goal_attention_marker_id, visible_goal_attention_marker
from framework.goals.models import GoalSnapshot
from framework.goals.outbound_actions import OUTBOUND_ACTION_TOOL_NAMES, goal_autonomy
from framework.goals.turn_context import add_goal_prompt_blocks
from framework.services.conversation_service import ConversationService
from framework.services.goal_service import GoalService


@dataclass(frozen=True, slots=True)
class GoalFollowUpContext:
    """Fresh durable goal state plus the runtime context for a hidden turn."""

    snapshot: GoalSnapshot
    request_context: RuntimeContext


async def load_goal_follow_up_context(
    *,
    conversation_id: str,
    goal_id: str | None = None,
    include_progress_reminder: bool = True,
) -> GoalFollowUpContext | None:
    """Load a fresh goal snapshot, active continuations, and attention marker."""
    if goal_id is not None:
        snapshot = await GoalService.get_goal(goal_id)
    else:
        snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        return None
    if snapshot.goal.conversation_id != conversation_id or not snapshot.is_agent_active:
        return None

    marker, continuations, drift_flags = await asyncio.gather(
        ConversationService.get_marker(goal_attention_marker_id(snapshot.goal.id)),
        GoalService.list_continuations(snapshot.goal.id, limit=20),
        GoalService.list_unresolved_drift_flags(snapshot.goal.id),
    )
    fixture_set = active_fixture_set()
    budget_context = goal_budget_context_from_metadata(snapshot.goal.extra_metadata)
    if budget_context is None:
        raise RuntimeError("Unattended goal follow-up is missing its immutable budget context.")
    request_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        eval_fixture_set=fixture_set,
        budget_context=budget_context,
    )
    if fixture_set is not None:
        reminder = eval_fixture_operation_reminder(fixture_set)
        if reminder is not None:
            request_context.add_user_prompt_blocks(reminders=[reminder])
    add_goal_prompt_blocks(
        request_context,
        snapshot=snapshot,
        attention_marker=visible_goal_attention_marker(
            marker,
            conversation_id=conversation_id,
            goal_id=snapshot.goal.id,
            user_id=snapshot.goal.created_by_user_id,
        ),
        continuations=continuations,
        drift_flags=drift_flags,
        include_progress_reminder=include_progress_reminder,
    )
    request_context.goal_unattended = True
    if goal_autonomy(snapshot.goal.extra_metadata) == "autonomous":
        request_context.tool_approval_policies = {"never": sorted(OUTBOUND_ACTION_TOOL_NAMES)}
    return GoalFollowUpContext(
        snapshot=snapshot,
        request_context=request_context,
    )
