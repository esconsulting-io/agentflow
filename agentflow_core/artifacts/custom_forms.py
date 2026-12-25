"""Validated submissions for forms declared by tenant-authored A2MDX."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, StrictStr
from pydantic.alias_generators import to_camel

from agentflow_core.artifacts.custom_renderer import custom_artifact_forms
from agentflow_core.database.base import ArtifactContentConflict

FORM_SUBMITTED_ACTION = "form_submitted"


class CustomFormSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)

    form_id: StrictStr = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")
    definition_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    # Echo the API's updated_at exactly: this is an opaque revision token.
    expected_updated_at: StrictStr = Field(min_length=1, max_length=128)
    context_path: list[StrictStr | StrictInt] = Field(default_factory=list, max_length=32)
    values: dict[str, JsonValue] = Field(max_length=20)


@dataclass(frozen=True, slots=True)
class PreparedFormSubmission:
    expected_updated_at: str
    summary: dict[str, JsonValue]


def prepare_form_submission(
    source: str, content: dict[str, JsonValue], summary: dict[str, JsonValue]
) -> PreparedFormSubmission:
    """Validate against the reviewed definition; derive question labels on the server."""
    submission = CustomFormSubmission.model_validate(summary)
    if hashlib.sha256(source.encode("utf-8")).hexdigest() != submission.definition_hash:
        raise ArtifactContentConflict("This form changed. Reload it before submitting.")
    form = custom_artifact_forms(source, content, tuple(submission.context_path)).get(submission.form_id)
    if form is None:
        raise ValueError("This artifact does not declare the submitted form")
    form.validate_values(submission.values)
    responses: list[JsonValue] = []
    for item in form.inputs:
        value = submission.values[item.id]
        response: dict[str, JsonValue] = {"input_id": item.id, "label": item.label, "value": value}
        if item.kind == "select" and isinstance(value, str) and value:
            response["display_value"] = item.options[value]
        responses.append(response)
    prepared_summary: dict[str, JsonValue] = {"form_id": form.id, "title": form.title, "responses": responses}
    if submission.context_path:
        prepared_summary["context_path"] = list(submission.context_path)
    return PreparedFormSubmission(expected_updated_at=submission.expected_updated_at, summary=prepared_summary)
