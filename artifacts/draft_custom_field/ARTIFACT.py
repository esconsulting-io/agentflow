import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from framework.artifacts import StateAction, artifact


class DraftCustomFieldContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object_type: Literal["accounts", "contacts", "opportunities"]
    label: str = Field(min_length=1)
    field_type: Literal["text", "number", "boolean", "date", "picklist", "multi_picklist"]
    field_kind: Literal["custom"] = "custom"
    description: str | None = None
    options: list[str] = Field(default_factory=list)
    rationale: str | None = None

    @field_validator("options", mode="before")
    @classmethod
    def parse_json_options(cls, value: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

    @model_validator(mode="after")
    def validate_options_for_field_type(self) -> "DraftCustomFieldContent":
        if self.field_type in {"picklist", "multi_picklist"} and not self.options:
            raise ValueError("picklist and multi_picklist fields require options")
        if self.field_type not in {"picklist", "multi_picklist"} and self.options:
            raise ValueError("options are only allowed for picklist and multi_picklist fields")
        return self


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
