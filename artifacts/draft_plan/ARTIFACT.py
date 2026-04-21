from typing import Any

from framework.artifacts import artifact


@artifact(
    type="draft_plan",
    label="Plan",
    icon="checklist",
    streaming_status="Planning",
    description="A multi-step plan the agent has produced for review.",
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    # No LLM-emitted teaching — this artifact is produced by the planning
    # capability, not via an XML tag the LLM writes.
    steps = content.get("steps", [])
    return {
        "title": content.get("title") or content.get("original_query", "?"),
        "step_count": len(steps),
        "step_names": [s.get("content", "?") for s in steps if isinstance(s, dict)][:5],
    }
