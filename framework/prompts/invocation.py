"""Select the engine invocation instructions for the actual execution mode."""

from framework.execution.runtime_context import AgentInvocationMode
from framework.prompts.discovery import builtin_prompt_root

_ROOT = builtin_prompt_root() / "invocation"
_DIRECT = (_ROOT / "direct.md").read_text(encoding="utf-8").rstrip("\n")
_DELEGATED = (_ROOT / "delegated.md").read_text(encoding="utf-8").rstrip("\n")
_CHILD_DELEGATION = (_ROOT / "child_delegation.md").read_text(encoding="utf-8").rstrip("\n")


def invocation_overlay_parts(mode: AgentInvocationMode, *, has_children: bool, max_turns: int | None) -> list[str]:
    parts = [_CHILD_DELEGATION] if has_children else []
    if mode is AgentInvocationMode.DIRECT:
        parts.append(_DIRECT)
    else:
        turn_limit = f"You may use at most {max_turns} tool-calling turns.\n\n" if max_turns else ""
        parts.append(_DELEGATED.format(turn_limit=turn_limit))
    return parts
