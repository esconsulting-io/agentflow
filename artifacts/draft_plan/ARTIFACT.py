from typing import Any

from framework.artifacts import ContentEditAction, EditableContentView, artifact
from framework.artifacts.plans import DraftPlanContent, describe_user_plan_step_delta


def _describe_plan_edit(previous: dict[str, Any], updated: dict[str, Any]) -> str | None:
    previous_steps = previous.get("steps")
    updated_steps = updated.get("steps")
    if not isinstance(previous_steps, list) or not isinstance(updated_steps, list):
        return None
    return describe_user_plan_step_delta(previous_steps, updated_steps)


def _editable_plan(content: dict[str, Any]) -> dict[str, Any]:
    return {key: content[key] for key in ("title", "steps") if key in content}


def _restore_plan(saved: dict[str, Any], edited: dict[str, Any]) -> dict[str, Any]:
    if edited.keys() - {"title", "steps"}:
        raise ValueError("Edit only the plan title and steps; version is managed by the server.")
    return {
        **{key: value for key, value in saved.items() if key not in {"title", "steps"}},
        **edited,
        "version": saved["version"] + 1,
    }


@artifact(
    required_tools=("planning", "read_artifact", "update_artifact"),
    required_skills=("planning",),
    name="draft_plan",
    label="Plan",
    icon="checklist",
    in_progress_status="Planning",
    content_schema=DraftPlanContent,
    content_edit_action=ContentEditAction(summarizer=_describe_plan_edit),
    editable_content_view=EditableContentView(project=_editable_plan, restore=_restore_plan),
    description="A multi-step plan for user review, produced by the planning capability tool; the model never authors its XML.",
    auto_open="on_complete",
    supports_streaming=False,
    llm_authored=False,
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
    raw_steps = content.get("steps", [])
    steps = [step for step in raw_steps if isinstance(step, dict)] if isinstance(raw_steps, list) else []
    title = content.get("title") or content.get("original_query") or "Plan"
    return {
        "title": title,
        "step_count": len(steps),
        "preview": [
            f"[{step.get('status', 'unknown')}] {step.get('id', '?')}: {step.get('content', '?')}" for step in steps
        ],
    }
