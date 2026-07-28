"""
Registry of tool-result summarizers and the cache-or-passthrough entry point.

Tools opt into result caching with ``cache="threshold"`` or ``cache="always"``.
Each opted-in tool must also register a domain-specific summarizer here; the
full data is stored in ResultCache and a compact summary is returned to the LLM.
"""

import asyncio
from collections.abc import Callable
import json
import threading
from typing import Any, NamedTuple

from framework.artifacts.task_payloads import (
    extract_task_pagination,
    extract_task_rows,
    extract_task_uuids,
)
from framework.logging.enhanced_logger import get_logger
from framework.tools.result_cache import MAX_RESULT_CACHE_BYTES, get_result_cache

logger = get_logger()

CACHE_THRESHOLD = 10000  # chars of serialized JSON

TTL_REALTIME = 600  # 10 min – Slack messages change fast
TTL_CRM = 1800  # 30 min – CRM records, tasks
TTL_COMMS = 3600  # 1 hour – emails, meetings
TTL_METADATA = 86400  # 24 hours – field lists, views (rarely change)

DEFAULT_TTL_SECONDS = TTL_COMMS
CACHED_RESULT_DESCRIPTION_HINT = (
    "Cached results return {summary, cache_id, tool_name, cached_at, expires_at}; "
    "use get_cached_result(cache_id=...) for the full set."
)
CACHED_RESULT_USAGE_HINT = "Use get_cached_result(cache_id=...) with the returned cache_id for the full set."
MEETING_SUMMARY_ATTENDEE_LIMIT = 12
DEEP_RESEARCH_SUMMARY_CHARS = 2400
DEEP_RESEARCH_SOURCE_PREVIEW_LIMIT = 8


def _unbounded_result(result: Any) -> Any:
    """Recover the full tool result behind a client-bounded event preview."""
    return getattr(result, "_unbounded_tool_result", result)


def _json_length_reaches(obj: Any, limit: int) -> bool:
    """Whether an upper bound on ``obj``'s serialized JSON length reaches ``limit``.

    Accumulates a per-node upper bound on the character count
    ``json.dumps(..., ensure_ascii=False, default=str)`` can emit, returning
    True as soon as the bound reaches ``limit`` — so a multi-MB payload exits
    after roughly ``limit`` chars instead of being fully walked. When it returns
    False the real serialized length is guaranteed below ``limit``, so callers
    can skip serialization entirely.
    """
    stack: list[Any] = [obj]
    total = 0
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            total += len(node) * 6 + 2  # worst case every char escapes to \uXXXX, plus quotes
        elif isinstance(node, bool):
            total += 5  # "false"
        elif node is None:
            total += 4  # "null"
        elif isinstance(node, (int, float)):
            total += len(str(node))
        elif isinstance(node, dict):
            total += 2 + len(node)  # braces + per-item commas
            if total >= limit:
                return True
            for key, value in node.items():
                total += len(str(key)) * 6 + 3  # quoted/escaped key + colon
                if total >= limit:
                    return True
                stack.append(value)
            continue
        elif isinstance(node, (list, tuple)):
            total += 2 + len(node)  # brackets + commas
            if total >= limit:
                return True
            stack.extend(node)
            continue
        else:
            total += len(str(node)) * 6 + 2  # default=str fallback, quoted
        if total >= limit:
            return True
    return False


# ---------------------------------------------------------------------------
# Summarizer helpers
# ---------------------------------------------------------------------------


def _get_total(result: dict, items: list) -> int:
    """Return the first non-None total field, falling back to len(items)."""
    for key in ("totalSize", "total", "count"):
        val = result.get(key)
        if val is not None:
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
    return len(items)


def summarize_record_list(result: dict, items_key: str) -> dict:
    """Generic: extract items from a key, return total + fields + preview."""
    items = result.get(items_key, [])
    fields = list(items[0].keys()) if items else []
    return {
        "total": _get_total(result, items),
        "fields": fields,
        "preview": items[:3],
    }


