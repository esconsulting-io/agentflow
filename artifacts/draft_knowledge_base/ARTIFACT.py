from typing import Any

from framework.artifacts import ContentEditAction, StateAction, artifact
from framework.services.resource_drafts import KnowledgeBaseDraftContent, ResourceDraftState


@artifact(
    required_skills=("resource-authoring",),
    name="draft_knowledge_base",
    label="Knowledge base draft",
    icon="book",
    description="A reviewable, editable knowledge base definition awaiting creation.",
    content_schema=KnowledgeBaseDraftContent,
    state_schema=ResourceDraftState,
    server_managed_state_keys=(
        "created",
        "created_at",
        "agent_id",
        "guardrail_id",
        "knowledge_base_id",
        "job_id",
        "assigned",
    ),
    content_edit_action=ContentEditAction(
        summarizer=lambda previous, updated: "User edited the knowledge base draft." if previous != updated else None,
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
    definition = content.get("definition", {})
    return {
        "title": definition.get("label") or definition.get("name") or "Knowledge base draft",
        "subtitle": definition.get("description"),
        "details": None,
        "preview": definition.get("policy", definition.get("description", "")),
    }
