"""
Registry of tool-result summarizers and the cache-or-passthrough entry point.

When a tool in the SUMMARIZERS registry returns a result exceeding
CACHE_THRESHOLD characters, the full data is stored in ResultCache and
a compact summary dict is returned for the LLM conversation history.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from framework.tools.result_cache import get_result_cache

CACHE_THRESHOLD = 2000  # chars of serialized JSON


# ---------------------------------------------------------------------------
# Summarizer helpers
# ---------------------------------------------------------------------------


def _get_total(result: dict, items_count: int) -> int:
    """Extract total from whichever key the result uses, falling back to items_count."""
    for key in ("totalSize", "total", "count"):
        val = result.get(key)
        if val is not None:
            try:
                return int(val)
            except (ValueError, TypeError):
                continue
    return items_count


def _summarize_record_list(result: dict, items_key: str) -> dict:
    """Generic: extract items from a key, return total + fields + preview."""
    items = result.get(items_key, [])
    fields = list(items[0].keys()) if items else []
    return {
        "total": _get_total(result, len(items)),
        "fields": fields,
        "preview": items[:3],
    }


def _summarize_records_with_metadata(result: dict, _tool_name: str) -> dict:
    """Summarize record lists, preserving counts_by_object and pagination if present."""
    summary = _summarize_record_list(result, "records")
    if "counts_by_object" in result:
        summary["counts_by_type"] = result["counts_by_object"]
    if "pagination" in result:
        summary["pagination"] = result["pagination"]
    return summary


def _summarize_tasks(result: dict, _tool_name: str) -> dict:
    tasks = result.get("tasks", {})
    data = tasks.get("data", [])
    total = tasks.get("pagination", {}).get("total", len(data))
    return {
        "total": total,
        "fields": list(data[0].keys()) if data else [],
        "preview": data[:3],
    }


def _record_list_summarizer(items_key: str) -> Callable:
    """Create a summarizer that delegates to _summarize_record_list with a fixed key."""

    def summarizer(result: dict, _tool_name: str) -> dict:
        return _summarize_record_list(result, items_key)

    return summarizer


def _summarize_messages(result: dict, _tool_name: str) -> dict:
    """Summarize Slack message lists (channel history, thread replies)."""
    messages = result.get("messages", [])
    return {
        "total": len(messages),
        "preview": messages[:3],
        "has_more": result.get("has_more", False),
        "next_cursor": result.get("next_cursor"),
    }


def _summarize_record_fields(result: dict, _tool_name: str) -> dict:
    """Summarize record field metadata."""
    counts = result.get("counts", {})
    fields = result.get("fields", [])
    return {
        "object_type": result.get("object_type"),
        "counts": counts,
        "field_names": [f.get("name") or f.get("label") for f in fields[:10]],
        "truncated": len(fields) > 10,
    }


def _summarize_views(result: dict, _tool_name: str) -> dict:
    """Summarize saved record views."""
    views = result.get("views", [])
    return {
        "count": result.get("count", len(views)),
        "preview": views[:5],
    }


# ---------------------------------------------------------------------------
# Registry: tool_name → config (summarizer + items_key for cache expansion)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ToolCacheConfig:
    summarizer: Callable
    items_key: str  # dot-path to items list inside the result dict


TOOL_CACHE_CONFIGS: dict[str, _ToolCacheConfig] = {
    # Salesforce
    "run_soql_query": _ToolCacheConfig(_record_list_summarizer("records"), "records"),
    "list_records": _ToolCacheConfig(_summarize_records_with_metadata, "records"),
    "search_records": _ToolCacheConfig(_summarize_records_with_metadata, "records"),
    # Email
    "emails": _ToolCacheConfig(_record_list_summarizer("emails"), "emails"),
    "email_threads": _ToolCacheConfig(_record_list_summarizer("threads"), "threads"),
    # Meetings
    "search_meetings": _ToolCacheConfig(_record_list_summarizer("meetings"), "meetings"),
    # Tasks
    "list_tasks": _ToolCacheConfig(_summarize_tasks, "tasks.data"),
    # Slack
    "get_slack_channel_history": _ToolCacheConfig(_summarize_messages, "messages"),
    "get_slack_thread_replies": _ToolCacheConfig(_summarize_messages, "messages"),
    # Records
    "get_record_fields": _ToolCacheConfig(_summarize_record_fields, "fields"),
    "list_views": _ToolCacheConfig(_summarize_views, "views"),
}


# ---------------------------------------------------------------------------
# Entry point – called from tool_executor.py
# ---------------------------------------------------------------------------


def maybe_cache_result(
    result: Any,
    tool_name: str,
    conversation_id: str | None,
) -> dict | None:
    """If tool is registered and result is large, cache and return summary dict. Else None."""
    config = TOOL_CACHE_CONFIGS.get(tool_name)
    if config is None or not conversation_id:
        return None
    if not isinstance(result, dict):
        return None

    serialized = json.dumps(result, default=str)
    if len(serialized) < CACHE_THRESHOLD:
        return None

    cache = get_result_cache()
    cache_id = cache.store(conversation_id, result, items_key=config.items_key)
    summary = config.summarizer(result, tool_name)
    return {
        "cache_id": cache_id,
        "tool_name": tool_name,
        "summary": summary,
    }
