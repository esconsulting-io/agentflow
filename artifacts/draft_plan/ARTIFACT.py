from typing import Any

from framework.artifacts import artifact


@artifact(
    artifact_type="draft_plan",
    label="Plan",
    icon="checklist",
    in_progress_status="Planning",
    description="A multi-step plan for user review, produced by the planning capability tool; the model never authors its XML.",
    auto_open="on_output",
    supports_streaming=False,
    progress_update_interval_bytes=24,
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """
    **Plan:** Do not emit `<draft_plan>` directly. This artifact is produced only by the planning capability's private
    stream after the agent decides to create a user-reviewable plan.

    Use the planning capability path for plans; do not hand-author plan XML, JSON, or cache refs in assistant text.
    """
    # The planning capability privately streams strict JSON through the shared
    # artifact middleware. The main agent is not taught to author this tag.
    steps = content.get("steps", [])
    title = content.get("title") or content.get("original_query") or "Plan"
    step_count = len(steps)
    return {
        "title": title,
        "subtitle": f"{step_count} step{'s' if step_count != 1 else ''}" if step_count else None,
        "step_count": step_count,
        "step_names": [s.get("content", "?") for s in steps if isinstance(s, dict)][:5],
    }