def infer_record_object_type(result: dict[str, Any]) -> str:
    object_type_raw = result.get("object_type")
    if isinstance(object_type_raw, str) and object_type_raw.strip():
        return object_type_raw.strip()

    counts_by_object = result.get("counts_by_object")
    if isinstance(counts_by_object, dict):
        populated_types = [
            object_type.strip()
            for object_type, count in counts_by_object.items()
            if isinstance(object_type, str) and object_type.strip() and count
        ]
        if len(populated_types) == 1:
            return populated_types[0]

    records = result.get("records")
    if isinstance(records, list):
        record_types = {
            object_type.strip()
            for record in records
            if isinstance(record, dict)
            and isinstance((object_type := record.get("object_type")), str)
            and object_type.strip()
        }
        if len(record_types) == 1:
            return next(iter(record_types))

    return ""


def _format_count_label(total: int, singular: str) -> str:
    if total == 1:
        return f"1 {singular}"
    if singular.endswith("y") and len(singular) > 1 and singular[-2].lower() not in "aeiou":
        return f"{total} {singular[:-1]}ies"
    return f"{total} {singular}s"


def _non_negative_int_or_default(value: Any, default: int) -> int:
    return value if type(value) is int and value >= 0 else default


def _summarize_records(result: dict) -> dict:
    summary = summarize_record_list(result, "records")
    if "object_types" in result:
        summary["object_types"] = result["object_types"]
    if "counts_by_object" in result:
        summary["counts_by_type"] = result["counts_by_object"]
    if "pagination" in result:
        summary["pagination"] = result["pagination"]
    object_type = infer_record_object_type(result)
    if object_type:
        summary["object_type"] = object_type
    summary["title"] = f"{str(object_type).title()} records" if object_type else "Records"
    summary["subtitle"] = f"{summary['total']} total"
    return summary


def _summarize_emails(result: dict) -> dict:
    summary = summarize_record_list(result, "emails")
    summary["usage"] = CACHED_RESULT_USAGE_HINT
    return summary


def _meeting_summary_preview(meeting: Any) -> Any:
    if not isinstance(meeting, dict):
        return meeting

    preview = dict(meeting)
    attendees = meeting.get("attendees")
    if isinstance(attendees, list) and len(attendees) > MEETING_SUMMARY_ATTENDEE_LIMIT:
        preview["attendees"] = attendees[:MEETING_SUMMARY_ATTENDEE_LIMIT]
    return preview


def _summarize_meetings(result: dict) -> dict:
    items = result.get("meetings", [])
    fields = list(items[0].keys()) if items else []
    return {
        "total": _get_total(result, items),
        "fields": fields,
        "preview": [_meeting_summary_preview(item) for item in items[:3]],
    }


