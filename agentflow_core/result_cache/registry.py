"""Declare cached result shapes once for both tool execution and dataset resolution."""

from collections.abc import Callable
import threading
from typing import Literal, NamedTuple

from agentflow_core.artifacts import defaults
from agentflow_core.datasets import DatasetPeriods

TTL_REALTIME = 600  # 10 min – real-time extension data
TTL_CRM = 1800  # 30 min – CRM records, tasks
TTL_COMMS = 3600  # 1 hour – emails, meetings
TTL_METADATA = 86400  # 24 hours – field lists, views (rarely change)

DEFAULT_TTL_SECONDS = TTL_COMMS


def _summarize_youtube_transcript(result: dict) -> dict:
    transcript = result["transcript"]
    preview = transcript[:1200]
    if len(transcript) > len(preview):
        preview += "... [truncated]"
    return {
        "title": "YouTube transcript",
        "subtitle": f"{len(transcript)} of {result['total_chars']} chars",
        "videoId": result["videoId"],
        "url": result["url"],
        "language_code": result["language_code"],
        "is_generated": result["is_generated"],
        "truncated": result["truncated"],
        "total_chars": result["total_chars"],
        "next_start_seconds": result["next_start_seconds"],
        "duration_seconds": result["duration_seconds"],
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


class DatasetDeclaration(NamedTuple):
    """Where a view-bindable tool result keeps its rows, column schema and truncation flag."""

    items_key: str
    columns_key: str
    truncated_key: str | None
    periods: DatasetPeriods | None
    note_key: str | None
    forecast_levels_key: str | None


# allow[ASYNC-3/module-global-state:import-time-registry]: filled by register_cached_tool while tool modules import
_REGISTRY: dict[str, _CacheConfig] = {
    "get_youtube_transcript": _CacheConfig(_summarize_youtube_transcript, "transcript", TTL_METADATA),
}

_ARTIFACT_SUMMARIZERS_INIT_LOCK = threading.Lock()
_ARTIFACT_SUMMARIZERS_INITIALIZED = threading.Event()


def ensure_artifact_result_summarizers_initialized() -> None:
    """Import artifact defaults so ARTIFACT.py files register their cached-tool summarizers.

    An import failure propagates to the caller; initialization is attempted again on the next call.
    """
    if _ARTIFACT_SUMMARIZERS_INITIALIZED.is_set():
        return

    with _ARTIFACT_SUMMARIZERS_INIT_LOCK:
        if _ARTIFACT_SUMMARIZERS_INITIALIZED.is_set():
            return

        defaults.load_artifact_defaults()
        _ARTIFACT_SUMMARIZERS_INITIALIZED.set()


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
