from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts import artifact
from framework.artifacts.action_specs import EventAction
from framework.artifacts.task_payloads import extract_task_uuids, normalize_tasks_table_payload

TaskUuid = Annotated[str, Field(pattern=r"^\S+$")]


class TasksTableContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    taskUuids: list[TaskUuid]
    title: str | None = None


class TaskActionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_uuid: str = Field(min_length=1)
    task_name: str | None = None


class TaskUpdatedSummary(TaskActionSummary):
    fields_changed: list[str] = Field(default_factory=list)


@artifact(
    artifact_type="tasks_table",
    label="Tasks",
    icon="checklist",
    description="A live, editable view of an existing set of tasks the user can inspect, edit, complete, create, or delete inline. Emit <tasks_table> with task UUIDs, or with a ref after an available task-list tool returns a cache_id; not for drafting a single new task (use draft_task); load the spec for the payload contract.",
    default_status="Loaded",
    in_progress_status="Loading",
    supports_streaming=False,
    display_mode="panel",
    # Events are per-event, not state transitions: each user mutation posts
    # to ``POST /artifacts/{id}/action`` with its own ``at``. ``EventAction``
    # routes them to the ``/action`` endpoint and away from the state-diff
    # action-event path.
    actions={
        "task_created": EventAction(summary_schema=TaskActionSummary),
        "task_updated": EventAction(summary_schema=TaskUpdatedSummary),
        "task_deleted": EventAction(summary_schema=TaskActionSummary),
    },
    content_schema=TasksTableContent,
    cache_ref_normalizer=normalize_tasks_table_payload,
    agent=["MainAgent", "TasksAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Tasks Table:**
    `<tasks_table ref="CACHE_ID" />` — emit after an available task-list tool returns a cache_id.
    `<tasks_table title="...">{"taskUuids":["uuid",...]}</tasks_table>` — emit when
    you already have the exact task UUIDs.
    Required for direct payload: taskUuids (array of existing task UUIDs). Optional: title.
    Use this to show the user a live, editable view of an existing set of tasks they care
    about — not for drafting a single new task (use `<draft_task>` for that). Each task
    renders as a row with priority, due date, assignees, and record; the user can edit
    fields, toggle completion, create new tasks, or delete inline. Their actions feed
    back as `<artifact_action>` events on the next turn so you can respond to what they did.
    To revise: add `id="art_xxx"` attribute.
    """
    task_uuids = extract_task_uuids(content)
    raw_title = content.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else "Tasks"
    count = len(task_uuids)
    return {
        "title": title,
        "subtitle": f"{count} task{'s' if count != 1 else ''}" if count else None,
        "count": count,
        "task_uuids": task_uuids,
    }
