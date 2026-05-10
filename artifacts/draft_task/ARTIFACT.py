from typing import Any

from framework.artifacts import StateAction, artifact


@artifact(
    artifact_type="draft_task",
    label="Task",
    icon="checklist",
    actions={"created": StateAction(timestamp_key="created_at")},
    requires_review=True,
    review_resolves_on=["created"],
    in_progress_status="Composing",
    description="A task draft the user can review, edit, and save.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Task Draft:**
    `<draft_task>{"name":"...","description":"...","dueAt":"ISO","priority":"medium","assignees":[{"userId":"...","email":"..."}],"record":{"id":"...","name":"...","type":"account"}}</draft_task>`
    Required: name. Optional: description, dueAt, priority, assignees, record.
    If `record` is included, `record.id` is required.
    The user can review, edit, and save the task.
    Use this only for a normal task the user or team should track.
    Do not use `<draft_task>` when the request is for the agent to wake this conversation later, follow up at a specific time, or run on a recurring cadence; use `<draft_scheduled_task>` instead.
    To revise: add `id="art_xxx"` attribute.
    """
    assignees = content.get("assignees") or []
    desc = content.get("description")
    name = content.get("name") or "Untitled task"
    due_at = content.get("dueAt") or None
    return {
        "title": name,
        "subtitle": f"Due {due_at}" if due_at else None,
        "name": name,
        "due_at": due_at,
        "priority": content.get("priority") or "medium",
        "assignee_count": len(assignees) if isinstance(assignees, list) else 0,
        "description_preview": desc[:200] if isinstance(desc, str) else None,
    }