def _summarize_deep_research(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {
            "title": "Deep research result",
            "answer_preview": "",
            "total_sources": 0,
            "sources": [],
        }
    sources = result.get("sources")
    source_rows = sources if isinstance(sources, list) else []
    summary = result.get("summary")
    answer_preview = summary[:DEEP_RESEARCH_SUMMARY_CHARS] if isinstance(summary, str) else ""
    if isinstance(summary, str) and len(summary) > DEEP_RESEARCH_SUMMARY_CHARS:
        answer_preview += "... [truncated]"
    summarized = {
        "title": "Deep research result",
        "answer_preview": answer_preview,
        "total_sources": len(source_rows),
        "sources": source_rows[:DEEP_RESEARCH_SOURCE_PREVIEW_LIMIT],
    }
    for key in ("iterations_used", "confidence_score"):
        value = result.get(key)
        if value is not None:
            summarized[key] = value
    return summarized


def _summarize_task_facets(data: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    priority_counts: dict[str, int] = {}
    completion_counts = {"completed": 0, "outstanding": 0}
    due_date_counts = {"with_due_date": 0, "without_due_date": 0}
    for task in data:
        priority = task.get("priority")
        if isinstance(priority, str) and priority.strip():
            key = priority.strip()
            priority_counts[key] = priority_counts.get(key, 0) + 1
        completed_at = task.get("completedAt")
        if isinstance(completed_at, str) and completed_at.strip():
            completion_counts["completed"] += 1
        else:
            completion_counts["outstanding"] += 1
        due_at = task.get("dueAt")
        if isinstance(due_at, str) and due_at.strip():
            due_date_counts["with_due_date"] += 1
        else:
            due_date_counts["without_due_date"] += 1
    return {
        "completion_counts": completion_counts,
        "priority_counts": priority_counts,
        "due_date_counts": due_date_counts,
    }


def _task_assignee_preview(task: dict[str, Any]) -> list[dict[str, Any]]:
    assignees = task.get("assignees")
    if not isinstance(assignees, list):
        return []

    preview: list[dict[str, Any]] = []
    for assignee in assignees[:5]:
        if not isinstance(assignee, dict):
            continue
        item = {
            key: assignee.get(key)
            for key in ("userId", "email", "firstName", "lastName")
            if assignee.get(key) is not None
        }
        if item:
            preview.append(item)
    return preview


def _task_record_preview(task: dict[str, Any]) -> dict[str, Any] | None:
    record = task.get("record")
    if not isinstance(record, dict):
        return None
    preview = {
        key: record.get(key)
        for key in ("uuid", "id", "name", "accountName", "type", "recordType")
        if record.get(key) is not None
    }
    return preview or None


def _task_preview(data: list[dict[str, Any]], *, limit: int = 10) -> list[dict[str, Any]]:
    preview: list[dict[str, Any]] = []
    for task in data[:limit]:
        item = {key: task.get(key) for key in ("name", "completedAt", "dueAt", "priority") if key in task}
        uuid = task.get("uuid")
        if isinstance(uuid, str) and uuid.strip():
            item = {"uuid": uuid.strip(), **item}
        assignees = _task_assignee_preview(task)
        if assignees:
            item["assignees"] = assignees
        record = _task_record_preview(task)
        if record:
            item["record"] = record
        if item:
            preview.append(item)
    return preview


def _summarize_tasks(result: dict) -> dict:
    pagination = extract_task_pagination(result)
    data = extract_task_rows(result)
    task_uuids = extract_task_uuids(result)
    row_count = len(data) or len(task_uuids)
    total = _non_negative_int_or_default(pagination.get("total"), row_count)
    offset = _non_negative_int_or_default(pagination.get("offset"), 0)
    limit = _non_negative_int_or_default(pagination.get("limit"), row_count)
    returned = row_count
    return {
        "title": "Tasks",
        "subtitle": _format_count_label(total, "task"),
        "total": total,
        "page": {
            "offset": offset,
            "limit": limit,
            "returned": returned,
            "has_more": offset + returned < total,
        },
        "fields": list(data[0].keys()) if data else [],
        "preview": _task_preview(data),
        "task_uuids": task_uuids,
        **_summarize_task_facets(data),
        "usage": 'Use the returned cache_id for task details or a <tasks_table ref="CACHE_ID" /> artifact.',
    }


def _summarize_threads(result: dict) -> dict:
    return summarize_record_list(result, "threads")


def _summarize_slack_messages(result: dict, *, title: str, item_label: str) -> dict:
    """Summarize Slack channel history or thread replies."""
    items = result.get("messages", [])
    total = len(items)
    return {
        "title": title,
        "subtitle": _format_count_label(total, item_label),
        "total": total,
        "has_more": result.get("has_more", False),
        "next_cursor": result.get("next_cursor"),
        "preview": items[:3],
    }


def _summarize_slack_channel_history(result: dict) -> dict:
    return _summarize_slack_messages(result, title="Slack channel history", item_label="message")


def _summarize_slack_thread_history(result: dict) -> dict:
    return _summarize_slack_messages(result, title="Slack thread history", item_label="reply")


def _summarize_youtube_transcript(result: dict) -> dict:
    transcript = result.get("transcript")
    transcript_text = transcript if isinstance(transcript, str) else ""
    preview = transcript_text[:1200]
    if len(transcript_text) > len(preview):
        preview += "... [truncated]"
    character_count = result.get("character_count")
    segment_count = result.get("segment_count")
    subtitle = f"{character_count} returned chars" if isinstance(character_count, int) else ""
    return {
        "title": "YouTube transcript",
        "subtitle": subtitle,
        "videoId": result.get("videoId"),
        "language": result.get("language"),
        "language_code": result.get("language_code"),
        "is_generated": result.get("is_generated"),
        "requested_languages": result.get("requested_languages"),
        "segment_count": segment_count,
        "character_count": character_count,
        "transcript_truncated": result.get("truncated"),
        "preview": preview,
    }


def _summarize_record_fields(result: dict) -> dict:
    """Summarize record field metadata."""
    built_in_fields = result.get("built_in_fields", [])
    mapped_fields = result.get("fields", [])
    metric_fields = result.get("metric_fields", [])

    writable_field_names = list(
        dict.fromkeys(field["name"] for field in [*built_in_fields, *mapped_fields] if field["writable"])
    )

    return {
        "object_type": result.get("object_type"),
        "counts": result.get("counts", {}),
        "built_in_field_names": [field["name"] for field in built_in_fields],
        "mapped_field_names": [field["name"] for field in mapped_fields],
        "metric_field_names": [field["name"] for field in metric_fields],
        "writable_field_names": writable_field_names,
        "usage": (
            "Use writable_field_names as exact canonical field names for writes. "
            "Use get_cached_result(cache_id=...) for field IDs, types, picklist options, "
            "and complete writability metadata."
        ),
    }


def _summarize_views(result: dict) -> dict:
    """Summarize saved record views."""
    items = result.get("views", [])
    count = result.get("count")
    return {
        "total": count if count is not None else len(items),
        "preview": items[:5],
    }


def _first_non_empty_str(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _joined_name(*parts: Any) -> str | None:
    cleaned = [part.strip() for part in parts if isinstance(part, str) and part.strip()]
    return " ".join(cleaned) if cleaned else None


def _contact_display_name(contact: dict[str, Any]) -> str:
    """Resolve a contact label across live compact and eval fixture shapes."""
    return (
        _first_non_empty_str(
            contact.get("display_name"),
            contact.get("name"),
            _joined_name(contact.get("first_name"), contact.get("last_name")),
            _joined_name(contact.get("firstName"), contact.get("lastName")),
        )
        or ""
    )


def _account_display_name(account: dict[str, Any]) -> str | None:
    return _first_non_empty_str(
        account.get("name"),
        account.get("accountName"),
        account.get("display_name"),
    )


def _account_id(account: dict[str, Any]) -> Any:
    if account.get("id") is not None:
        return account.get("id")
    return account.get("accountId")


def _coalesce_field(record: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return None


def _summarize_account_info(result: dict) -> dict:
    account = result.get("account") or {}
    contacts = result.get("key_contacts") or []
    opps = result.get("open_opportunities") or []
    eng = result.get("engagement") or {}
    return {
        "account_name": _account_display_name(account),
        "account_id": _account_id(account),
        "revenue": account.get("revenue"),
        "health_flag": _coalesce_field(account, "health_flag", "healthFlag"),
        "renewal_date": _coalesce_field(account, "renewal_date", "renewalDate"),
        "has_initiatives": bool(account.get("initiatives")),
        "contact_count": len(contacts),
        "contact_preview": [
            {"name": _contact_display_name(c), "title": c.get("title")} for c in contacts[:5] if isinstance(c, dict)
        ],
        "open_opp_count": len(opps),
        "opp_preview": [
            {
                "name": o.get("name") or o.get("display_name"),
                "stage": _coalesce_field(o, "stage_name", "stageName"),
                "amount": o.get("amount"),
            }
            for o in opps[:3]
            if isinstance(o, dict)
        ],
        "meeting_total_30d": eng.get("meeting_total_last_30d"),
        "email_total_30d": eng.get("email_total_last_30d"),
        "usage": CACHED_RESULT_USAGE_HINT,
    }


def _summarize_contact_info(result: dict) -> dict:
    contact = result.get("contact") or {}
    account = result.get("account") or {}
    eng = result.get("engagement") or {}
    return {
        "contact_name": _contact_display_name(contact),
        "contact_id": contact.get("id"),
        "title": contact.get("title"),
        "email": contact.get("email"),
        "account_name": _account_display_name(account),
        "account_id": _account_id(account),
        "meeting_total_30d": eng.get("meeting_total_last_30d"),
        "email_total_30d": eng.get("email_total_last_30d"),
    }


def _summarize_opportunity_info(result: dict) -> dict:
    opp = result.get("opportunity") or {}
    account = result.get("account") or {}
    contacts = result.get("contacts") or []
    return {
        "opportunity_name": opp.get("name") or opp.get("display_name"),
        "opportunity_id": opp.get("id"),
        "stage": _coalesce_field(opp, "stage_name", "stageName"),
        "amount": opp.get("amount"),
        "close_date": _coalesce_field(opp, "close_date", "closeDate"),
        "is_closed": _coalesce_field(opp, "is_closed", "isClosed"),
        "is_won": _coalesce_field(opp, "is_won", "isWon"),
        "account_name": _account_display_name(account),
        "contact_count": len(contacts),
    }


# ---------------------------------------------------------------------------
# Registry: tool_name → cache summary and retention policy.
#
# Static entries below cover cross-cutting summarizers for generic tools that
# don't emit artifacts (list_records, emails, etc.). Artifact-emitting tools
# register themselves via ``register_cached_tool(...)`` from the sibling
# ``artifacts/<type>/ARTIFACT.py`` so the artifact preview summarizer and the
# tool-result cache summarizer are the same function declared once.
# ---------------------------------------------------------------------------


class _CacheConfig(NamedTuple):
    summarizer: Callable
    items_key: str
    ttl_seconds: int = DEFAULT_TTL_SECONDS
    minimum_items: int | None = None


_REGISTRY: dict[str, _CacheConfig] = {
    "list_records": _CacheConfig(_summarize_records, "records", TTL_CRM),
    "search_records": _CacheConfig(_summarize_records, "records", TTL_CRM),
    "emails": _CacheConfig(_summarize_emails, "emails", TTL_COMMS),
    "email_threads": _CacheConfig(_summarize_threads, "threads", TTL_COMMS),
    "search_meetings": _CacheConfig(_summarize_meetings, "meetings", TTL_COMMS),
    "list_tasks": _CacheConfig(_summarize_tasks, "tasks.data", TTL_CRM, minimum_items=10),
    "get_slack_channel_history": _CacheConfig(_summarize_slack_channel_history, "messages", TTL_REALTIME),
    "get_slack_thread_replies": _CacheConfig(_summarize_slack_thread_history, "messages", TTL_REALTIME),
    "get_youtube_transcript": _CacheConfig(_summarize_youtube_transcript, "transcript", TTL_METADATA),
    "get_record_fields": _CacheConfig(_summarize_record_fields, "fields", TTL_METADATA),
    "list_views": _CacheConfig(_summarize_views, "views", TTL_METADATA),
    "get_account_information": _CacheConfig(_summarize_account_info, "key_contacts", TTL_CRM),
    "get_contact_information": _CacheConfig(_summarize_contact_info, "contact", TTL_CRM),
    "get_opportunity_information": _CacheConfig(_summarize_opportunity_info, "opportunity", TTL_CRM),
    "deep_research": _CacheConfig(_summarize_deep_research, "sources", TTL_METADATA),
}

_ARTIFACT_SUMMARIZERS_INIT_LOCK = threading.Lock()
_ARTIFACT_SUMMARIZERS_INITIALIZED = False
_ARTIFACT_SUMMARIZERS_INIT_WARNING_EMITTED = False


def _cached_result_description(description: str) -> str:
    description = description.strip()
    if description.endswith(CACHED_RESULT_DESCRIPTION_HINT):
        description = description[: -len(CACHED_RESULT_DESCRIPTION_HINT)].rstrip()
    if not description:
        return CACHED_RESULT_DESCRIPTION_HINT
    return f"{description} {CACHED_RESULT_DESCRIPTION_HINT}"


def apply_cached_result_description_hint(tool: Any) -> None:
    """Append the cached-result contract to every tool that may return a cache reference."""
    if getattr(tool, "cache", "never") == "never":
        return

    current_description = getattr(tool, "description", "") or ""
    updated_description = _cached_result_description(current_description)
    if updated_description == current_description:
        return

    tool.description = updated_description
    invalidate = getattr(tool, "_invalidate_openai_schema_cache", None)
    if callable(invalidate):
        invalidate()


def _apply_cached_result_description_hint_to_registered_tool(tool_name: str) -> None:
    from framework.registry import tool_registry

    tool_registry.replay_tool_registration_hooks(tool_name)


def register_cached_tool(
    *,
    tool_name: str,
    summarizer: Callable,
    ttl_seconds: int = TTL_CRM,
    items_key: str = "",
) -> None:
    """Wire a tool into the result-cache registry.

    Called from ``artifacts/<type>/ARTIFACT.py`` alongside ``@artifact(...)``
    so the same summarizer is used for both the artifact preview dict and
    the tool-result cache summary. The tool's ``cache=`` declaration owns
    when caching occurs; this registry owns only summary shape and retention.

    Raises on duplicate registration — two sources of truth for one tool's
    caching behaviour is a bug.
    """
    if tool_name in _REGISTRY:
        raise ValueError(
            f"register_cached_tool({tool_name!r}) collides with an existing _REGISTRY entry. "
            "Remove the static _REGISTRY entry above or rename the tool."
        )
    _REGISTRY[tool_name] = _CacheConfig(
        summarizer=summarizer,
        items_key=items_key,
        ttl_seconds=ttl_seconds,
    )
    _apply_cached_result_description_hint_to_registered_tool(tool_name)


def _register_cached_result_description_hook() -> None:
    from framework.registry import tool_registry

    tool_registry.add_tool_registration_hook(apply_cached_result_description_hint)


_register_cached_result_description_hook()


def ensure_artifact_result_summarizers_initialized() -> None:
    """Import artifact defaults so ARTIFACT.py files can register cached-tool summarizers."""
    global _ARTIFACT_SUMMARIZERS_INITIALIZED
    global _ARTIFACT_SUMMARIZERS_INIT_WARNING_EMITTED

    if _ARTIFACT_SUMMARIZERS_INITIALIZED:
        return

    with _ARTIFACT_SUMMARIZERS_INIT_LOCK:
        if _ARTIFACT_SUMMARIZERS_INITIALIZED:
            return
        try:
            from framework.artifacts.defaults import load_artifact_defaults

            load_artifact_defaults()
        except Exception as exc:  # noqa: BLE001 — result caching must never block tool execution
            if not _ARTIFACT_SUMMARIZERS_INIT_WARNING_EMITTED:
                logger.warning(
                    f"Failed to initialize artifact result summarizers; result caching will be best-effort: {exc}",
                    exc_info=True,
                )
                _ARTIFACT_SUMMARIZERS_INIT_WARNING_EMITTED = True
            return
        _ARTIFACT_SUMMARIZERS_INITIALIZED = True


# ---------------------------------------------------------------------------
# Entry point – called from tool_executor.py
# ---------------------------------------------------------------------------


async def cache_large_result(
    result: Any,
    tool_name: str,
    conversation_id: str | None,
    *,
    mode: str,
) -> dict | None:
    """Cache a declared tool result according to its explicit cache mode."""
    if mode not in {"threshold", "always"}:
        raise ValueError("cache mode must be 'threshold' or 'always'")
    ensure_artifact_result_summarizers_initialized()

    config = _REGISTRY.get(tool_name)
    if config is None:
        logger.warning(
            f"Tool {tool_name!r} declares cache={mode!r} but has no registered result summarizer; skipping cache",
            data={"tool_name": tool_name, "cache_mode": mode},
        )
        return None
    if not conversation_id:
        return None
    full_result = _unbounded_result(result)
    if not isinstance(full_result, (dict, list)):
        return None

    if config.minimum_items is not None:
        items: Any = full_result
        for key in config.items_key.split("."):
            if not isinstance(items, dict):
                items = None
                break
            items = items.get(key)
        if not isinstance(items, list) or len(items) < config.minimum_items:
            return None

    threshold = 0 if mode == "always" else CACHE_THRESHOLD
    if mode == "threshold" and not _json_length_reaches(full_result, threshold):
        return None
    try:
        # Serialize the result exactly once for the whole cache path: the
        # threshold check below and ``ResultCache.store`` both consume this
        # single string, so the size we gate on is the size we persist (no
        # divergence, no second/third json.dumps). ``asyncio.to_thread`` moves
        # the multi-MB JSON encoding off the event loop, so other chats are not
        # stalled while the payload is converted. It does not copy ``result``;
        # that is safe because the tool return is awaited in ``_run_single_tool``
        # before any sibling can touch it.
        encoded = await asyncio.to_thread(
            json.dumps, full_result, ensure_ascii=False, separators=(",", ":"), default=str
        )
        encoded_byte_length = len(encoded.encode("utf-8"))
        if threshold > 0 and len(encoded) < threshold:
            return None
        summary = config.summarizer(full_result)
    except Exception as exc:  # noqa: BLE001 — result caching is an optimization only
        logger.warning(
            f"Cache summary failed for {tool_name}, skipping cache",
            data={"tool_name": tool_name, "error": str(exc)},
        )
        return None

    cache = get_result_cache()
    try:
        cache_ref = await cache.store_ref(
            conversation_id,
            encoded,
            encoded_byte_length,
            items_key=config.items_key,
            ttl_seconds=config.ttl_seconds,
        )
    except ValueError as exc:
        if "exceeds" in str(exc):
            logger.warning(
                f"Cache store rejected oversized result for {tool_name}; returning bounded summary",
                data={
                    "tool_name": tool_name,
                    "encoded_byte_length": encoded_byte_length,
                    "max_result_cache_bytes": MAX_RESULT_CACHE_BYTES,
                },
            )
            return {
                "tool_name": tool_name,
                "summary": summary,
                "cache_error": (
                    f"Full result was {encoded_byte_length} bytes, above the "
                    f"{MAX_RESULT_CACHE_BYTES} byte cache limit. Ask for a narrower query."
                ),
            }
        logger.warning(
            f"Cache store rejected result for {tool_name}, leaving full result in tool history",
            data={"tool_name": tool_name, "error": str(exc)},
        )
        return None
    except Exception as exc:  # noqa: BLE001 — result caching is an optimization only
        logger.warning(
            f"Cache store failed for {tool_name}, leaving full result in tool history",
            data={"tool_name": tool_name, "error": str(exc)},
        )
        return None
    if cache_ref is None:
        logger.warning(
            f"Cache store skipped for {tool_name}, leaving full result in tool history",
            data={"tool_name": tool_name},
        )
        return None
    return {
        "cache_id": cache_ref.cache_id,
        "tool_name": tool_name,
        "summary": summary,
        **cache_ref.as_summary_metadata(),
    }


__all__ = [
    "CACHE_THRESHOLD",
    "CACHED_RESULT_DESCRIPTION_HINT",
    "CACHED_RESULT_USAGE_HINT",
    "DEFAULT_TTL_SECONDS",
    "TTL_COMMS",
    "TTL_CRM",
    "TTL_METADATA",
    "TTL_REALTIME",
    "apply_cached_result_description_hint",
    "cache_large_result",
    "ensure_artifact_result_summarizers_initialized",
    "infer_record_object_type",
    "register_cached_tool",
    "summarize_record_list",
]
