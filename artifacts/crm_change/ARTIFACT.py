import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from framework.artifacts import StateAction, artifact


class CrmFieldChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1)
    label: str | None = None
    old_value: Any | None = None
    new_value: Any | None = None

    @field_validator("field")
    @classmethod
    def validate_field(cls, value: str) -> str:
        if value.strip() != value:
            raise ValueError("field cannot contain surrounding whitespace")
        return value


class CrmChangeContent(BaseModel):
    """Reviewed CRM draft lifecycle.

    The agent emits this artifact and stops. The SPA confirms by directly running the matching approval-gated write
    tool with ``tool_approval_policies``; the confirm click is the approval. On success the SPA marks
    ``state.applied = true`` and records an ``applied`` action so future agent turns can see the write outcome.
    """

    model_config = ConfigDict(extra="forbid")

    operation: Literal["create", "update", "delete"]
    object_type: Literal["accounts", "contacts", "opportunities"]
    record_id: str | None = None
    record_name: str = Field(min_length=1)
    changes: list[CrmFieldChange] = Field(default_factory=list)
    target_crms: list[str] = Field(default_factory=list)

    @field_validator("changes", "target_crms", mode="before")
    @classmethod
    def parse_json_list_fields(cls, value: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

    @field_validator("record_id")
    @classmethod
    def validate_record_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value.strip() != value:
            raise ValueError("record_id cannot contain surrounding whitespace")
        return value

    @model_validator(mode="after")
    def validate_operation_contract(self) -> "CrmChangeContent":
        if self.operation == "create" and self.record_id is not None:
            raise ValueError("record_id must be omitted for create")
        if self.operation in {"update", "delete"} and not self.record_id:
            raise ValueError("record_id is required for update and delete")
        if self.operation in {"create", "update"} and not self.changes:
            raise ValueError("changes are required for create and update")
        if self.operation == "delete" and self.changes:
            raise ValueError("changes must be empty for delete")
        return self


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
    if content.get("target_crms"):
        subtitle_bits.append("syncs to " + ", ".join(content["target_crms"]))
    return {
        "title": f"{verb} {object_label}: {record_name}",
        "subtitle": " · ".join(subtitle_bits) or str(operation or "review required"),
    }
