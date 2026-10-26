"""
Registry of tool-result summarizers and the cache-or-passthrough entry point.

Tools opt into result caching with ``cache="threshold"`` or ``cache="always"``.
Each opted-in tool must also register a domain-specific summarizer here; the
full data is stored in ResultCache and a compact summary is returned to the LLM.
"""

import asyncio
from collections.abc import Callable
import json
import sys
import threading
from typing import Any, Literal, NamedTuple

from framework.logging.enhanced_logger import get_logger
from framework.tools.datasets import DatasetPeriods, parse_dataset, period_coverage, profile_dataset
from framework.tools.result_cache import MAX_RESULT_CACHE_BYTES, get_result_cache

logger = get_logger()

CACHE_THRESHOLD = 10000  # chars of serialized JSON
# Placeholder a summarizer writes into a ``view_tag`` summary field; replaced with the stored cache id.
CACHE_ID_TOKEN = "{cache_id}"

TTL_REALTIME = 600  # 10 min – real-time extension data
TTL_CRM = 1800  # 30 min – CRM records, tasks
TTL_COMMS = 3600  # 1 hour – emails, meetings
TTL_METADATA = 86400  # 24 hours – field lists, views (rarely change)

DEFAULT_TTL_SECONDS = TTL_COMMS
CACHED_RESULT_DESCRIPTION_HINT = (
    "Cached results return {summary, summary_completeness, cache_id, tool_name, cached_at, expires_at}; "
    "use get_cached_result(cache_id=...) only when the preview is insufficient; "
    "oversized results return {tool_name, summary, summary_completeness, cache_error}."
)
DEEP_RESEARCH_SUMMARY_CHARS = 2400
DEEP_RESEARCH_SOURCE_PREVIEW_LIMIT = 8


def unbounded_tool_result(result: Any) -> Any:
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


def dataset_profile_summarizer(
    *, items_key: str, columns_key: str, periods: DatasetPeriods | None = None
) -> Callable[[Any], dict[str, Any]]:
    """Shared model-facing summary for declared datasets: a bounded profile, never the rows.

    With ``periods`` the profile also carries the covered date range and the
    partial first/last periods the tool reports, so they are never read as lows or trends.
    """

    def summarize(result: Any) -> dict[str, Any]:
        dataset = parse_dataset(result, items_key=items_key, columns_key=columns_key)
        if periods is None:
            return profile_dataset(dataset)
        coverage = period_coverage(result, periods)
        return {**profile_dataset(dataset, partial=(periods.column, coverage["partial_periods"])), **coverage}

    return summarize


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
    summary_completeness: Literal["complete", "lossy"] = "lossy"
    columns_key: str | None = None
    truncated_key: str | None = None
    periods: DatasetPeriods | None = None
    note_key: str | None = None
    forecast_levels_key: str | None = None
    declared_in: str | None = None


class DatasetDeclaration(NamedTuple):
    """Where a view-bindable tool result keeps its rows, column schema and truncation flag."""

    items_key: str
    columns_key: str
    truncated_key: str | None
    periods: DatasetPeriods | None
    note_key: str | None
    forecast_levels_key: str | None


