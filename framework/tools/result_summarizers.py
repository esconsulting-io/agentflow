"""
Registry of tool-result summarizers and the cache-or-passthrough entry point.

When a tool in the SUMMARIZERS registry returns a result exceeding
CACHE_THRESHOLD characters, the full data is stored in ResultCache and
a compact summary dict is returned for the LLM conversation history.
"""

import json
from collections.abc import Callable
from typing import Any

from framework.tools.result_cache import get_result_cache

CACHE_THRESHOLD = 10000  # chars of serialized JSON


# ---------------------------------------------------------------------------
# Summarizer helpers
# ---------------------------------------------------------------------------


def _summarize_record_list(result: dict, items_key: str) -> dict:
    """Generic: extract items from a key, return total + fields + preview."""
    items = result.get(items_key, [])
    fields = list(items[0].keys()) if items else []
    return {
        "total": (
            result.get("totalSize")
            or result.get("total")
            or result.get("count")
            or len(items)
        ),
        "fields": fields,
        "preview": items[:3],
    }


def summarize_soql(result: dict, _tool_name: str) -> dict:
    return _summarize_record_list(result, "records")


def summarize_records(result: dict, _tool_name: str) -> dict:
    summary = _summarize_record_list(result, "records")
    if "counts_by_object" in result:
        summary["counts_by_type"] = result["counts_by_object"]
    if "pagination" in result:
        summary["pagination"] = result["pagination"]
    return summary


def summarize_emails(result: dict, _tool_name: str) -> dict:
    return _summarize_record_list(result, "emails")


def summarize_meetings(result: dict, _tool_name: str) -> dict:
    return _summarize_record_list(result, "meetings")


def summarize_tasks(result: dict, _tool_name: str) -> dict:
    tasks = result.get("tasks", {})
    data = tasks.get("data", []) if isinstance(tasks, dict) else []
    total = (
        tasks.get("pagination", {}).get("total", len(data))
        if isinstance(tasks, dict)
        else len(data)
    )
    return {
        "total": total,
        "fields": list(data[0].keys()) if data else [],
        "preview": data[:3],
    }


def _summarize_threads(result: dict, _tool_name: str) -> dict:
    return _summarize_record_list(result, "threads")


# ---------------------------------------------------------------------------
# Registry: tool_name → summarizer callable
# ---------------------------------------------------------------------------

SUMMARIZERS: dict[str, Callable] = {
    "run_soql_query": summarize_soql,
    "list_records": summarize_records,
    "search_records": summarize_records,
    "emails": summarize_emails,
    "email_threads": _summarize_threads,
    "search_meetings": summarize_meetings,
    "list_tasks": summarize_tasks,
}

ITEMS_KEYS: dict[str, str] = {
    "run_soql_query": "records",
    "list_records": "records",
    "search_records": "records",
    "emails": "emails",
    "email_threads": "threads",
    "search_meetings": "meetings",
    "list_tasks": "tasks.data",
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
    summarizer = SUMMARIZERS.get(tool_name)
    if summarizer is None or not conversation_id:
        return None
    if not isinstance(result, dict):
        return None

    serialized = json.dumps(result, default=str)
    if len(serialized) < CACHE_THRESHOLD:
        return None

    cache = get_result_cache()
    cache_id = cache.store(conversation_id, result, items_key=ITEMS_KEYS.get(tool_name))
    summary = summarizer(result, tool_name)
    return {
        "cache_id": cache_id,
        "tool_name": tool_name,
        "summary": summary,
    }
