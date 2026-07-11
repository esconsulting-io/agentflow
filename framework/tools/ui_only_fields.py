"""UI-only tool-result field stripping for the LLM-history boundary.

``model_council`` emits routing fields the frontend needs for inline cards +
sidebar re-open but the LLM never sees. These are stripped at the LLM-history
boundary only — the event stream and the persisted ``output_data`` keep the full
dict for timeline rehydration.

``planning``/``update_plan`` are NOT stripped: the ``artifact_id`` they return is
the plan's only handle, and ``update_plan`` needs the model to pass it back.

Both the live tool-execution path (``ToolExecutor``) and the conversation
history rebuild (``HistoryRebuilder``) strip via this single source of truth so
a resumed conversation feeds the model exactly the keys it saw live.
"""

from typing import Any

# UI-only fields the frontend needs for inline cards + sidebar re-open but
# the LLM doesn't.
_UI_ONLY_ARTIFACT_TOOLS: frozenset[str] = frozenset({"model_council"})
_UI_ONLY_RESULT_FIELDS: frozenset[str] = frozenset({"artifact_id", "artifact_type"})


def llm_facing_result(result: Any, tool_name: str | None) -> Any:
    """Drop UI-only routing fields before the tool result reaches the LLM."""
    if tool_name in _UI_ONLY_ARTIFACT_TOOLS and isinstance(result, dict):
        return {k: v for k, v in result.items() if k not in _UI_ONLY_RESULT_FIELDS}
    return result
