"""Reads over captured context-usage items: redaction bounds and the assistant tool-call ids an item carries."""

import json
from typing import Any

from agentflow_core.context_usage import CONTEXT_USAGE_PRIVACY_SCAN_VERSION
from agentflow_core.utils.json_types import JsonObject


def context_metadata_redaction_limits(value: Any) -> tuple[int, int, int]:
    """Size redaction bounds to the captured JSON metadata, avoiding false truncation changes."""
    max_depth = 1
    max_items = 1
    max_string = 1
    pending = [(value, 0)]
    while pending:
        current, depth = pending.pop()
        max_depth = max(max_depth, depth + 1)
        if isinstance(current, dict):
            max_items = max(max_items, len(current))
            pending.extend((item, depth + 1) for item in current.values())
        elif isinstance(current, (list, tuple)):
            max_items = max(max_items, len(current))
            pending.extend((item, depth + 1) for item in current)
        elif isinstance(current, str):
            max_string = max(max_string, len(current))
    return max_depth, max_items, max_string


def context_usage_json_segments(content: str) -> list[Any]:
    values = []
    for segment in content.split("\n\n"):
        if not segment.lstrip().startswith(("{", "[")):
            continue
        try:
            values.append(json.loads(segment))
        except json.JSONDecodeError:
            continue
    return values


def context_usage_assistant_call_ids(item: JsonObject) -> tuple[list[str], bool]:
    metadata = item["metadata"]
    if "_assistant_tool_call_ids" in metadata:
        call_ids = metadata["_assistant_tool_call_ids"]
        if (
            not isinstance(call_ids, list)
            or any(not isinstance(call_id, str) or not call_id or call_id != call_id.strip() for call_id in call_ids)
            or len(call_ids) != len(set(call_ids))
        ):
            return [], True
        return call_ids, False
    if metadata.get("_privacy_scan_version") == CONTEXT_USAGE_PRIVACY_SCAN_VERSION:
        return [], False

    call_ids: list[str] = []
    for value in context_usage_json_segments(item["content"]):
        if not isinstance(value, list) or not any(
            isinstance(call, dict) and ("function" in call or call.get("type") == "function") for call in value
        ):
            continue
        for call in value:
            call_id = call.get("id") if isinstance(call, dict) else None
            if not isinstance(call_id, str) or not call_id or call_id != call_id.strip() or call_id in call_ids:
                return call_ids, True
            call_ids.append(call_id)
    return call_ids, False
