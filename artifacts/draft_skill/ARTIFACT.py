from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, StrictBool

from framework.artifacts import ContentEditAction, StateAction, artifact
from framework.artifacts.state_models import ArtifactStreamStatus
from framework.models.skill_preview import SkillPreviewReceipt
from framework.skills.draft import SkillDraftContent


class DraftSkillState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_status: ArtifactStreamStatus | None = None
    created: bool = False
    created_at: str | None = None
    skill_id: str | None = None
    assigned: StrictBool = False
    discarded: bool = False
    discarded_at: str | None = None
    preview: SkillPreviewReceipt | None = None


def describe_user_skill_edit(previous: dict[str, Any], updated: dict[str, Any]) -> str | None:
    fields = ("name", "description", "tags", "required_tools", "frontmatter", "body", "files")
    changed = [field for field in fields if previous.get(field) != updated.get(field)]
    if not changed:
        return None
    return f"User edited the skill draft fields: {', '.join(changed)}."


@artifact(
    required_skills=("skill-authoring",),
    name="draft_skill",
    label="Skill draft",
    icon="book",
    description="A reviewable, editable AgentFlow skill draft awaiting explicit creation from Settings.",
    content_schema=SkillDraftContent,
    server_managed_state_keys=("created", "created_at", "skill_id", "assigned", "preview"),
    state_schema=DraftSkillState,
    content_edit_action=ContentEditAction(summarizer=describe_user_skill_edit),
    actions={
        "created": StateAction(timestamp_key="created_at"),
        "discarded": StateAction(timestamp_key="discarded_at"),
    },
    requires_review=True,
    review_resolves_on=["created", "discarded"],
    in_progress_status="Drafting",
    supports_streaming=False,
    auto_open="on_output",
    display_mode="panel",
    agent=["ResourceAuthorAgent", "AgentflowDesigner"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"title": "Skill draft", "subtitle": None, "details": None, "preview": ""}

    tags = content["tags"]
    files = content["files"]
    details = []
    if tags:
        details.append(f"{len(tags)} tags")
    if files:
        details.append(f"{len(files)} support files")
    return {
        "title": content["name"],
        "subtitle": content["description"],
        "details": " · ".join(details) or None,
        "preview": content["body"][:400],
    }
