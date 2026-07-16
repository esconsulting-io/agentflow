from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from framework.artifacts import StateAction, artifact
from framework.artifacts.html_safety import validate_html_canvas_document
from framework.artifacts.state_models import ArtifactStreamStatus

_VUE_TEMPLATE_PATTERN = re.compile(r"<template(?:\s|>)")


class DraftArtifactRendererContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_type_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z_][a-z0-9_]*$")
    component_source: str = Field(min_length=1, max_length=100_000)
    example_content: dict[str, JsonValue]
    preview_html: str

    @field_validator("component_source")
    @classmethod
    def _validate_component_source(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Vue component source must not be blank")
        if _VUE_TEMPLATE_PATTERN.search(value) is None:
            raise ValueError("Vue component source must include a template")
        return value

    @field_validator("preview_html")
    @classmethod
    def _validate_preview_html(cls, value: str) -> str:
        validate_html_canvas_document(value)
        return value


class DraftArtifactRendererState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_status: ArtifactStreamStatus | None = None
    submitted: bool = False
    submitted_at: str | None = None
    pull_request_url: str | None = None
    discarded: bool = False
    discarded_at: str | None = None


@artifact(
    artifact_type="draft_artifact_renderer",
    label="Artifact renderer draft",
    icon="code_bracket",
    description="A reviewable Vue renderer draft to use when a tenant administrator designs a custom artifact in Settings.",
    content_schema=DraftArtifactRendererContent,
    state_schema=DraftArtifactRendererState,
    actions={
        "submitted": StateAction(timestamp_key="submitted_at"),
        "discarded": StateAction(timestamp_key="discarded_at"),
    },
    requires_review=True,
    review_resolves_on=["submitted", "discarded"],
    in_progress_status="Designing",
    supports_streaming=False,
    auto_open="on_output",
    display_mode="panel",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"title": "Artifact renderer draft", "subtitle": None, "details": None}

    return {
        "title": content["artifact_type_id"],
        "subtitle": "Vue renderer draft",
        "details": None,
    }
