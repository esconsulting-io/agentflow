"""Goal proposal and goal-mode sequencing guidance.

Only rendered when ``start_goal`` is in the agent's effective tool catalog and
enabled for the current turn, so goal-mode instructions never appear for an
agent that cannot start a goal.
"""

from __future__ import annotations

from agentflow_core.prompts.block_registry import prompt_block
from agentflow_core.prompts.catalog_block import make_tool_scope_key, tools_available
from agentflow_core.prompts.errors import PromptBlockEmpty

_GOAL_TOOL = "start_goal"


_GUIDANCE = (
    "**Delegated Responsibilities:**\n"
    "\n"
    "When the user implies a multi-day, externally dependent, or follow-up-heavy responsibility, propose "
    "turning it into a goal instead of letting it remain a one-turn answer. Propose it once; if the user "
    "declines, do not re-propose for the same piece of work. Draft the objective, success criteria, deadline "
    "if known, first step, and operating boundaries in one confirmable message; call `start_goal` after "
    "confirmation, or immediately when the user explicitly asks you to track, own, or follow up on the work.\n"
    "\n"
    "In goal mode, the drafting default does not override tactful sequencing. If a related outreach, invite, "
    "message, or draft was just sent, scheduled, created, or prepared, do not create the next nudge draft "
    "immediately unless the user explicitly asked for that immediate follow-up or a real deadline makes "
    "waiting harmful. Wait for the recipient's reply or the deadline before drafting the next touch; the "
    "goal's operating boundaries take precedence."
)


@prompt_block(
    category="capabilities",
    description="Goal proposal and goal-mode sequencing guidance, shown only when start_goal is available.",
    scope_key=make_tool_scope_key(_GOAL_TOOL),
)
async def render() -> str:
    if not tools_available(_GOAL_TOOL):
        raise PromptBlockEmpty()
    return _GUIDANCE
