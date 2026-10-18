"""Prepare artifact content candidates; the artifact owner validates and commits them."""

from __future__ import annotations

from copy import deepcopy
from typing import Annotated, Literal

import jsonpatch
from jsonpointer import JsonPointer, JsonPointerException
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, TypeAdapter

from framework.artifacts.defaults import artifact_server_managed_content_keys, is_llm_authored_artifact_type
from framework.artifacts.json_contract import json_values_equal
from framework.utils.text_edits import replace_unique_text

ContentPath = Annotated[str, Field(strict=True, max_length=1024, pattern=r"^(?:/(?:[^~/]|~[01])*)*$")]


class _EditModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class JsonValueEdit(_EditModel):
    op: Literal["add", "replace", "test"]
    path: ContentPath
    value: JsonValue


class JsonRemoveEdit(_EditModel):
    op: Literal["remove"]
    path: ContentPath


class JsonTransferEdit(_EditModel):
    op: Literal["move", "copy"]
    path: ContentPath
    from_path: ContentPath = Field(alias="from")


class JsonContentPatch(_EditModel):
    format: Literal["json_patch"]
    operations: Annotated[list[JsonValueEdit | JsonRemoveEdit | JsonTransferEdit], Field(min_length=1, max_length=100)]


class ExactTextEdit(_EditModel):
    path: ContentPath
    old_text: Annotated[StrictStr, Field(min_length=1, max_length=100_000)]
    new_text: Annotated[StrictStr, Field(max_length=100_000)]


class TextContentPatch(_EditModel):
    format: Literal["text"]
    operations: Annotated[list[ExactTextEdit], Field(min_length=1, max_length=100)]


ArtifactContentPatch = Annotated[JsonContentPatch | TextContentPatch, Field(discriminator="format")]


def apply_artifact_content_patch(content: dict[str, JsonValue], patch: ArtifactContentPatch) -> dict[str, JsonValue]:
    """Stage the entire batch on an isolated content document or reject it unchanged."""
    # Tool execution serializes nested parameter models to their declared JSON shape.
    patch = TypeAdapter(ArtifactContentPatch).validate_python(patch)
    candidate = deepcopy(content)
    for index, operation in enumerate(patch.operations):
        try:
            if isinstance(operation, ExactTextEdit):
                pointer = JsonPointer(operation.path)
                value = pointer.resolve(candidate)
                if not isinstance(value, str):
                    raise ValueError("text edits require a string field")
                replacement = replace_unique_text(value, operation.old_text, operation.new_text)
                candidate = pointer.set(candidate, replacement)
            elif isinstance(operation, JsonValueEdit) and operation.op == "test":
                # Python equality conflates true and 1; JSON tests must not.
                if not json_values_equal(JsonPointer(operation.path).resolve(candidate), operation.value):
                    raise ValueError("test did not match the saved value")
            else:
                candidate = jsonpatch.apply_patch(candidate, [operation.model_dump(by_alias=True)], in_place=True)
        except (ValueError, TypeError, KeyError, IndexError, jsonpatch.JsonPatchException, JsonPointerException) as exc:
            # Values may contain secrets or large content; identify the operation, not its payload.
            reason = (
                str(exc) if isinstance(operation, ExactTextEdit) and isinstance(exc, ValueError) else type(exc).__name__
            )
            raise ValueError(f"Patch operation {index + 1} at {operation.path!r} rejected: {reason}.") from exc
    if not isinstance(candidate, dict):
        raise ValueError("Artifact content must remain a JSON object.")
    return candidate


def editable_artifact_content(artifact_type: str, content: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Expose only the document the agent may edit; the owner retains managed fields."""
    managed = (
        artifact_server_managed_content_keys(artifact_type) if is_llm_authored_artifact_type(artifact_type) else ()
    )
    return {key: value for key, value in content.items() if key not in managed}
