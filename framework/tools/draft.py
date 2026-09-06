"""Canonical reviewed content contract for generated JavaScript tool drafts."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from framework.artifacts.state_models import ArtifactStreamStatus

_EXPORTED_FUNCTION_RE = re.compile(
    r"\bexport\s+(?:(?:async\s+)?function\s+([a-z][a-z0-9_]*)\s*\(|"
    r"(?:const|let)\s+([a-z][a-z0-9_]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[a-z][a-z0-9_]*)\s*=>)"
)
_EXPORTED_DECLARATION_RE = re.compile(r"\bexport\s+(?:(?:async\s+)?function|const|let|var|class)\b")


class ToolDraftContent(BaseModel):
    """One editable tool definition before it is registered in the catalog."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9_]*$")
    description: str = Field(min_length=1, max_length=4000)
    function_code: str = Field(min_length=1, max_length=50_000)
    args_schema: dict[str, Any]
    tags: list[str] = Field(default_factory=list)
    group: str | None = Field(default=None, max_length=128)
    require_approval: StrictBool = False
    sandbox_mode: Literal["deno"] = "deno"
    export_name: str = Field(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9_]*$")

    @field_validator("function_code")
    @classmethod
    def validate_javascript_source(cls, value: str, info) -> str:
        exports = [match.group(1) or match.group(2) for match in _EXPORTED_FUNCTION_RE.finditer(value)]
        if len(exports) != 1:
            raise ValueError("function_code must export exactly one JavaScript function")
        declarations = _EXPORTED_DECLARATION_RE.findall(value)
        if len(declarations) != 1:
            raise ValueError("function_code may export only the tool function")
        name = info.data.get("name")
        if name and exports[0] != name:
            raise ValueError("function_code export must match name")
        return value

    @field_validator("export_name")
    @classmethod
    def validate_export_name(cls, value: str, info) -> str:
        if info.data.get("name") and value != info.data["name"]:
            raise ValueError("export_name must match name")
        return value

    @field_validator("args_schema")
    @classmethod
    def validate_args_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        if value.get("type") != "object":
            raise ValueError("args_schema.type must be 'object'")
        if not isinstance(value.get("properties"), dict):
            raise ValueError("args_schema.properties must be an object")
        required = value.get("required", [])
        if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
            raise ValueError("args_schema.required must be a list of strings")
        return value


class ToolDraftState(BaseModel):
    """Lifecycle state for a reviewed JavaScript tool draft."""

    model_config = ConfigDict(extra="forbid")

    stream_status: ArtifactStreamStatus | None = None
    created: StrictBool = False
    created_at: str | None = None
    tool_id: str | None = None
    assigned: StrictBool = False
    discarded: StrictBool = False
    discarded_at: str | None = None


__all__ = ["ToolDraftContent", "ToolDraftState"]
