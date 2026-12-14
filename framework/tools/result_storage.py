"""Encode and decode stored tool outputs independently of the model context budget."""

from __future__ import annotations

from typing import Any

from framework.citations.keys import CITATION_SOURCE_HINT_KEY
from framework.citations.source_result import CitationSourceResult, CitationSourceText
from framework.utils.serialization import safe_json_serialize


class ToolResultContractError(ValueError):
    """Raised when a reserved tool-result field violates its exact contract."""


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
