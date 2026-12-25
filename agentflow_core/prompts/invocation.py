"""Select the engine invocation instructions for the actual execution mode."""

from agentflow_core.content_paths import builtin_prompt_root
from agentflow_core.context.system_context import PromptPart
from agentflow_core.execution.runtime_context import AgentInvocationMode

_ROOT = builtin_prompt_root() / "invocation"
_DIRECT = (_ROOT / "direct.md").read_text(encoding="utf-8").rstrip("\n")
_DELEGATED = (_ROOT / "delegated.md").read_text(encoding="utf-8").rstrip("\n")
_CHILD_DELEGATION = (_ROOT / "child_delegation.md").read_text(encoding="utf-8").rstrip("\n")


def invocation_overlay_parts(mode: AgentInvocationMode, *, has_children: bool, max_turns: int) -> list[PromptPart]:
    """Select the overlays for ``mode``; a positive ``max_turns`` is stated as the run's tool-calling ceiling."""
    parts = [PromptPart("child_delegation", _CHILD_DELEGATION)] if has_children else []
    statement = (
        f"This request may use up to {max_turns} tool-calling turns. "
        "It is a ceiling, not a target; use what the task needs."
        if max_turns > 0
        else ""
    )
    if mode is AgentInvocationMode.DIRECT:
        text = _DIRECT.format(turn_limit=f"\n{statement}\n" if statement else "")
        parts.append(PromptPart("direct_invocation", text))
    else:
        text = _DELEGATED.format(turn_limit=f"{statement}\n\n" if statement else "")
        parts.append(PromptPart("delegated_invocation", text))
    return parts
