"""Transient turn-budget note for the closing tool-calling requests of a run.

A run learns its turn limit up front from the cache-stable invocation overlay in the system prompt
(``framework.prompts.invocation``). A note whose text changes per request rewrites part of every tool-loop request
that provider adapters cache (Anthropic folds it into the trailing user content; adapters that hoist system messages
move it into the system prefix), so it would cost cache reads on every request. The note is therefore sent only where
it changes what the model should do: within ``TURN_BUDGET_WARNING_REMAINING_TURNS`` of the
limit, and on the second request of a run whose limit differs from the one the system prompt states. It is never
sent on a run's first request, on a request that offers no tools, or on the forced-final request. It is appended at
the tail of history and removed after its request, so it never reaches stored history.
"""

from typing import Any

from config.agent_execution import TURN_BUDGET_WARNING_REMAINING_TURNS
from framework.agents._models import _RunState
from framework.context.message_roles import ACTIVE_TURN_RUNTIME_CONTEXT_KEY, MessageRole
from framework.model_requests.message_seq import SEQ_KEY
from framework.models.call_overrides import LLMCallOverrides
from framework.models.executable import ExecutionContext
from framework.models.turn_budget import TurnBudget
from framework.observability.enhanced_logger import get_logger

logger = get_logger()

_TURN_BUDGET_NOTE_PREFIX = "Turn budget: "
_TURN_BUDGET_WRAP_UP_GUIDANCE = (
    " Prioritize completing the core of the request; batch any remaining independent "
    "tool calls into this turn, then deliver your reply."
)


def build_turn_budget_note(
    budget: TurnBudget, *, turn: int, tools_offered: bool, stated_max_turns: int
) -> dict[str, Any] | None:
    """Return the note for request ``turn`` of a run, or ``None`` when the request carries none.

    ``turn`` is the run's incremented round counter, so ``turn - 1`` rounds are already consumed and the remaining
    count includes the current request. ``stated_max_turns`` is the limit the system prompt states.
    """
    consumed = turn - 1
    if not budget.enabled or consumed <= 0 or not tools_offered:
        return None
    remaining = budget.remaining_turns(consumed)
    limit = budget.effective_max_turns
    restates_limit = limit != stated_max_turns
    within_threshold = remaining <= TURN_BUDGET_WARNING_REMAINING_TURNS
    if not within_threshold and not (restates_limit and consumed == 1):
        return None
    content = f"{_TURN_BUDGET_NOTE_PREFIX}{remaining} of {limit} tool-calling turns remain for this request."
    if restates_limit:
        content += f" The limit for this request is {limit}" + (
            f", not the {stated_max_turns} stated in the system prompt." if stated_max_turns > 0 else "."
        )
    content += (
        _TURN_BUDGET_WRAP_UP_GUIDANCE
        if within_threshold
        else " It is a ceiling, not a target; use what the task needs."
    )
    return {"role": MessageRole.SYSTEM, "content": content, ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True}


def append_turn_budget_note(
    context: ExecutionContext, run_state: _RunState, params: LLMCallOverrides, stated_max_turns: int
) -> dict[str, Any] | None:
    """Append this request's note to history and return it, or return ``None`` when it carries none."""
    note = build_turn_budget_note(
        run_state.turn_budget,
        turn=run_state.turn_state.turn,
        tools_offered=bool(run_state.tools) and params.tool_choice != "none",
        stated_max_turns=stated_max_turns,
    )
    if note is not None:
        context.conversation_history.append(note)
    return note


def remove_turn_budget_note(*, context: ExecutionContext, note: dict[str, Any] | None) -> None:
    """Remove the note, or an unsequenced copy of it, from history after its request."""
    if note is None:
        return
    history = context.conversation_history

    def _matches_note(message: dict[str, Any]) -> bool:
        content = message.get("content")
        return message is note or (
            message.get("role") == MessageRole.SYSTEM
            and SEQ_KEY not in message
            and message.get(ACTIVE_TURN_RUNTIME_CONTEXT_KEY) is True
            and isinstance(content, str)
            and content.startswith(_TURN_BUDGET_NOTE_PREFIX)
        )

    note_index = next((i for i, message in enumerate(history) if _matches_note(message)), None)
    if note_index is None:
        logger.warning(
            "Skipped turn-budget note cleanup because the temporary message was not found",
            event="agent.turn_budget.note_cleanup_skipped",
            data={"history_length": len(history)},
        )
        return
    history.pop(note_index)
