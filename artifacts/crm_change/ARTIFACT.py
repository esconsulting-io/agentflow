from typing import Any

from artifacts.crm_change.schema import CrmChangeContent
from framework.artifacts import ArtifactBackendActionRoute, StateAction, ToolAction, artifact


@artifact(
    artifact_type="crm_change",
    label="CRM change",
    icon="table_cells",
    description=(
        "A proposed create, update, or delete of one Syncly account, contact, or opportunity, shown as a "
        "reviewable diff the user confirms or discards."
    ),
    content_schema=CrmChangeContent,
    requires_review=True,
    review_resolves_on=["applied", "discarded"],
    display_mode="inline",
    actions={
        "applied": StateAction(timestamp_key="applied_at"),
        "discarded": StateAction(timestamp_key="discarded_at"),
    },
    backend_actions=("apply", "discard"),
    backend_action_routes={
        "apply": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/crm-change/apply"),
        "discard": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/review/discard"),
    },
    server_managed_state_keys=("applied_record_id", "writeback_status", "writeback_target_crms"),
    tool_actions={
        "apply": ToolAction(
            tool_names=("get_record", "create_record", "update_record", "delete_record"),
            completed_state="applied",
            in_progress_state="applying",
        )
    },
    agent=["MainAgent", "RecordsAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    operation = content.get("operation")
    verb = {"create": "Create", "update": "Update", "delete": "Delete"}.get(operation, "CRM change")
    object_type = str(content.get("object_type") or "record")
    object_label = object_type[:-1] if object_type.endswith("s") else object_type
    record_name = str(content.get("record_name") or "record")
    subtitle_bits: list[str] = []
    if content.get("changes"):
        subtitle_bits.append(f"{len(content['changes'])} field(s)")
    return {
        "title": f"{verb} {object_label}: {record_name}",
        "subtitle": " · ".join(subtitle_bits) or str(operation or "review required"),
    }
