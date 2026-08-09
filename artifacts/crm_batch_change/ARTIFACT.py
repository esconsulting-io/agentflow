from typing import Any

from artifacts.crm_batch_change.schema import CrmBatchChangeContent
from framework.artifacts import ArtifactBackendActionRoute, StateAction, ToolAction, artifact
from tools.records.batch_contract import BATCH_APPLY_LEASE_TIMEOUT_SECONDS, BATCH_MIN_ITEMS


@artifact(
    artifact_type="crm_batch_change",
    label="Batch CRM update",
    icon="table_cells",
    description=(
        "Proposed updates to two or more Syncly accounts, contacts, or opportunities, shown as one editable review "
        "before the batch write runs."
    ),
    content_schema=CrmBatchChangeContent,
    requires_review=True,
    review_resolves_on=["applied", "discarded"],
    display_mode="inline",
    actions={
        "applied": StateAction(timestamp_key="applied_at"),
        "discarded": StateAction(timestamp_key="discarded_at"),
    },
    backend_actions=("apply", "discard"),
    backend_action_routes={
        "apply": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/crm-batch-change/apply"),
        "discard": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/review/discard"),
    },
    server_managed_state_keys=("batch_result",),
    tool_actions={
        "apply": ToolAction(
            tool_names=("get_record", "batch_update_records"),
            completed_state="applied",
            in_progress_state="applying",
            lease_timeout_seconds=BATCH_APPLY_LEASE_TIMEOUT_SECONDS,
        )
    },
    agent=["MainAgent", "RecordsAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    object_type = content.get("object_type")
    records = content.get("records")
    if (
        object_type not in {"accounts", "contacts", "opportunities"}
        or not isinstance(records, list)
        or len(records) < BATCH_MIN_ITEMS
    ):
        return {"title": "Batch CRM update", "subtitle": "Review required"}

    field_count = 0
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("changes"), list):
            return {"title": "Batch CRM update", "subtitle": "Review required"}
        field_count += len(record["changes"])
    return {
        "title": f"Update {len(records)} {object_type}",
        "subtitle": f"{field_count} field changes",
    }
