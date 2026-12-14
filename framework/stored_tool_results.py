"""Encoding and provenance of tool results stored on execution parts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from framework.artifacts.child_drafts import ARTIFACT_PRIVATE_RESULT_METADATA_KEY, withhold_artifact_drafts
from framework.artifacts.markers import ARTIFACT_ID_PATTERN, split_artifact_markers
from framework.artifacts.result_preview import is_client_bounded_preview
from framework.citations.keys import CITATION_SOURCE_HINT_KEY
from framework.citations.source_result import CitationSourceResult, CitationSourceText
from framework.utils.serialization import safe_json_serialize

if TYPE_CHECKING:
    from framework.database.base import ConversationPartData


def unique_active_result_source(parts: Sequence[ConversationPartData]) -> ConversationPartData:
    """Recorded replacement/ambiguity is unavailable, never an absent cache alias."""
    active = [part for part in parts if part.replaced_at is None]
    if len(active) != 1:
        raise ValueError("has no unique active source")
    return active[0]


def complete_cached_result_value(part: ConversationPartData) -> tuple[Any, str, str]:
    """Read the natural value only from an active, completed execution response."""
    if (
        part.replaced_at is not None
        or part.status != "completed"
        or part.output_data is None
        or not isinstance(part.call_id, str)
        or not part.call_id
        or not isinstance(part.tool_name, str)
        or not part.tool_name
    ):
        raise ValueError("has no active complete source")
    value = tool_result_from_storage(part.output_data, metadata=part.extra_metadata)
    if is_client_bounded_preview(value):
        raise ValueError("was stored truncated; its complete data is unavailable")
    return value, part.tool_name, part.call_id


def historical_artifact_result_is_private(value: Any, part: ConversationPartData) -> bool:
    """Public readers must retain completed output's server-owned privacy provenance."""

    metadata = part.extra_metadata
    if ARTIFACT_PRIVATE_RESULT_METADATA_KEY in metadata:
        if type(metadata[ARTIFACT_PRIVATE_RESULT_METADATA_KEY]) is not bool:
            raise ValueError("Stored artifact-result privacy provenance must be a boolean")
        if metadata[ARTIFACT_PRIVATE_RESULT_METADATA_KEY] is True:
            return True
    return part.part_type in {"sub_agent_request", "sub_agent_response"} and (
        withhold_artifact_drafts(value, frozenset(), historical_snapshots=True) != value
    )


class ToolResultContractError(ValueError):
    """Raised when a reserved tool-result field violates its exact contract."""


def tool_result_artifact_ids(result: Any) -> list[str] | None:
    """Return the exact reserved artifact IDs, rejecting malformed values."""
    if not isinstance(result, dict) or "artifact_ids" not in result:
        return None
    artifact_ids = result["artifact_ids"]
    if not isinstance(artifact_ids, list) or not all(
        isinstance(artifact_id, str) and ARTIFACT_ID_PATTERN.fullmatch(artifact_id) for artifact_id in artifact_ids
    ):
        raise ToolResultContractError("artifact_ids must be a list of canonical art_ IDs")
    return artifact_ids


def tool_result_to_storage(result: Any) -> dict[str, Any] | None:
    """Encode a natural result in the execution row's object-valued output column."""
    if isinstance(result, dict):
        return dict(result)
    if isinstance(result, str):
        return {"result": result, "type": "string"}
    if result is not None:
        return {"result": safe_json_serialize(result), "type": "other"}
    return None


def tool_result_storage_metadata(result: Any) -> dict[str, Any]:
    """Mark JSON values and envelope-shaped business objects without changing their data."""
    metadata: dict[str, Any] = (
        {CITATION_SOURCE_HINT_KEY: result.source_hint}
        if isinstance(result, (CitationSourceResult, CitationSourceText))
        else {}
    )
    if isinstance(result, dict):
        if set(result) == {"result", "type"} and result.get("type") in ("string", "other"):
            metadata["tool_result_encoding"] = "object"
    elif result is not None and not isinstance(result, str):
        metadata["tool_result_encoding"] = "json"
    return metadata


def tool_result_from_storage(output_data: Any, *, metadata: dict[str, Any] | None = None) -> Any:
    """Decode persisted results using framework metadata, preserving unmarked historical rows."""
    encoding = metadata.get("tool_result_encoding") if metadata is not None else None
    if encoding == "object":
        if not isinstance(output_data, dict):
            raise ToolResultContractError("A stored object tool result must contain an object")
        return output_data
    is_envelope = isinstance(output_data, dict) and set(output_data) == {"result", "type"}
    if encoding == "json":
        if not is_envelope or output_data["type"] != "other":
            raise ToolResultContractError("A stored JSON tool result must contain its value envelope")
        return output_data["result"]
    if encoding is not None:
        raise ToolResultContractError(f"Unsupported tool-result encoding: {encoding!r}")
    if is_envelope and output_data.get("type") in ("string", "other") and isinstance(output_data.get("result"), str):
        return output_data["result"]
    return output_data


def sub_agent_result_for_parent(result: Any) -> Any:
    """Move server-validated child artifact selections onto the parent result."""
    if not isinstance(result, str):
        return result

    prose, selected_artifact_ids = split_artifact_markers(result)
    if not selected_artifact_ids:
        return result
    parent_result: dict[str, Any] = {"artifact_ids": selected_artifact_ids}
    if prose.strip():
        parent_result["result"] = prose
    return parent_result
