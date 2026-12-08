from __future__ import annotations

import asyncio
from typing import Any

from framework.artifacts import ContentEditAction, StateAction, artifact
from framework.artifacts.authored_content import AuthoredArtifactContent
from framework.tools.draft import ToolDraftContent, ToolDraftState, validate_generated_tool_draft


async def _prepare_authored(
    content: dict[str, Any], _previous: dict[str, Any] | None, _author: AuthoredArtifactContent
) -> dict[str, Any]:
    """Check the generated tool without executing or registering it (Deno discovery blocks)."""
    await asyncio.to_thread(validate_generated_tool_draft, content)
    return content


@artifact(
    required_skills=("tool-authoring",),
    name="draft_tool",
    label="Tool draft",
    icon="code_bracket",
    description="A reviewable, editable JavaScript tool draft awaiting explicit registration from Settings.",
    content_schema=ToolDraftContent,
    server_managed_state_keys=("created", "created_at", "tool_id", "assigned", "preview"),
    state_schema=ToolDraftState,
    authored_content_preparer=_prepare_authored,
    parse_error_message="The generated tool details are not valid JSON.",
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
    agent=["ResourceAuthorAgent", "AgentflowDesigner"],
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
