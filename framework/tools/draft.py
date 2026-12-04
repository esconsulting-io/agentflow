"""Canonical reviewed content contract for generated JavaScript tool drafts."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator

from framework.artifacts.state_models import ArtifactStreamStatus
from framework.icons.contracts import IconSelection
from framework.security.redaction import redact_text
from framework.tools.draft_preview import ToolDraftPreviewReceipt
from framework.tools.sandbox.deno_discover import DenoValidationUnavailable
from framework.tools.sandbox.registration import (
    DenoToolRegistrationError,
    resolve_deno_tool_registration,
)


class ToolDraftContent(BaseModel):
    """One editable tool definition before it is registered in the catalog."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9_]*$")
    description: str = Field(min_length=1, max_length=4000)
    function_code: str = Field(min_length=1, max_length=50_000)
    args_schema: dict[str, Any]
    tags: list[str] = Field(default_factory=list)
    group: str | None = Field(default=None, max_length=128)
    icon: IconSelection | None = Field(default=None, min_length=1, max_length=100)
    approval_required: StrictBool = True
    sandbox_mode: Literal["deno"] = "deno"
    export_name: str = Field(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9_]*$")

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

    preview: ToolDraftPreviewReceipt | None = None
    stream_status: ArtifactStreamStatus | None = None
    created: StrictBool = False
    created_at: str | None = None
    tool_id: str | None = None
    assigned: StrictBool = False
    discarded: StrictBool = False
    discarded_at: str | None = None


class ToolDraftGenerationError(ValueError):
    """Safe, user-facing explanation for a generated draft that cannot be reviewed."""

    def __init__(self, message: str, *, failure_code: str = "invalid_draft") -> None:
        super().__init__(message)
        self.failure_code = failure_code


class ToolDraftValidationUnavailableError(RuntimeError):
    """Draft checking infrastructure is unavailable; changing generated code cannot fix it."""


def validate_generated_tool_draft(content: dict[str, Any]) -> None:
    """Check generated output without executing code or registering a tool.

    Deno discovery is blocking; async callers must run this outside the event loop.
    Editable draft persistence keeps its shape-only contract so users can still save
    intermediate edits. Generation must additionally satisfy registration.
    """
    try:
        draft = ToolDraftContent.model_validate(content)
    except ValidationError as exc:
        issues = "; ".join(
            f"{'.'.join(str(item) for item in error['loc'])}: {redact_text(error['msg'])}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise ToolDraftGenerationError(f"Invalid tool draft: {issues}") from exc
    try:
        resolve_deno_tool_registration(
            name=draft.name,
            description=draft.description,
            function_code=draft.function_code,
            sandbox_mode=draft.sandbox_mode,
            export_name=draft.export_name,
            args_schema=draft.args_schema,
            single_export=True,
        )
    except DenoValidationUnavailable as exc:
        raise ToolDraftValidationUnavailableError(str(exc)) from exc
    except DenoToolRegistrationError as exc:
        # Never expose Deno diagnostics: they can include source code and local paths.
        raise ToolDraftGenerationError(exc.safe_message, failure_code=exc.failure_code) from exc


__all__ = ["ToolDraftContent", "ToolDraftState", "ToolDraftGenerationError", "validate_generated_tool_draft"]