_REGISTRY: dict[str, _CacheConfig] = {
    "get_youtube_transcript": _CacheConfig(_summarize_youtube_transcript, "transcript", TTL_METADATA),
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
    minimum_items: int | None = None,
    summary_completeness: Literal["complete", "lossy"] = "lossy",
    dataset_columns_key: str | None = None,
    dataset_truncated_key: str | None = None,
    dataset_periods: DatasetPeriods | None = None,
    dataset_note_key: str | None = None,
    dataset_forecast_levels_key: str | None = None,
) -> None:
    """Wire a tool into the result-cache registry.

    Called from ``artifacts/<type>/ARTIFACT.py`` alongside ``@artifact(...)``
    so the same summarizer is used for both the artifact preview dict and
    the tool-result cache summary. The tool's ``cache=`` declaration owns
    when caching occurs; this registry owns only summary shape and retention.

    ``dataset_columns_key`` declares the result a view-bindable dataset: rows
    under ``items_key`` and a ``[{name, type_family}]`` column schema under this
    key. Only declared datasets can back ``ref="cr_…"`` charts, tables and metrics;
    the result is validated against that schema before it is cached.
    ``dataset_truncated_key`` names the boolean the tool itself sets when it
    truncated the rows it returned. ``dataset_periods`` declares period-grained rows and where the
    tool reports covered, requested and partial periods. ``dataset_note_key`` names a string the tool
    returns to caption its views (for example a forecast's model and accuracy).
    ``dataset_forecast_levels_key`` declares the result a forecast dataset (see
    ``framework.artifacts.forecast_views``) and names its list of interval levels; line charts over it
    must then draw the forecast with its bands.

    The registering module is recorded: an ``@artifact`` type in the same
    ``ARTIFACT.py`` accepts ``ref="cr_…"`` only from the tools registered
    beside it, so a cache id from an unrelated tool cannot fill it.

    Raises on duplicate registration — two sources of truth for one tool's
    caching behaviour is a bug.
    """
    if dataset_columns_key is not None and not items_key:
        raise ValueError("dataset_columns_key requires the dataset rows items_key")
    if (
        dataset_truncated_key is not None
        or dataset_periods is not None
        or dataset_note_key is not None
        or dataset_forecast_levels_key is not None
    ) and dataset_columns_key is None:
        raise ValueError("dataset_truncated_key, dataset_periods and dataset_note_key require dataset_columns_key")
    if minimum_items is not None and (type(minimum_items) is not int or minimum_items < 1):
        raise ValueError("minimum_items must be a positive integer when provided")
    if tool_name in _REGISTRY:
        raise ValueError(
            f"register_cached_tool({tool_name!r}) collides with an existing _REGISTRY entry. "
            "Remove the static _REGISTRY entry above or rename the tool."
        )
    _REGISTRY[tool_name] = _CacheConfig(
        declared_in=sys._getframe(1).f_globals.get("__name__"),
        summarizer=summarizer,
        items_key=items_key,
        ttl_seconds=ttl_seconds,
        minimum_items=minimum_items,
        summary_completeness=summary_completeness,
        columns_key=dataset_columns_key,
        truncated_key=dataset_truncated_key,
        periods=dataset_periods,
        note_key=dataset_note_key,
        forecast_levels_key=dataset_forecast_levels_key,
    )
    _apply_cached_result_description_hint_to_registered_tool(tool_name)


def cached_tools_declared_in(module: str) -> frozenset[str]:
    """Cached tools registered from ``module`` (an ``ARTIFACT.py``): the sources its artifact type accepts."""
    ensure_artifact_result_summarizers_initialized()
    return frozenset(name for name, config in _REGISTRY.items() if config.declared_in == module)


def dataset_declaration(tool_name: str) -> DatasetDeclaration | None:
    """The view-bindable dataset declared by ``tool_name``, or ``None`` when it declares none."""
    ensure_artifact_result_summarizers_initialized()
    config = _REGISTRY.get(tool_name)
    if config is None or config.columns_key is None:
        return None
    return DatasetDeclaration(
        config.items_key,
        config.columns_key,
        config.truncated_key,
        config.periods,
        config.note_key,
        config.forecast_levels_key,
    )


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
    tool_call_id: str,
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
    full_result = unbounded_tool_result(result)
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
    if config.columns_key is not None:
        # A declared dataset that violates its own schema is a producer bug; fail the call
        # instead of degrading to an unbindable cache row or a full result in model context.
        parse_dataset(full_result, items_key=config.items_key, columns_key=config.columns_key)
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
            tool_name=tool_name,
            tool_call_id=tool_call_id,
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
                "summary_completeness": config.summary_completeness,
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
    if isinstance(summary, dict) and isinstance(summary.get("view_tag"), str):
        # A summary may offer a ready-to-use view tag; it can only name its own cache id once stored.
        summary = {**summary, "view_tag": summary["view_tag"].replace(CACHE_ID_TOKEN, cache_ref.cache_id)}
    if isinstance(summary, dict) and isinstance(summary.get("report_chart"), dict):
        summary = {**summary, "report_chart": {**summary["report_chart"], "ref": cache_ref.cache_id}}
    return {
        "cache_id": cache_ref.cache_id,
        "tool_name": tool_name,
        "summary": summary,
        "summary_completeness": config.summary_completeness,
        **cache_ref.as_summary_metadata(),
    }


__all__ = [
    "CACHE_ID_TOKEN",
    "CACHE_THRESHOLD",
    "CACHED_RESULT_DESCRIPTION_HINT",
    "DEFAULT_TTL_SECONDS",
    "TTL_COMMS",
    "TTL_CRM",
    "TTL_METADATA",
    "TTL_REALTIME",
    "apply_cached_result_description_hint",
    "cache_large_result",
    "cached_tools_declared_in",
    "DatasetDeclaration",
    "dataset_declaration",
    "dataset_profile_summarizer",
    "unbounded_tool_result",
    "ensure_artifact_result_summarizers_initialized",
    "register_cached_tool",
    "summarize_record_list",
]
