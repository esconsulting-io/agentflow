"""Strict contract for tenant-authored custom artifact definitions."""

from __future__ import annotations

import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from framework.artifacts.state_models import ArtifactStreamStatus

_FIELD_KEY_PATTERN = r"^[a-z_][a-z0-9_]*$"

CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY = "custom_artifact_authoring"
CUSTOM_ARTIFACT_DRAFT_TYPE = "draft_artifact_renderer"
CustomArtifactFieldKind = Literal["text", "metric", "status", "list"]


class CustomArtifactField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=64, pattern=_FIELD_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=100, pattern=r"\S")
    kind: CustomArtifactFieldKind


class CustomArtifactRenderSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: list[CustomArtifactField] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def validate_unique_keys(self) -> CustomArtifactRenderSpec:
        keys = [field.key for field in self.fields]
        if len(keys) != len(set(keys)):
            raise ValueError("render_spec field keys must be unique")
        return self


class CustomArtifactDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    render_spec: CustomArtifactRenderSpec
    example_content: dict[str, JsonValue]

    @model_validator(mode="after")
    def validate_example(self) -> CustomArtifactDefinition:
        validate_custom_artifact_content(self.render_spec, self.example_content)
        return self


class CustomArtifactAuthoringContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=1024)
    available: bool = Field(strict=True)

    @field_validator("label", "description")
    @classmethod
    def reject_surrounding_whitespace(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("must not include leading or trailing whitespace")
        return value


class CustomArtifactDraftState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_status: ArtifactStreamStatus | None = None
    saved: bool = False
    saved_at: str | None = None
    saved_artifact_id: UUID | None = None
    discarded: bool = False
    discarded_at: str | None = None


def validate_custom_artifact_content(
    render_spec: CustomArtifactRenderSpec,
    content: dict[str, JsonValue],
) -> None:
    expected = {field.key for field in render_spec.fields}
    actual = set(content)
    missing = sorted(expected - actual)
    unknown = sorted(actual - expected)
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing: {', '.join(missing)}")
        if unknown:
            details.append(f"unknown: {', '.join(unknown)}")
        raise ValueError(f"artifact content keys must exactly match render_spec ({'; '.join(details)})")

    for field in render_spec.fields:
        value = content[field.key]
        if field.kind == "list":
            if not isinstance(value, list) or not value:
                raise ValueError(f"artifact content field '{field.key}' must be a non-empty list of strings")
            if any(not isinstance(item, str) or not item.strip() for item in value):
                raise ValueError(f"artifact content field '{field.key}' must contain only non-empty strings")
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"artifact content field '{field.key}' must be a non-empty string")


def build_custom_artifact_teaching_prompt(
    *,
    name: str,
    label: str,
    description: str,
    render_spec: CustomArtifactRenderSpec,
    example_content: dict[str, JsonValue],
) -> str:
    field_lines = []
    for field in render_spec.fields:
        value_type = "array of strings" if field.kind == "list" else "string"
        field_lines.append(f"- `{field.key}` ({value_type}): {field.label}")

    example_json = json.dumps(example_content, indent=2, ensure_ascii=False)
    fields = "\n".join(field_lines)
    return f"""# {label}

{description}

Use this artifact when the user needs the finished result described above. Emit exactly one `<{name}>` artifact
whose body is a JSON object with exactly these fields:

{fields}

Example:

```xml
<{name}>
{example_json}
</{name}>
```

Do not add, omit, rename, or change the type of any field. Use only information supported by the conversation and
available context. If required information is unavailable, say so explicitly in that field instead of inventing it.
"""


__all__ = [
    "CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY",
    "CUSTOM_ARTIFACT_DRAFT_TYPE",
    "CustomArtifactAuthoringContext",
    "CustomArtifactDefinition",
    "CustomArtifactDraftState",
    "CustomArtifactField",
    "CustomArtifactFieldKind",
    "CustomArtifactRenderSpec",
    "build_custom_artifact_teaching_prompt",
    "validate_custom_artifact_content",
]
