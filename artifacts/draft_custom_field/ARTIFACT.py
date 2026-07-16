from typing import Any

from artifacts.draft_custom_field.schema import DraftCustomFieldContent
from framework.artifacts import StateAction, ToolAction, artifact


@artifact(
    artifact_type="draft_custom_field",
    label="Custom field draft",
    icon="table_cells",
    description="A proposed Syncly custom field awaiting user confirmation.",
    content_schema=DraftCustomFieldContent,
    requires_review=True,
    review_resolves_on=["created", "discarded"],
    display_mode="inline",
    actions={
        "created": StateAction(timestamp_key="created_at"),
        "discarded": StateAction(timestamp_key="discarded_at"),
    },
    backend_actions=("create", "discard"),
    tool_actions={
        "create": ToolAction(
            tool_names=("create_custom_field",),
            completed_state="created",
            in_progress_state="creating",
        )
    },
    agent=["MainAgent", "RecordsAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    object_type = str(content.get("object_type") or "record")
    object_label = object_type[:-1] if object_type.endswith("s") else object_type
    label = str(content.get("label") or "custom field")
    subtitle = str(content.get("field_type") or "field")
    if content.get("options"):
        subtitle = f"{subtitle} · {len(content['options'])} options"
    return {
        "title": f"New {object_label} field: {label}",
        "subtitle": subtitle,
    }
