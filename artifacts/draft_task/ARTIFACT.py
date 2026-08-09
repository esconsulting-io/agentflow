from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts import StateAction, artifact


class DraftTaskAssignee(BaseModel):
    model_config = ConfigDict(extra="allow")

    userId: str | None = Field(default=None, description="Application user id for the assignee.")
    firstName: str | None = None
    lastName: str | None = None
    email: str | None = None


class DraftTaskRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str | None = Field(default=None, description="Linked CRM record id.")
    name: str | None = None
    type: str | None = None


class DraftTaskContent(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None = Field(default=None, description="Task title.")
    description: str | None = None
    dueAt: str | None = Field(default=None, description="ISO datetime for the task due date.")
    priority: Literal["high", "medium", "low"] | None = None
    assignees: list[DraftTaskAssignee] | None = None
    record: DraftTaskRecord | None = None


@artifact(
    artifact_type="draft_task",
    label="Task",
    icon="checklist",
    actions={"created": StateAction(timestamp_key="created_at")},
    content_schema=DraftTaskContent,
    requires_review=True,
    review_resolves_on=["created"],
    in_progress_status="Composing",
    new_agent_order=60,
    description="A single task draft the user can review, edit, and save. Emit <draft_task> for a normal trackable task, not for waking the conversation later or scheduling recurring work; load the spec for the field contract.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Task Draft:**
    `<draft_task>{"name":"...","description":"...","dueAt":"ISO","priority":"medium","assignees":[{"userId":"...","email":"..."}],"record":{"id":"...","name":"...","type":"Account"}}</draft_task>`
    Required: name. Optional: description, dueAt, priority, assignees, record.
    If `record` is included, `record.id` and canonical `record.type` are required.
    The user can review, edit, and save the task.
    Use this only for a normal task the user or team should track.
    Do not use `<draft_task>` when the request is for the agent to wake this conversation later, follow up at a specific time, or run on a recurring cadence; use goal wait tools for active goals or `create_automation` for future automated work.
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
