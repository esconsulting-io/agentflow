from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts import ContentEditAction, StateAction, artifact


class LinearOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    key: str | None = None
    email: str | None = None
    color: str | None = None
    type: str | None = None


class DraftLinearIssueContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    title: str = Field(min_length=1, max_length=1024)
    description: str | None = Field(default=None, max_length=100_000)
    team: LinearOption | None = None
    assignee: LinearOption | None = None
    priority: Literal["none", "urgent", "high", "medium", "low"] = "none"
    project: LinearOption | None = None
    status: LinearOption | None = None
    labels: list[LinearOption] = Field(default_factory=list, max_length=50)
    cycle: LinearOption | None = None
    due_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    estimate: int | None = Field(default=None, ge=0)


class DraftLinearIssueState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    created: bool = False
    created_at: str | None = None
    issue_id: str | None = None
    issue_identifier: str | None = None
    issue_url: str | None = None
    discarded: bool = False
    discarded_at: str | None = None


_EDIT_FIELDS = (
    "title",
    "description",
    "team",
    "assignee",
    "priority",
    "project",
    "status",
    "labels",
    "cycle",
    "due_date",
    "estimate",
)


def _display(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or value.get("key") or value.get("id") or "cleared")
    if isinstance(value, list):
        names = [_display(item) for item in value]
        return ", ".join(names) if names else "cleared"
    if value in (None, ""):
        return "cleared"
    text = str(value).replace("\n", " ")
    return text[:160] + ("..." if len(text) > 160 else "")


def describe_user_linear_issue_edit(previous: dict[str, Any], updated: dict[str, Any]) -> str | None:
    changes = [
        f"{field}: {_display(previous.get(field))} -> {_display(updated.get(field))}"
        for field in _EDIT_FIELDS
        if previous.get(field) != updated.get(field)
    ]
    if not changes:
        return None
    return "User edited Linear issue draft: " + "; ".join(changes)


@artifact(
    artifact_type="draft_linear_issue",
    label="Linear issue",
    icon="linear",
    actions={
        "created": StateAction(timestamp_key="created_at"),
        "discarded": StateAction(timestamp_key="discarded_at"),
    },
    content_schema=DraftLinearIssueContent,
    state_schema=DraftLinearIssueState,
    content_edit_action=ContentEditAction(summarizer=describe_user_linear_issue_edit),
    requires_review=True,
    review_resolves_on=["created", "discarded"],
    in_progress_status="Drafting",
    supports_streaming=False,
    auto_open="on_output",
    server_managed_state_keys=("created", "created_at", "issue_id", "issue_identifier", "issue_url"),
    description=(
        "A reviewable Linear issue draft with editable title, description, team, assignee, priority, project, "
        "status, labels, cycle, due date, and estimate. Emit it when the user wants to draft a Linear ticket "
        "before creating it."
    ),
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """Emit strict JSON inside `<draft_linear_issue>...</draft_linear_issue>`.

    Required: `version: 1` and `title`. All other fields are optional. Selected
    Linear objects use `{id, name}` plus optional display metadata. Prefer a
    concise title and useful Markdown description. Do not invent option IDs;
    leave optional selections unset when they have not been grounded. To revise
    an existing draft, include its artifact id on the XML tag.
    """
    title = content.get("title") or "Untitled Linear issue"
    team = content.get("team") if isinstance(content.get("team"), dict) else None
    project = content.get("project") if isinstance(content.get("project"), dict) else None
    return {
        "title": title,
        "subtitle": " · ".join(value for value in ((team or {}).get("name"), (project or {}).get("name")) if value)
        or None,
        "priority": content.get("priority") or "none",
        "assignee": (content.get("assignee") or {}).get("name") if isinstance(content.get("assignee"), dict) else None,
        "description_preview": (content.get("description") or "")[:500] or None,
    }
