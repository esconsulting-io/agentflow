from __future__ import annotations

from typing import Any

from framework.artifacts import ContentEditAction, StateAction, artifact
from framework.tools.draft import ToolDraftContent, ToolDraftState


@artifact(
    required_skills=("tool-authoring",),
    name="draft_tool",
    label="Tool draft",
    icon="code_bracket",
    description="A reviewable, editable JavaScript tool draft awaiting explicit registration from Settings.",
    content_schema=ToolDraftContent,
    state_schema=ToolDraftState,
    content_edit_action=ContentEditAction(
        summarizer=lambda previous, updated: "User edited the tool draft." if previous != updated else None,
    ),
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
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"title": "Tool draft", "subtitle": None, "details": None, "preview": ""}
    return {
        "title": content["name"],
        "subtitle": content["description"],
        "details": "Requires approval" if content.get("approval_required") else None,
        "preview": content["function_code"][:400],
    }
