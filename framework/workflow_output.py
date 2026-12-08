"""Durable contract for materializing workflow agent results."""

from __future__ import annotations

import json
from typing import Any, Literal, TypedDict, cast

from framework.artifacts.json_contract import reject_non_json_constant

WORKFLOW_OUTPUT_METADATA_KEY = "workflow_output"
WORKFLOW_OUTPUT_VERSION = 1

WorkflowOutputKind = Literal["text", "json"]
WorkflowOutput = str | dict[str, Any]


class WorkflowOutputMetadata(TypedDict):
    version: Literal[1]
    kind: WorkflowOutputKind


def build_workflow_output_metadata(response_format: dict[str, Any] | None) -> WorkflowOutputMetadata:
    """Describe how a persisted final assistant response becomes workflow data."""
    kind: WorkflowOutputKind = "json" if response_format is not None else "text"
    return {
        "version": WORKFLOW_OUTPUT_VERSION,
        "kind": kind,
    }


def _workflow_output_kind(extra_metadata: dict[str, Any] | None) -> WorkflowOutputKind | None:
    if not isinstance(extra_metadata, dict) or WORKFLOW_OUTPUT_METADATA_KEY not in extra_metadata:
        return None
    marker = extra_metadata[WORKFLOW_OUTPUT_METADATA_KEY]
    if (
        not isinstance(marker, dict)
        or set(marker) != {"version", "kind"}
        or marker.get("version") != WORKFLOW_OUTPUT_VERSION
        or marker.get("kind") not in {"text", "json"}
    ):
        raise ValueError("Persisted workflow output contract is invalid.")
    return cast(WorkflowOutputKind, marker["kind"])


def materialize_workflow_output(
    *,
    assistant_message: str,
    final_response_content: str,
    final_response_metadata: dict[str, Any] | None,
) -> WorkflowOutput:
    """Return the semantic workflow value without changing transcript text."""
    kind = _workflow_output_kind(final_response_metadata)
    if kind in {None, "text"}:
        return assistant_message
    try:
        output = json.loads(final_response_content, parse_constant=reject_non_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError("Persisted workflow output is not valid JSON.") from exc
    if not isinstance(output, dict):
        raise ValueError("Persisted workflow output is not a JSON object.")
    return output
