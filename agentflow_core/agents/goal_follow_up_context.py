"""Shared context loading for hidden goal follow-up turns."""

from __future__ import annotations

from dataclasses import dataclass

from agentflow_core.evals.context import active_eval_environment
from agentflow_core.evals.reference import eval_environment_guidance
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.budget_context import goal_budget_context_from_metadata
from agentflow_core.goals.knowledge_base_context import goal_knowledge_base_scope_from_metadata
from agentflow_core.goals.models import GoalSnapshot
from agentflow_core.goals.outbound_actions import OUTBOUND_ACTION_TOOL_NAMES, goal_autonomy
from agentflow_core.goals.turn_context import add_goal_prompt_blocks
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeProjection
from agentflow_core.settings.run_preferences import load_follow_up_memory_capabilities


@dataclass(frozen=True, slots=True)
class GoalFollowUpContext:
    """Fresh durable goal state plus the runtime context for a hidden turn."""

    snapshot: GoalSnapshot
    request_context: RuntimeContext


async def load_goal_follow_up_context(
    *,
    conversation_id: str,
    goal_id: str | None = None,
    fallback_knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
    request_context: RuntimeContext | None = None,
    run_user_id: str | None = None,
) -> GoalFollowUpContext | None:
    """Load a fresh goal snapshot and the runtime context for a hidden turn.

    The hidden turn reads goal state from the conversation's persisted
    ``<goal_transition>`` events like every other turn, so this reconciles those
    events against the goal first rather than rendering a live snapshot onto the
    turn -- which would be dropped by the next rebuild of that same turn.

    Each hidden turn resolves current memory permissions for ``run_user_id``, or the goal's creator.
    """
    if goal_id is not None:
        snapshot = await GoalService.get_goal(goal_id)
    else:
        snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        return None
    if snapshot.goal.conversation_id != conversation_id or not snapshot.is_agent_active:
        return None

    await GoalService.reconcile_goal_state_event(snapshot)
    eval_environment = active_eval_environment()
    budget_context = goal_budget_context_from_metadata(snapshot.goal.extra_metadata)
    if budget_context is None:
        raise RuntimeError("Unattended goal follow-up is missing its immutable budget context.")
    knowledge_base_scope = goal_knowledge_base_scope_from_metadata(snapshot.goal.extra_metadata)
    capabilities = await load_follow_up_memory_capabilities(
        conversation_id, snapshot.goal.created_by_user_id if run_user_id is None else run_user_id
    )
    request_context = request_context.copy() if request_context is not None else RuntimeContext(**capabilities)
    request_context.memory_enabled = capabilities["memory_enabled"]
    request_context.chat_search_enabled = capabilities["chat_search_enabled"]
    request_context.memory_policy = None
    request_context.agent_invocation_mode = AgentInvocationMode.DIRECT
    if eval_environment is not None:
        request_context.eval_environment = eval_environment
    request_context.budget_context = budget_context
    request_context.knowledge_base_scope = (
        knowledge_base_scope or fallback_knowledge_base_scope or request_context.knowledge_base_scope
    )
    # The current goal owns unattended approval policy, even if the original dispatch was autonomous.
    request_context.tool_approval_policies = None
    if eval_environment is not None:
        reminder = eval_environment_guidance(eval_environment)
        if reminder is not None:
            request_context.add_user_prompt_blocks(reminders=[reminder])
    add_goal_prompt_blocks(request_context, snapshot=snapshot)
    request_context.goal_unattended = True
    if goal_autonomy(snapshot.goal.extra_metadata) == "autonomous":
        request_context.tool_approval_policies = {"never": sorted(OUTBOUND_ACTION_TOOL_NAMES)}
    return GoalFollowUpContext(
        snapshot=snapshot,
        request_context=request_context,
    )
