"""Prepare artifact content candidates; the artifact owner validates and commits them."""

from __future__ import annotations

from copy import deepcopy
from typing import Annotated, Literal

import jsonpatch
from jsonpointer import JsonPointer, JsonPointerException
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, TypeAdapter

from framework.artifacts.defaults import artifact_server_managed_content_keys, is_llm_authored_artifact_type
from framework.artifacts.json_contract import canonical_json_bytes
from framework.artifacts.report_charts import elide_chart_rows, restore_chart_rows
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


def _json_patch_test_matches(left: JsonValue, right: JsonValue) -> bool:
    # RFC 6902 compares numbers numerically, but booleans must remain distinct, including in containers.
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_patch_test_matches(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_patch_test_matches(a, b) for a, b in zip(left, right, strict=True))
    return left == right


def apply_artifact_content_patch(content: dict[str, JsonValue], patch: ArtifactContentPatch) -> dict[str, JsonValue]:
    """Stage the entire batch on an isolated content document or reject it unchanged."""
    # Tool execution serializes nested parameter models to their declared JSON shape.
    patch = TypeAdapter(ArtifactContentPatch).validate_python(patch)
    # Repeated copy operations can otherwise amplify a tiny request exponentially before owner validation.
    max_candidate_bytes = max(2_000_000, 2 * len(canonical_json_bytes(content)))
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
                if not _json_patch_test_matches(JsonPointer(operation.path).resolve(candidate), operation.value):
                    raise ValueError("test did not match the saved value")
            else:
                candidate = jsonpatch.apply_patch(candidate, [operation.model_dump(by_alias=True)], in_place=True)
        except (ValueError, TypeError, KeyError, IndexError, jsonpatch.JsonPatchException, JsonPointerException) as exc:
            # Values may contain secrets or large content; identify the operation, not its payload.
            reason = (
                str(exc) if isinstance(operation, ExactTextEdit) and isinstance(exc, ValueError) else type(exc).__name__
            )
            raise ValueError(f"Patch operation {index + 1} at {operation.path!r} rejected: {reason}.") from exc
        if len(canonical_json_bytes(candidate)) > max_candidate_bytes:
            raise ValueError("Patch candidate exceeds its staging budget; use a smaller change.")
    if not isinstance(candidate, dict):
        raise ValueError("Artifact content must remain a JSON object.")
    return candidate


def editable_artifact_content(artifact_type: str, content: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Expose only the document the agent may edit; the owner retains managed fields."""
    managed = (
        artifact_server_managed_content_keys(artifact_type) if is_llm_authored_artifact_type(artifact_type) else ()
    )
    editable = {key: value for key, value in content.items() if key not in managed}
    body = editable.get("content")
    if artifact_type == "report" and isinstance(body, str):
        # Chart rows stay in the saved document, out of the agent's context.
        editable["content"] = elide_chart_rows(body)
    return editable


def edited_artifact_content(
    artifact_type: str, saved: dict[str, JsonValue], edited: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    """Map the agent's edit of the editable view back onto saved content (restoring elided chart rows)."""
    saved_body = saved.get("content")
    edited_body = edited.get("content")
    if artifact_type == "report" and isinstance(saved_body, str) and isinstance(edited_body, str):
        return {**edited, "content": restore_chart_rows(saved_body, edited_body)}
    return edited
