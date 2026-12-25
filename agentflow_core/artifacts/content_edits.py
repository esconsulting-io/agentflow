"""Prepare artifact content candidates; the artifact owner validates and commits them."""

from __future__ import annotations

from copy import deepcopy
from typing import Annotated, Literal

import jsonpatch
from jsonpointer import JsonPointer, JsonPointerException
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, TypeAdapter

from agentflow_core.artifacts.dataset_views import dataset_view_name
from agentflow_core.artifacts.defaults import (
    artifact_read_only_content_keys,
    get_artifact_default,
    is_llm_authored_artifact_type,
)
from agentflow_core.artifacts.json_contract import canonical_json_bytes
from agentflow_core.utils.text_edits import replace_exact_text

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


def _json_patch_test_matches(left: object, right: object) -> bool:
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


_ARTIFACT_CONTENT_PATCH_ADAPTER = TypeAdapter(ArtifactContentPatch)


def apply_artifact_content_patch(content: dict[str, JsonValue], patch: ArtifactContentPatch) -> dict[str, JsonValue]:
    """Stage the entire batch on an isolated content document or reject it unchanged."""
    # Tool execution serializes nested parameter models to their declared JSON shape.
    patch = _ARTIFACT_CONTENT_PATCH_ADAPTER.validate_python(patch)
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
                replacement, _ = replace_exact_text(value, operation.old_text, operation.new_text)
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


def editable_artifact_content(name: str, content: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Expose only the document the agent may edit; the owner retains managed fields."""
    managed = artifact_read_only_content_keys(name) if is_llm_authored_artifact_type(name) else ()
    editable = {key: value for key, value in content.items() if key not in managed}
    if dataset_view_name(name, content) is not None:
        # Inline rows belong to the author. Cached snapshots retain their source and forecast constraints.
        dataset = editable.pop("dataset", None)
        if isinstance(dataset, dict) and dataset.get("source") is None:
            editable["rows"] = dataset["rows"]
    default = get_artifact_default(name)
    if default is not None and default.editable_content_view is not None:
        return default.editable_content_view.project(editable)
    return editable


def edited_artifact_content(
    name: str, saved: dict[str, JsonValue], edited: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    """Map the agent's edit of the editable view back onto saved content."""
    default = get_artifact_default(name)
    if default is not None and default.editable_content_view is not None:
        return default.editable_content_view.restore(saved, edited)
    return edited
