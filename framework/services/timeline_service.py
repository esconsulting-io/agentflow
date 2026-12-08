"""
TimelineBuilder: transforms raw conversation_parts into UI-ready timeline messages.

Pure service-layer utility. The builder converts flat DB rows into a nested
event structure with unifiedEvents for tool/sub-agent execution trees, and is
consumed by the conversation-timeline endpoint.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, cast

from framework.agents.display_name import resolve_tool_display_name
from framework.agents.sub_agent_model_choice import recorded_requested_arguments
from framework.artifacts.progress import ARTIFACT_RESULT_DELTA_CONTENT_TYPE
from framework.batch.job_store import async_job_id
from framework.context_usage import public_context_usage_from_metrics
from framework.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    AGENT_TRANSCRIPT_PART_TYPES,
    CONVERSATION_RUN_OPEN_STATUSES,
    EXPERIMENT_ORIGIN_TYPE,
    SYSTEM_EVENT_PART_TYPES,
    ConversationPartData,
    ConversationRunData,
    compare_variant_group,
    compare_variant_index,
    conversation_part_attachment_reference_ids,
    is_trace_phase_request_part_type,
    is_trace_phase_response_part_type,
    split_compare_variant_root_call_id,
)
from framework.guardrails.review import (
    guardrail_review_from_assistant_extra,
    guardrail_review_from_run_metadata,
    index_runs_by_message_id,
)
from framework.json_types import JsonObject
from framework.knowledge.retrieval_mode import RETRIEVAL_MODES
from framework.llm.model_registry import get_model_provider
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalStatus, ApprovalTimelineState
from framework.models.enums import CACHED_TOOL_RESULT_KEY
from framework.models.events import Event, is_nonblocking_question_content
from framework.observability.request_debug import DEBUG_CAPTURE_METRIC_KEY
from framework.services.agent_chat_error_classifier import classification_from_error_info, project_public_error_content
from framework.services.chat_configuration_events import chat_configuration_event_part_id
from framework.services.child_notice_receipts import is_root_receipt
from framework.services.delegation_timeline import project_delegation_timelines
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_USER_STOPPED,
    is_execution_request_part_type,
    is_execution_response_part_type,
    validate_terminal_outcome,
)
from framework.services.system_events import (
    QUESTION_ANSWERS_METADATA_KEY,
    QUESTION_REQUEST_ID_METADATA_KEY,
    SystemEventTimelinePosition,
    SystemEventTriggerType,
    project_system_event_timeline_metadata,
    system_event_timeline_position,
)
from framework.tools.argument_locks import FILLED_ARGUMENTS_KEY
from framework.tools.progress import get_live_stream_content_type
from framework.tools.result_serialization import tool_result_from_storage
from framework.tools.tool import bounded_tool_result_to_jsonable

logger = get_logger()


def _execution_error_content(error_info: dict[str, Any], output_data: Any) -> dict[str, Any]:
    """Restore public executable diagnostics retained in the durable result.

    Dispatch historically stored only error_message in error_info. The result
    still carries the canonical error envelope, including connection actions.
    Project its declared diagnostic fields, not arbitrary tool output.
    """
    if (
        not isinstance(output_data, dict)
        or not isinstance(output_data.get("error_type"), str)
        or not isinstance(output_data.get("error_message"), str)
        or error_info.get("error_type") not in (None, output_data["error_type"])
    ):
        return project_public_error_content(error_info)
    return project_public_error_content({**output_data, **error_info})


def _is_timeline_execution_request_part_type(part_type: str | None) -> bool:
    return is_execution_request_part_type(part_type) or is_trace_phase_request_part_type(part_type)


def _is_timeline_execution_response_part_type(part_type: str | None) -> bool:
    return is_execution_response_part_type(part_type) or is_trace_phase_response_part_type(part_type)


_TRACE_PHASE_METADATA_KEYS = (
    "trace_phase",
    "phase_name",
    "role",
    "call_type",
    "executable_type",
    "executable_name",
    "label",
)

_INTERACTION_PROJECTION_METADATA_KEYS = (
    "interaction_event_type",
    "approval_event_type",
    "interaction_payload",
    "approval_payload",
)

_PENDING_INTERACTION_EVENT_TYPES = frozenset(
    {
        "approval_required",
        "approval_pending",
        "question_required",
    }
)

_TRANSCRIPT_DISPLAY_BY_PART_TYPE = {
    AGENT_REASONING_PART_TYPE: ("Reasoning output", "reasoning"),
    AGENT_TEXT_PART_TYPE: ("Text output", "text"),
}


def _cap_output_for_timeline(output_data: Any, extra_metadata: dict[str, Any], *, call_type: str) -> Any:
    """Use cached summary or a bounded live-result preview for timeline display.

    Tools registered in the summarizer registry produce a compact summary
    stored in extra_metadata.cached_tool_result. Use that instead of the
    full output_data to keep the timeline API response small. Bound uncached
    output as its live event was; the stored row remains unchanged. Decode
    tool storage envelopes before bounding, without changing sub-agent payloads.
    """
    if call_type == "tool":
        output_data = tool_result_from_storage(output_data, metadata=extra_metadata)
    cached = extra_metadata.get(CACHED_TOOL_RESULT_KEY)
    if not cached or not isinstance(cached, dict):
        return bounded_tool_result_to_jsonable(output_data, retain_full_result=False)
    summary = cached.get("summary")
    if not summary or not isinstance(summary, dict):
        return bounded_tool_result_to_jsonable(output_data, retain_full_result=False)
    cache_id = cached.get("cache_id")
    return {**summary, **({"cache_id": cache_id} if cache_id else {})}


def _trace_phase_metadata(extra_metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Return diagnostic phase identity fields for hydrated timeline events."""
    if not isinstance(extra_metadata, dict) or extra_metadata.get("trace_phase") is not True:
        return {}
    phase_name = extra_metadata.get("phase_name")
    if not isinstance(phase_name, str) or not phase_name:
        return {}
    return {key: extra_metadata[key] for key in _TRACE_PHASE_METADATA_KEYS if key in extra_metadata}


def _terminal_outcome_metadata(extra_metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Return exact terminal outcome metadata from persisted execution state."""
    if isinstance(extra_metadata, dict) and "terminal_outcome" in extra_metadata:
        try:
            return {"terminal_outcome": validate_terminal_outcome(extra_metadata["terminal_outcome"])}
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Ignoring invalid persisted terminal outcome metadata while building timeline",
                data={"terminal_outcome": extra_metadata.get("terminal_outcome"), "error": str(exc)},
            )
    return {}


def _transcript_event_metadata(part: ConversationPartData, *, default_show_in_timeline: bool) -> dict[str, Any]:
    """Return stable trace labels for transcript deltas without changing chat storage semantics."""
    display_name, content_type = _TRANSCRIPT_DISPLAY_BY_PART_TYPE[part.part_type]
    metadata: dict[str, Any] = {
        "content_type": content_type,
        "display_name": part.display_metadata.get("display_name") or display_name,
        "label": part.display_metadata.get("label") or display_name,
        "show_in_timeline": part.extra_metadata.get("show_in_timeline", default_show_in_timeline),
    }
    trace_phase_name = part.extra_metadata.get("trace_phase_name")
    if isinstance(trace_phase_name, str) and trace_phase_name:
        metadata["trace_transcript"] = bool(part.extra_metadata.get("trace_transcript"))
        metadata["trace_phase_name"] = trace_phase_name
    if part.display_metadata.get("show_in_panel") is not None:
        metadata["show_in_panel"] = part.display_metadata.get("show_in_panel")
    return metadata


def _interaction_warning_data(
    part: ConversationPartData | None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "conversation_id": part.conversation_id if part else None,
        "part_id": part.id if part else None,
        "call_id": part.call_id if part else None,
        "parent_call_id": part.parent_call_id if part else None,
        "root_call_id": part.root_call_id if part else None,
        "seq": part.seq if part else None,
    }
    if extra:
        data.update(extra)
    return data


def _interaction_event_type(
    extra_metadata: dict[str, Any] | None,
    *,
    part: ConversationPartData | None = None,
) -> str | None:
    """Return the persisted user-interaction event type for a timeline projection."""
    if extra_metadata is None:
        return None
    if not isinstance(extra_metadata, dict):
        logger.warning(
            "Timeline interaction projection metadata is malformed",
            event="timeline.interaction_projection_metadata_malformed",
            data=_interaction_warning_data(part, {"metadata_type": type(extra_metadata).__name__}),
        )
        return None
    event_type = extra_metadata.get("interaction_event_type")
    if not isinstance(event_type, str) or not event_type:
        # Read-only support for rows persisted by the original approval timeline projection.
        event_type = extra_metadata.get("approval_event_type")
    if isinstance(event_type, str) and event_type:
        return event_type
    if any(key in extra_metadata for key in _INTERACTION_PROJECTION_METADATA_KEYS):
        logger.warning(
            "Timeline interaction projection metadata is missing an event type",
            event="timeline.interaction_projection_event_type_missing",
            data=_interaction_warning_data(part, {"metadata_keys": sorted(str(key) for key in extra_metadata)}),
        )
    return None


def _is_interaction_projection_part(part: ConversationPartData) -> bool:
    return (
        part.part_type == AGENT_TEXT_PART_TYPE and _interaction_event_type(part.extra_metadata, part=part) is not None
    )


_ASSISTANT_NUMERIC_METADATA_KEYS = (
    "primary_total_tokens",
    "primary_input_tokens",
    "primary_output_tokens",
    "primary_cache_read_tokens",
    "primary_cache_creation_tokens",
    "primary_total_cost_usd",
    "primary_input_cost_usd",
    "primary_output_cost_usd",
    "primary_cached_cost_usd",
    "primary_cache_write_cost_usd",
    "primary_context_window_size",
    "primary_context_usage_percentage",
)
_ASSISTANT_COST_METADATA_KEYS = frozenset(
    {
        "primary_total_cost_usd",
        "primary_input_cost_usd",
        "primary_output_cost_usd",
        "primary_cached_cost_usd",
        "primary_cache_write_cost_usd",
    }
)
_CANONICAL_COST_PATTERN = re.compile(r"^(?:0|[1-9]\d*)(?:\.\d+)?$")
_EXACT_COST_SOURCES = frozenset({"published_rate", "provider_reported_total"})


def _metric_number(metrics: dict[str, Any], key: str) -> int | float | None:
    value = metrics.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _metric_cost(metrics: dict[str, Any], key: str) -> str | None:
    value = metrics.get(key)
    if isinstance(value, str) and _CANONICAL_COST_PATTERN.fullmatch(value):
        return value
    return None


def _is_invalid_metric_number(key: str, value: Any) -> bool:
    if key in _ASSISTANT_COST_METADATA_KEYS:
        return _metric_cost({key: value}, key) is None and value is not None
    return value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)))


def _warn_invalid_metric_numbers(metrics: dict[str, Any], *, call_id: str | None) -> None:
    invalid_metrics = [
        {"metric_key": key, "metric_type": type(metrics[key]).__name__}
        for key in _ASSISTANT_NUMERIC_METADATA_KEYS
        if key in metrics and _is_invalid_metric_number(key, metrics[key])
    ]
    if not invalid_metrics:
        return
    logger.warning(
        "Timeline assistant metadata rejected non-numeric LLM metrics",
        event="timeline.assistant_metadata_metrics_invalid",
        data={
            "call_id": call_id,
            "metrics": invalid_metrics,
        },
    )


def _metric_string(metrics: dict[str, Any], key: str) -> str | None:
    value = metrics.get(key)
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped


def _metric_pricing_basis(metrics: dict[str, Any], *, call_id: str | None) -> dict[str, Any] | None:
    value = metrics.get("primary_pricing_basis")
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    logger.warning(
        "Timeline assistant metadata rejected invalid pricing basis",
        event="timeline.assistant_metadata_pricing_basis_invalid",
        data={"call_id": call_id, "metric_type": type(value).__name__},
    )
    return None


def _provider_for_assistant_metadata(metrics: dict[str, Any], model: Any, call_id: str | None) -> str | None:
    recorded_provider = _metric_string(metrics, "primary_provider")
    if recorded_provider:
        return recorded_provider
    if not isinstance(model, str) or not model:
        return None
    try:
        provider = get_model_provider(model, default=None)
    except Exception as exc:  # noqa: BLE001 - timeline hydration should not fail on registry lookup
        logger.warning(
            "Timeline assistant metadata provider lookup failed",
            event="timeline.assistant_metadata_provider_lookup_failed",
            data={"call_id": call_id, "model": model, "error": str(exc)},
        )
        return None
    if provider:
        return provider
    if "/" in model:
        return model.split("/", 1)[0]
    logger.warning(
        "Timeline assistant metadata could not derive LLM provider",
        event="timeline.assistant_metadata_provider_missing",
        data={"call_id": call_id, "model": model},
    )
    return None


def build_assistant_metadata(
    metric: Any | None,
    call_id: str | None,
) -> JsonObject:
    """Build flat metadata dict for an assistant message.

    Uses only primary per-request values from custom_metrics (persisted during
    execution). Missing metric data is logged loudly so persistence/data-shape
    issues are visible and can be fixed at write-time.
    """
    if not metric:
        raise ValueError(f"Missing execution metric for assistant message metadata (call_id={call_id})")

    cm = getattr(metric, "custom_metrics", None) or {}
    model = _metric_string(cm, "primary_model")
    if model is None:
        raise ValueError(
            "Execution metric primary_model must be a non-empty string "
            f"(call_id={call_id} metric_id={getattr(metric, 'id', None)} "
            f"conversation_id={getattr(metric, 'conversation_id', None)})"
        )
    required_keys = (
        "primary_total_tokens",
        "primary_context_window_size",
        "primary_context_usage_percentage",
    )
    missing_keys = [k for k in required_keys if cm.get(k) is None]
    if missing_keys:
        raise ValueError(
            "Execution metric missing primary custom_metrics "
            f"{missing_keys} (call_id={call_id} metric_id={getattr(metric, 'id', None)} "
            f"conversation_id={getattr(metric, 'conversation_id', None)})"
        )

    _warn_invalid_metric_numbers(cm, call_id=call_id)

    pricing_basis = _metric_pricing_basis(cm, call_id=call_id)
    has_exact_cost = pricing_basis is not None and pricing_basis.get("cost_source") in _EXACT_COST_SOURCES
    total_cost = _metric_cost(cm, "primary_total_cost_usd") if has_exact_cost else None
    result = {
        "provider": _provider_for_assistant_metadata(cm, model, call_id),
        "model": model,
        "tokens": _metric_number(cm, "primary_total_tokens"),
        "input_tokens": _metric_number(cm, "primary_input_tokens"),
        "output_tokens": _metric_number(cm, "primary_output_tokens"),
        "cached_tokens": _metric_number(cm, "primary_cache_read_tokens"),
        "cache_write_tokens": _metric_number(cm, "primary_cache_creation_tokens"),
        "cost": total_cost,
        "total_cost_usd": total_cost,
        "input_cost_usd": _metric_cost(cm, "primary_input_cost_usd") if has_exact_cost else None,
        "output_cost_usd": _metric_cost(cm, "primary_output_cost_usd") if has_exact_cost else None,
        "cached_cost_usd": _metric_cost(cm, "primary_cached_cost_usd") if has_exact_cost else None,
        "cache_write_cost_usd": _metric_cost(cm, "primary_cache_write_cost_usd") if has_exact_cost else None,
        "duration": getattr(metric, "duration_ms", None),
        "context_window_size": _metric_number(cm, "primary_context_window_size"),
        "context_usage_percentage": _metric_number(cm, "primary_context_usage_percentage"),
    }
    for metric_key, metadata_key in (
        ("primary_requested_model", "requested_model"),
        ("primary_resolved_model", "resolved_model"),
    ):
        identity = _metric_string(cm, metric_key)
        if identity is not None:
            result[metadata_key] = identity
    context_usage = public_context_usage_from_metrics(cm)
    if context_usage is not None:
        result["context_usage"] = context_usage
    if cm.get(DEBUG_CAPTURE_METRIC_KEY) is True:
        result[DEBUG_CAPTURE_METRIC_KEY] = True
    reasoning = cm.get("primary_reasoning_effort")
    if reasoning is not None:
        result["reasoning_effort"] = reasoning
    if has_exact_cost:
        result["pricing_basis"] = pricing_basis
    return result


class TimelineBuilder:
    """Transforms raw conversation parts into UI-ready timeline messages.

    Usage::

        builder = TimelineBuilder(parts, metrics, attachments, conversation_metadata)
        messages = builder.build()
    """

    def __init__(
        self,
        parts: list[ConversationPartData],
        metrics: list[Any],
        attachments: list[Any] | None = None,
        conversation_metadata: JsonObject | None = None,
        runs: list[ConversationRunData] | None = None,
        memory_recall_viewer_user_id: str | None = None,
        budget_warnings_by_part_id: dict[str, JsonObject] | None = None,
        approval_states: list[ApprovalTimelineState] | None = None,
        conversation_origin_type: str | None = None,
        conversation_origin_metadata: JsonObject | None = None,
    ) -> None:
        self._parts = parts
        self._metrics = metrics
        self._attachments = attachments or []
        self._conversation_metadata = conversation_metadata or {}
        self._evaluation_input = (
            conversation_origin_type == EXPERIMENT_ORIGIN_TYPE
            and conversation_origin_metadata is not None
            and conversation_origin_metadata.get("surface") == "internal_eval"
        )
        self._runs_by_message_id = index_runs_by_message_id(runs or [])
        # Root identity also covers retained retries and model-comparison siblings.
        self._runs_by_root_call_id = {run.root_call_id: run for run in reversed(runs or []) if run.root_call_id}
        self._memory_recall_viewer_user_id = memory_recall_viewer_user_id
        self._budget_warnings_by_part_id = budget_warnings_by_part_id or {}
        self._approval_states = {state.request_id: state for state in approval_states or []}

        # Lookup tables built during _prepare()
        self._attachments_by_id: dict[str, list[dict[str, Any]]] = {}
        self._metrics_by_call_id: dict[str, Any] = {}
        self._root_parts: list[ConversationPartData] = []
        self._chat_configuration_user_seqs_by_event_id: dict[str, int] = {}
        self._children_by_parent: dict[str, list[ConversationPartData]] = {}
        self._response_parts_by_call_id: dict[str, ConversationPartData] = {}
        self._execution_ends: dict[str, datetime] = {}
        self._execution_stops: dict[str, datetime] = {
            call_id: self._timeline_datetime(run.completed_at)
            for call_id, run in self._runs_by_root_call_id.items()
            if run.status in {"failed", "cancelled"}
            and run.completed_at is not None
            # Recovery settles durable state at discovery, not at the execution's actual end.
            and run.metadata.get("orphan_recovered") is not True
            and (run.error_info is None or run.error_info.get("error_type") != "APPROVAL_ORPHANED")
        }
        self._compare_group_root_counts: dict[str, int] = {}
        self._system_generated: bool = False
        self._first_user_part_id: str | None = None
        self._nonblocking_question_answers: dict[str, dict[str, Any]] = {}
        self._prepared = False

    @staticmethod
    def has_approval_requests(parts: list[ConversationPartData]) -> bool:
        return any(
            _interaction_event_type(part.extra_metadata, part=part) in {"approval_required", "approval_pending"}
            for part in parts
        )

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def build(self) -> list[JsonObject]:
        """Build and return the full timeline message list."""
        if not self._parts:
            return []

        self._prepare()
        turns = self._group_into_turns()
        ui_messages = self._build_ui_messages(turns)

        ui_messages.sort(
            key=lambda m: (
                int(m.get("_timeline_sort_seq", m.get("seq") or 0)),
                int(m.get("_timeline_sort_priority", 1)),
                int(m.get("seq") or 0),
                int(m.get("timestamp") or 0),
                str(m.get("id") or ""),
            )
        )
        for message in ui_messages:
            message.pop("_timeline_sort_seq", None)
            message.pop("_timeline_sort_priority", None)
        return project_delegation_timelines(ui_messages)

    def visible_assistant_part_ids(self) -> set[str]:
        """Return agent part IDs that correspond to rendered assistant messages."""
        if not self._parts:
            return set()

        self._prepare()
        visible_ids: set[str] = set()
        for turn_parts in self._group_into_turns():
            _, non_sc_parts = self._extract_system_events(turn_parts)
            if not non_sc_parts:
                continue
            visible_agent_parts = [
                p
                for p in non_sc_parts
                if p.part_type == AGENT_TEXT_PART_TYPE and not _is_interaction_projection_part(p)
            ]
            if visible_agent_parts and visible_agent_parts[-1].id:
                visible_ids.add(visible_agent_parts[-1].id)
        return visible_ids

    # ------------------------------------------------------------------
    # Phase 1: Prepare lookup tables
    # ------------------------------------------------------------------

    def _prepare(self) -> None:
        """Index parts, attachments, and metrics for fast lookup."""
        if self._prepared:
            return

        # Attachments by part_id
        unlinked_count = 0
        for att in self._attachments:
            att_key = getattr(att, "part_id", None)
            if att_key:
                self._attachments_by_id.setdefault(att_key, []).append(
                    {
                        "file_id": att.id,
                        "original_name": att.filename,
                        "file_type": att.file_type,
                        "file_size": att.file_size,
                        "estimated_tokens": att.metadata.get("estimated_tokens") if att.metadata else None,
                        "summary": att.metadata.get("summary") if att.metadata else None,
                    }
                )
            else:
                unlinked_count += 1
        if unlinked_count:
            logger.warning(f"Timeline: {unlinked_count} of {len(self._attachments)} attachments have no part_id")

        # Metrics by call_id
        self._metrics_by_call_id = {m.call_id: m for m in self._metrics}

        # Partition parts into root vs nested
        compare_group_roots: dict[str, set[str]] = {}
        for p in self._parts:
            if (
                p.call_id
                and p.completed_at is not None
                and p.status in {"completed", "failed", "cancelled", "cancelled_partial"}
                and (
                    is_execution_request_part_type(p.part_type)
                    or is_execution_response_part_type(p.part_type)
                    or p.status in {"cancelled", "cancelled_partial"}
                )
            ):
                ended_at = self._timeline_datetime(p.completed_at)
                previous = self._execution_ends.get(p.call_id)
                self._execution_ends[p.call_id] = min(previous, ended_at) if previous else ended_at
                if p.status != "completed":
                    previous_stop = self._execution_stops.get(p.call_id)
                    self._execution_stops[p.call_id] = min(previous_stop, ended_at) if previous_stop else ended_at
            if p.parent_call_id is None:
                self._root_parts.append(p)
                if (
                    p.part_type in SYSTEM_EVENT_PART_TYPES
                    and p.extra_metadata.get("trigger_type") == SystemEventTriggerType.QUESTION_ANSWERED.value
                ):
                    self._nonblocking_question_answers[p.extra_metadata[QUESTION_REQUEST_ID_METADATA_KEY]] = (
                        p.extra_metadata[QUESTION_ANSWERS_METADATA_KEY]
                    )
                if p.part_type == "user":
                    self._chat_configuration_user_seqs_by_event_id[chat_configuration_event_part_id(p.id, "model")] = (
                        p.seq
                    )
                    self._chat_configuration_user_seqs_by_event_id[
                        chat_configuration_event_part_id(p.id, "root_agent")
                    ] = p.seq
            else:
                self._children_by_parent.setdefault(p.parent_call_id, []).append(p)
            if (
                _is_timeline_execution_response_part_type(p.part_type)
                and isinstance(p.call_id, str)
                and p.call_id.strip()
            ):
                self._response_parts_by_call_id[p.call_id] = p
            # Every assistant message asks whether its root execution shares a
            # compare group with siblings. Counting the distinct roots per group
            # once keeps that an O(1) lookup instead of a parts scan per message.
            root_call_id = p.root_call_id
            compare_group = compare_variant_group(root_call_id)
            if root_call_id and compare_group:
                compare_group_roots.setdefault(compare_group, set()).add(root_call_id)
        self._compare_group_root_counts = {group: len(roots) for group, roots in compare_group_roots.items()}

        self._add_transcriptless_root_anchors()
        self._system_generated = bool(self._conversation_metadata.get("system_generated"))
        sorted_roots = sorted(self._root_parts, key=self._part_sort_key)
        self._first_user_part_id = next((p.id for p in sorted_roots if p.part_type == "user"), None)
        self._prepared = True

    def _add_transcriptless_root_anchors(self) -> None:
        """Expose executions and pending interactions before the root emits text."""
        root_transcript_call_ids = {
            part.call_id
            for part in self._root_parts
            if part.part_type in AGENT_TRANSCRIPT_PART_TYPES
            and not _is_interaction_projection_part(part)
            and isinstance(part.call_id, str)
            and part.call_id
            and part.call_id.strip() == part.call_id
        }
        anchors_by_root_call_id: dict[str, ConversationPartData] = {}
        for part in self._parts:
            pending_interaction = (
                part.part_type == AGENT_TEXT_PART_TYPE
                and _interaction_event_type(part.extra_metadata, part=part) in _PENDING_INTERACTION_EVENT_TYPES
            )
            root_execution = is_execution_request_part_type(part.part_type) and part.parent_call_id == part.root_call_id
            if not (pending_interaction or root_execution):
                continue
            root_call_id = part.root_call_id
            if (
                not isinstance(root_call_id, str)
                or not root_call_id
                or root_call_id.strip() != root_call_id
                or root_call_id in root_transcript_call_ids
            ):
                continue
            current_anchor = anchors_by_root_call_id.get(root_call_id)
            if current_anchor is None or self._part_sort_key(part) < self._part_sort_key(current_anchor):
                anchors_by_root_call_id[root_call_id] = part

        self._root_parts.extend(
            part.model_copy(
                update={
                    "call_id": root_call_id,
                    "parent_call_id": None,
                    "root_call_id": root_call_id,
                }
            )
            for root_call_id, part in anchors_by_root_call_id.items()
        )

    # ------------------------------------------------------------------
    # Phase 2: Group root parts into turns
    # ------------------------------------------------------------------

    def _group_into_turns(self) -> list[list[ConversationPartData]]:
        """Bundle root parts into conversational turns.

        A turn starts with a user part and collects subsequent non-user parts
        until the next user part. Background completion parts are emitted as
        standalone assistant turns.
        """
        turns: list[list[ConversationPartData]] = []
        current_turn: list[ConversationPartData] = []
        for p in sorted(self._root_parts, key=self._part_sort_key):
            if p.part_type == "user":
                if current_turn:
                    turns.append(current_turn)
                current_turn = [p]
            elif self._is_background_agent_part(p):
                if current_turn:
                    turns.append(current_turn)
                    current_turn = []
                turns.append([p])
            else:
                current_turn.append(p)
        if current_turn:
            turns.append(current_turn)
        return [split for turn in turns for split in self._split_compare_variant_turn(turn)]

    @staticmethod
    def _split_compare_variant_turn(turn: list[ConversationPartData]) -> list[list[ConversationPartData]]:
        """Give each compare variant in a turn its own assistant message.

        A turn collects every non-user part after its user part, so without this
        the variants of one compare turn would concatenate into a single
        assistant message and the UI would never see cards to choose between.
        Variants are distinct root executions sharing one user part, so the turn
        is split by root execution — variant 0 keeps the user part (it anchors
        the turn), and each later variant becomes a standalone assistant turn.

        Only parts that carry a root execution decide the split. Turn-level
        parts are written without one — the user part, plus system events such
        as the model-change and cancellation pills — and a model change is the
        very thing that triggers a compare turn, so treating an unattributed
        root as its own group would collapse the split on reload.
        """
        roots = {part.root_call_id for part in turn if part.part_type != "user" and part.root_call_id}
        if len(roots) < 2 or len({compare_variant_group(root) for root in roots}) != 1:
            return [turn]

        by_variant: dict[int, list[ConversationPartData]] = {}
        for part in turn:
            if part.part_type == "user":
                by_variant.setdefault(0, []).insert(0, part)
                continue
            # An unattributed part indexes to variant 0, so it rides with the
            # user part in the turn-anchoring message rather than duplicating.
            by_variant.setdefault(compare_variant_index(part.root_call_id), []).append(part)
        return [by_variant[index] for index in sorted(by_variant)]

    # ------------------------------------------------------------------
    # Phase 3: Build execution event trees
    # ------------------------------------------------------------------

    def _memory_recall_content(self, part: ConversationPartData | None) -> dict[str, Any] | None:
        if part is None or not isinstance(part.enrichment_data, dict):
            return None
        recall_metadata = part.enrichment_data.get("archival_recall")
        if not isinstance(recall_metadata, dict):
            return None
        if (
            self._memory_recall_viewer_user_id is None
            or recall_metadata.get("owner_user_id") != self._memory_recall_viewer_user_id
        ):
            return None
        return {
            "count": recall_metadata["count"],
            "memories": recall_metadata["memories"],
        }

    def _build_memory_recall_event(
        self,
        part: ConversationPartData | None,
        *,
        call_id: str | None,
        parent_call_id: str | None,
        root_call_id: str | None,
        seq: int,
        call_name: str,
    ) -> dict[str, Any] | None:
        recall_content = self._memory_recall_content(part)
        if recall_content is None:
            return None
        return {
            "type": "delta",
            "call_id": call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "content": recall_content,
            "metadata": {"content_type": "memory_recall", "show_in_timeline": True},
            "timestamp": part.started_at.isoformat() if part and part.started_at else None,
            "call_type": "agent",
            "call_name": call_name,
            "seq": seq,
        }

    def _build_tool_events(
        self,
        ep: ConversationPartData,
    ) -> list[dict[str, Any]]:
        """Project execution events without rebasing conversation-wide durable seqs."""
        events: list[dict[str, Any]] = []
        if not ep.call_id:
            raise ValueError("A timeline execution request requires its call_id")
        response_part = (
            self._response_parts_by_call_id.get(ep.call_id)
            if isinstance(ep.call_id, str) and ep.call_id.strip()
            else None
        )
        dm = ep.display_metadata
        call_type = self._call_type(ep.part_type)

        # Format missing/raw tool labels at read time; retain authored labels
        # and persisted execution identity without rewriting conversation parts.
        display_label = (
            resolve_tool_display_name(name=ep.tool_name or "", decorator_label=dm.get("display_name"))
            if call_type == "tool"
            else dm.get("display_name") or ep.tool_name
        )
        input_payload = ep.input_data if isinstance(ep.input_data, dict) else {}
        is_non_blocking = input_payload.get("blocking") is False
        execution_status = response_part.status if response_part is not None else ep.status

        events.extend(
            self._tool_opening_events(
                ep, ep.call_id, response_part, display_label, call_type, is_non_blocking, execution_status
            )
        )

        # Keep nested content at its conversation-wide persisted position.
        if ep.call_id and ep.call_id in self._children_by_parent:
            for child in sorted(self._children_by_parent[ep.call_id], key=self._child_sort_key):
                events.extend(self._tool_child_events(ep, child, call_type=call_type, display_label=display_label))

        terminal_event = self._tool_terminal_event(
            ep, response_part, events, dm, display_label, call_type, is_non_blocking, execution_status
        )
        if terminal_event is not None:
            events.append(terminal_event)
        return events

    def _tool_opening_events(
        self,
        ep: ConversationPartData,
        call_id: str,
        response_part: ConversationPartData | None,
        display_label: str | None,
        call_type: str,
        is_non_blocking: bool,
        execution_status: str | None,
    ) -> list[dict[str, Any]]:
        """Return the start event plus any saved live-output delta that open one execution's span."""
        dm = ep.display_metadata
        start_seq = ep.seq if ep.seq is not None else 0
        events: list[dict[str, Any]] = [
            {
                "type": "start",
                "call_id": ep.call_id,
                "parent_call_id": ep.parent_call_id,
                "root_call_id": ep.root_call_id or ep.call_id,
                "content": {"input": self._input_as_run(ep)},
                "display_config": {
                    "icon": dm.get("icon"),
                    "icon_color": dm.get("icon_color"),
                    "animation_type": dm.get("animation_type"),
                    "title": display_label,
                },
                "metadata": {
                    "display_name": display_label,
                    "content_type": dm.get("content_type"),
                    "non_blocking": is_non_blocking,
                    "execution_status": execution_status,
                    "show_prompt_to_user": dm.get("show_prompt_to_user", False),
                    "show_in_timeline": dm.get("show_in_timeline", True),
                    "show_in_panel": dm.get("show_in_panel", False),
                    "source_type": dm.get("source_type"),
                    **(
                        {
                            "task_id": async_job_id(
                                "sub_agent" if call_type == "sub_agent" else "tool", ep.conversation_id, call_id
                            ),
                            **(
                                {"continued_from_task_id": ep.extra_metadata["continued_from_task_id"]}
                                if "continued_from_task_id" in ep.extra_metadata
                                else {}
                            ),
                        }
                        if is_non_blocking
                        else {}
                    ),
                    **_trace_phase_metadata(ep.extra_metadata),
                    **({"mocked": True} if ep.extra_metadata.get("mocked") is True else {}),
                },
                "timestamp": ep.started_at.isoformat() if ep.started_at else None,
                "call_type": call_type,
                "call_name": ep.tool_name,
                "seq": start_seq,
            }
        ]
        live_output = ep.output_data if isinstance(ep.output_data, dict) else None
        live_content_type = get_live_stream_content_type(live_output)
        # Saved artifact snapshots synchronize open panels even when the tool
        # completes between conversation-stream polls. Transient progress does not.
        if response_part is not None and (
            not live_output
            or live_content_type != ARTIFACT_RESULT_DELTA_CONTENT_TYPE
            or not isinstance(live_output.get("updated_at"), str)
        ):
            live_output = None
        if live_output and live_content_type:
            events.append(
                {
                    "type": "delta",
                    "call_id": ep.call_id,
                    "parent_call_id": ep.parent_call_id,
                    "root_call_id": ep.root_call_id or ep.call_id,
                    "content": live_output,
                    "metadata": {
                        "content_type": live_content_type,
                        "live_output": True,
                        "show_in_panel": dm.get("show_in_panel", False),
                        "execution_status": execution_status,
                    },
                    "timestamp": ep.started_at.isoformat() if ep.started_at else None,
                    "call_type": call_type,
                    "call_name": ep.tool_name,
                    "seq": start_seq + 1,
                }
            )
        return events

    def _tool_child_events(
        self,
        ep: ConversationPartData,
        child: ConversationPartData,
        *,
        call_type: str,
        display_label: str | None,
    ) -> list[dict[str, Any]]:
        """Project one nested part at its conversation-wide persisted position."""
        events: list[dict[str, Any]] = []
        child_seq = child.seq if child.seq is not None else 0
        child_extra = child.extra_metadata
        interaction_event_type = _interaction_event_type(child_extra, part=child)

        if child.part_type == "user":
            memory_recall_event = self._build_memory_recall_event(
                child,
                call_id=ep.call_id,
                parent_call_id=ep.parent_call_id,
                root_call_id=ep.root_call_id or ep.call_id,
                seq=child_seq,
                call_name=ep.tool_name or display_label or "Agent",
            )
            if memory_recall_event is not None:
                events.append(memory_recall_event)

        if child.part_type == AGENT_TEXT_PART_TYPE and interaction_event_type is not None:
            events.append(
                self._interaction_event(
                    child,
                    event_type=interaction_event_type,
                    call_id=ep.call_id,
                    parent_call_id=ep.parent_call_id,
                    root_call_id=ep.root_call_id or ep.call_id,
                    call_type=call_type,
                    call_name=ep.tool_name,
                    seq=child_seq,
                )
            )
        elif child.part_type == AGENT_REASONING_PART_TYPE and child.content:
            child_metadata = _transcript_event_metadata(child, default_show_in_timeline=False)
            events.append(
                {
                    "type": "delta",
                    "call_id": ep.call_id,
                    "parent_call_id": ep.parent_call_id,
                    "root_call_id": ep.root_call_id or ep.call_id,
                    "content": child.content,
                    "metadata": child_metadata,
                    "timestamp": child.started_at.isoformat() if child.started_at else None,
                    "call_type": call_type,
                    "call_name": ep.tool_name,
                    "seq": child_seq,
                }
            )
        elif child.part_type == AGENT_TEXT_PART_TYPE and child.content:
            child_metadata = _transcript_event_metadata(child, default_show_in_timeline=True)
            if "show_in_timeline" in child_extra:
                child_metadata["show_in_timeline"] = child_extra.get("show_in_timeline")
            for transcript_key in (
                "message_kind",
                "message_direction",
                "message_mode",
                "sub_agent_name",
                "source",
            ):
                if child_extra.get(transcript_key):
                    child_metadata[transcript_key] = child_extra.get(transcript_key)
            events.append(
                {
                    "type": "delta",
                    "call_id": ep.call_id,
                    "parent_call_id": ep.parent_call_id,
                    "root_call_id": ep.root_call_id or ep.call_id,
                    "content": child.content,
                    "metadata": child_metadata or None,
                    "timestamp": child.started_at.isoformat() if child.started_at else None,
                    "call_type": call_type,
                    "call_name": ep.tool_name,
                    "seq": child_seq,
                }
            )
        elif _is_timeline_execution_request_part_type(child.part_type):
            events.extend(self._build_tool_events(child))
        elif child.part_type in SYSTEM_EVENT_PART_TYPES:
            if child_extra.get("show_in_timeline") is False:
                return events
            events.append(
                {
                    "type": "event",
                    "id": child.id,
                    "role": "event",
                    "content": str(child_extra.get("trigger_display", "System update")),
                    "call_id": ep.call_id,
                    "parent_call_id": ep.parent_call_id,
                    "root_call_id": ep.root_call_id or ep.call_id,
                    "timestamp": self._to_timestamp_ms(child.started_at, child.completed_at),
                    "call_type": call_type,
                    "call_name": ep.tool_name,
                    "seq": child_seq,
                    "metadata": self._system_event_metadata(child_extra),
                }
            )
        elif (
            child.part_type == "user"
            and child.content
            and child_extra.get("ui_hidden") is not True
            and (child_extra.get("injected") or child_extra.get("message_kind") == "parent_agent_message")
        ):
            injected_metadata: dict[str, Any] = {
                "source": child_extra.get("source", "parent_agent"),
                "source_agent_name": child_extra.get("source_agent_name"),
                "injected": True,
            }
            for transcript_key in ("message_kind", "message_mode"):
                if child_extra.get(transcript_key):
                    injected_metadata[transcript_key] = child_extra.get(transcript_key)
            events.append(
                {
                    "type": "message",
                    "role": "injected_user",
                    "content": child.content,
                    "call_id": ep.call_id,
                    "parent_call_id": ep.parent_call_id,
                    "root_call_id": ep.root_call_id or ep.call_id,
                    "timestamp": child.started_at.isoformat() if child.started_at else None,
                    "call_type": call_type,
                    "call_name": ep.tool_name,
                    "seq": child_seq,
                    "metadata": injected_metadata,
                }
            )
        return events

    def _tool_terminal_event(
        self,
        ep: ConversationPartData,
        response_part: ConversationPartData | None,
        events: list[dict[str, Any]],
        dm: dict[str, Any],
        display_label: str | None,
        call_type: str,
        is_non_blocking: bool,
        execution_status: str | None,
    ) -> dict[str, Any] | None:
        """Return the end, error or cancelled event that closes an execution span, if any."""
        terminal_part = response_part or ep
        # Outbox response rows receive a storage seq at apply time, after the
        # live event. Retain the event's position, not that later storage seq.
        end_seq = terminal_part.extra_metadata.get("terminal_event_seq")
        if end_seq is None:
            end_seq = (
                response_part.seq
                if response_part is not None and response_part.seq is not None
                else max(event["seq"] for event in events) + 1
            )
        elif type(end_seq) is not int or end_seq < 0:
            raise ValueError("terminal_event_seq must be a non-negative integer")
        term_args = (ep, terminal_part, dm, display_label, call_type, is_non_blocking, execution_status, end_seq)
        if terminal_part.status == "completed" and terminal_part.completed_at:
            return self._end_event(*term_args)
        elif terminal_part.status == "failed" and terminal_part.error_info:
            return self._error_event(*term_args)
        elif terminal_part.status == "cancelled":
            return self._cancelled_event(*term_args)
        return None

    # ------------------------------------------------------------------
    # Phase 4: Build UI messages from turns
    # ------------------------------------------------------------------

    def _build_ui_messages(self, turns: list[list[ConversationPartData]]) -> list[dict[str, Any]]:
        """Transform grouped turns into UI-ready message dicts."""
        ui_messages: list[dict[str, Any]] = []
        execution_roots: set[str | None] = set()

        for turn_parts in turns:
            # Separate stored system-authored context/events from ordinary turn parts.
            sc_events, non_sc_parts = self._extract_system_events(turn_parts)
            if not non_sc_parts:
                ui_messages.extend(sc_events)
                continue
            ui_messages.extend(sc_events)
            turn_parts = non_sc_parts

            user_part = turn_parts[0] if turn_parts and turn_parts[0].part_type == "user" else None
            all_agent_parts = [p for p in turn_parts if p.part_type in AGENT_TRANSCRIPT_PART_TYPES]
            reasoning_agent_parts = [p for p in all_agent_parts if p.part_type == AGENT_REASONING_PART_TYPE]
            agent_parts = [p for p in all_agent_parts if p.part_type == AGENT_TEXT_PART_TYPE]

            # Emit user message
            user_msg = self._build_user_message(user_part)
            if user_msg is not None and not user_msg.get("_hide_user"):
                ui_messages.append(user_msg)

            if not all_agent_parts:
                # Execution-only anchors use the same message and event builder.
                all_agent_parts = [part for part in turn_parts if is_execution_request_part_type(part.part_type)]
                if not all_agent_parts:
                    continue

            # Receipts can split one execution across messages. Its execution tree has one owner.
            root_call_id = all_agent_parts[0].call_id
            asst_msg = self._build_assistant_message(
                user_part,
                all_agent_parts,
                agent_parts,
                reasoning_agent_parts,
                include_execution_parts=root_call_id not in execution_roots,
            )
            execution_roots.add(root_call_id)
            if user_part is not None and user_msg is not None and user_msg.get("role") == "user":
                asst_msg["request_user_part_id"] = user_part.id
            ui_messages.append(asst_msg)

        return ui_messages

    # ------------------------------------------------------------------
    # Sub-builders
    # ------------------------------------------------------------------

    def _extract_system_events(
        self,
        turn_parts: list[ConversationPartData],
    ) -> tuple[list[dict[str, Any]], list[ConversationPartData]]:
        """Split durable system events from regular conversation parts."""
        sc_events: list[dict[str, Any]] = []
        non_sc: list[ConversationPartData] = []
        for p in turn_parts:
            if p.part_type in SYSTEM_EVENT_PART_TYPES:
                sc_extra = p.extra_metadata
                if sc_extra.get("show_in_timeline") is False:
                    continue
                event = {
                    "type": "event",
                    "id": p.id,
                    "role": "event",
                    "content": str(sc_extra.get("trigger_display", "System update")),
                    "timestamp": self._to_timestamp_ms(p.started_at, p.completed_at),
                    "seq": p.seq,
                    "metadata": self._system_event_metadata(sc_extra),
                }
                if system_event_timeline_position(sc_extra) == SystemEventTimelinePosition.BEFORE_TURN_USER:
                    # Selector notices can be saved before their user row, which
                    # groups them with the preceding turn. Their durable ID owns
                    # the anchor; adjacency does not identify the affected turn.
                    user_seq = self._chat_configuration_user_seqs_by_event_id.get(p.id)
                    if user_seq is not None:
                        event["_timeline_sort_seq"] = user_seq
                        event["_timeline_sort_priority"] = 0
                sc_events.append(event)
            else:
                non_sc.append(p)
        return sc_events, non_sc

    def _build_user_message(self, user_part: ConversationPartData | None) -> dict[str, Any] | None:
        """Build a user message dict, or None if the part should be hidden entirely."""
        if user_part is None:
            return None

        user_extra = user_part.extra_metadata
        hide_system_seed = (
            self._system_generated and user_part.id == self._first_user_part_id and bool(user_extra.get("hidden"))
        )
        if (
            hide_system_seed
            or bool(user_extra.get("fully_hidden"))
            or is_root_receipt(
                part_type=user_part.part_type,
                parent_call_id=user_part.parent_call_id,
                extra_metadata=user_extra,
            )
        ):
            return {"_hide_user": True}

        ts_ms = self._to_timestamp_ms(user_part.started_at, user_part.completed_at)

        # Use this turn's persisted request, not the conversation's origin: a chat can mix human and automated turns.
        run = self._runs_by_message_id.get(user_part.id)
        accepted = run.metadata.get("accepted_request") if run is not None else None
        request = accepted.get("request") if isinstance(accepted, dict) else None
        automated = isinstance(request, dict) and request.get("automated") is True
        # Evaluation prompts are recorded evidence, even though their execution is automated.
        if bool(user_extra.get("ui_hidden")) or (automated and not self._evaluation_input):
            trigger_type = str(
                user_extra.get("trigger_type") or ("automation_run" if automated else "background_follow_up")
            )
            origin_metadata = request.get("origin_metadata") if isinstance(request, dict) else None
            automated_display = origin_metadata.get("trigger_display") if isinstance(origin_metadata, dict) else None
            trigger_display = (
                user_extra.get("trigger_display")
                or (automated_display if isinstance(automated_display, str) and automated_display else None)
                or ("Automation triggered" if automated else "System event")
            )
            metadata: dict[str, Any] = {
                "ui_hidden": True,
                "trigger_type": trigger_type,
            }
            trigger_link = self._trigger_link_metadata(user_extra)
            if trigger_link is not None:
                metadata["trigger_link"] = trigger_link
            return {
                "type": "event",
                "id": user_part.id,
                "role": "event",
                "content": trigger_display,
                "timestamp": ts_ms,
                "seq": user_part.seq,
                "metadata": metadata,
            }

        msg: dict[str, Any] = {
            "type": "message",
            "id": user_part.id,
            "role": "user",
            "content": user_part.content or "",
            "timestamp": ts_ms,
            "seq": user_part.seq,
            "metadata": {},
        }
        retrieval_mode = user_extra.get("retrieval_mode")
        if retrieval_mode in RETRIEVAL_MODES:
            msg["metadata"]["retrieval_mode"] = retrieval_mode
        if run is not None:
            guardrail_review = guardrail_review_from_run_metadata(run.metadata)
            if guardrail_review is not None:
                msg["metadata"]["guardrails"] = guardrail_review
        message_attachments = self._attachments_by_id.get(user_part.id, [])
        reference_ids = conversation_part_attachment_reference_ids(user_part)
        attachment_snapshots = (
            user_part.enrichment_data.get("attachments") if isinstance(user_part.enrichment_data, dict) else None
        )
        if reference_ids and isinstance(attachment_snapshots, list):
            linked_file_ids = {
                attachment.get("file_id")
                for attachment in message_attachments
                if isinstance(attachment, dict) and isinstance(attachment.get("file_id"), str)
            }
            snapshots_by_id = {
                snapshot.get("file_id"): snapshot
                for snapshot in attachment_snapshots
                if isinstance(snapshot, dict) and isinstance(snapshot.get("file_id"), str) and snapshot.get("file_id")
            }
            message_attachments = [
                *message_attachments,
                *(
                    {
                        "file_id": file_id,
                        "original_name": snapshots_by_id[file_id].get("filename"),
                        "file_type": snapshots_by_id[file_id].get("file_type"),
                    }
                    for file_id in reference_ids
                    if isinstance(file_id, str) and file_id in snapshots_by_id and file_id not in linked_file_ids
                ),
            ]
        if message_attachments:
            msg["attachments"] = message_attachments
        return msg

    def _build_assistant_message(
        self,
        user_part: ConversationPartData | None,
        all_agent_parts: list[ConversationPartData],
        agent_parts: list[ConversationPartData],
        reasoning_agent_parts: list[ConversationPartData],
        *,
        include_execution_parts: bool,
    ) -> dict[str, Any]:
        """Build an assistant message with nested unifiedEvents."""
        root_call_id = all_agent_parts[0].call_id
        metric = self._metrics_by_call_id.get(root_call_id) if root_call_id else None
        full_content = "\n\n".join(p.content for p in agent_parts if p.content)
        reasoning_summary = "\n\n".join(p.content for p in reasoning_agent_parts if p.content)
        feedback_part = next(
            (part for part in reversed(agent_parts) if not _is_interaction_projection_part(part)),
            None,
        )
        last_agent = feedback_part or all_agent_parts[-1]
        seq_candidates = [p.seq for p in all_agent_parts if p.seq is not None]
        message_seq = (
            feedback_part.seq if feedback_part and feedback_part.seq is not None else min(seq_candidates, default=0)
        )
        ts_ms = self._to_timestamp_ms(
            last_agent.started_at,
            last_agent.completed_at,
            getattr(metric, "timestamp", None),
        )

        has_background_agent = any(self._is_background_agent_part(ap) for ap in all_agent_parts)
        is_cancelled_root = any((ap.status or "") in {"cancelled", "cancelled_partial"} for ap in all_agent_parts)
        error_agent_parts = [ap for ap in agent_parts if bool(ap.extra_metadata.get("is_error"))]
        is_error_root = bool(error_agent_parts)
        run = self._runs_by_message_id.get(user_part.id) if user_part is not None else None
        is_open_root = bool(
            run is not None and run.root_call_id == root_call_id and run.status in CONVERSATION_RUN_OPEN_STATUSES
        )

        # Collect execution parts (skip for background completion turns)
        exec_parts: list[ConversationPartData] = []
        direct_interaction_parts: list[ConversationPartData] = []
        if include_execution_parts and not has_background_agent:
            root_children = self._children_by_parent.get(root_call_id, []) if root_call_id else []
            exec_parts = [p for p in root_children if _is_timeline_execution_request_part_type(p.part_type)]
            direct_interaction_parts = [p for p in root_children if _is_interaction_projection_part(p)]

        unified_events = self._build_unified_events(
            user_part,
            root_call_id,
            all_agent_parts,
            exec_parts,
            direct_interaction_parts,
            full_content,
            is_cancelled_root,
        )

        # Build metadata
        asst_metadata = self._resolve_assistant_metadata(
            metric,
            root_call_id,
            has_background_agent,
            is_error_root,
            is_open_root,
        )
        if user_part is not None and user_part.extra_metadata.get("ui_hidden"):
            asst_metadata["trigger_seed_part_id"] = user_part.id
        if is_error_root:
            error_extra = error_agent_parts[-1].extra_metadata
            asst_metadata["is_error"] = True
            asst_metadata.update(classification_from_error_info(error_extra))
            if error_extra.get("error_type"):
                asst_metadata["error_type"] = error_extra.get("error_type")
            if error_extra.get("error_message"):
                asst_metadata["error_message"] = error_extra.get("error_message")
        self._annotate_assistant_stream_state(asst_metadata, agent_parts, all_agent_parts)

        if root_call_id:
            # The client addresses a variant server-side by its root execution,
            # and groups the cards by the shared base handle. Both are derived
            # here so a reload reconstructs the same grouping the live stream
            # showed via variant_index.
            asst_metadata["root_call_id"] = root_call_id
            compare_group_id = compare_variant_group(root_call_id)
            identity_run = self._runs_by_root_call_id.get(root_call_id) or (
                self._runs_by_root_call_id.get(compare_group_id) if compare_group_id is not None else None
            )
            agent_id = identity_run.metadata.get("agent_id") if identity_run is not None else None
            if isinstance(agent_id, str) and agent_id:
                asst_metadata["agent_id"] = agent_id
            if compare_group_id and (
                split_compare_variant_root_call_id(root_call_id) is not None
                or self._compare_group_root_counts.get(compare_group_id, 0) > 1
            ):
                asst_metadata["compare_group_id"] = compare_group_id
                asst_metadata["variant_index"] = compare_variant_index(root_call_id)

        budget_warning = next(
            (
                self._budget_warnings_by_part_id[part.id]
                for part in reversed(all_agent_parts)
                if part.id in self._budget_warnings_by_part_id
            ),
            None,
        )
        if budget_warning is not None:
            asst_metadata["budget_warning"] = budget_warning

        asst_msg: dict[str, Any] = {
            "type": "message",
            "id": feedback_part.id if feedback_part else f"assistant_{root_call_id or last_agent.id}",
            "role": "assistant",
            "content": full_content,
            "timestamp": ts_ms,
            "seq": message_seq,
            "metadata": asst_metadata,
            "unifiedEvents": unified_events,
            "feedback_part_id": feedback_part.id if feedback_part else None,
            "feedback_enabled": feedback_part is not None,
            "feedback": feedback_part.feedback if feedback_part else None,
            "feedback_updated_at": (
                feedback_part.feedback_updated_at.isoformat()
                if feedback_part is not None and feedback_part.feedback_updated_at
                else None
            ),
        }
        if reasoning_summary and not (user_part and bool(user_part.extra_metadata.get("ui_hidden"))):
            asst_msg["reasoningSummary"] = reasoning_summary
        return asst_msg

    def _annotate_assistant_stream_state(
        self,
        asst_metadata: dict[str, Any],
        agent_parts: list[ConversationPartData],
        all_agent_parts: list[ConversationPartData],
    ) -> None:
        """Add the latest stream state and the first guardrail review to assistant metadata."""
        stream_state_parts = [
            ap
            for ap in agent_parts
            if ap.extra_metadata.get("stream_state")
            or (ap.status or "") in {"streaming", "failed_partial", "cancelled_partial"}
        ]
        if stream_state_parts:
            stream_part = stream_state_parts[-1]
            stream_extra = stream_part.extra_metadata
            stream_state = stream_extra.get("stream_state") or stream_part.status
            if stream_state:
                asst_metadata["stream_state"] = stream_state
            asst_metadata["partial"] = bool(
                stream_extra.get("partial")
                or stream_part.status in {"streaming", "failed_partial", "cancelled_partial"}
            )
            if stream_part.status:
                asst_metadata["status"] = stream_part.status

        for ap in all_agent_parts:
            guardrail_review = guardrail_review_from_assistant_extra(ap.extra_metadata)
            if guardrail_review is not None:
                asst_metadata["guardrails"] = guardrail_review
                break

    def _build_unified_events(
        self,
        user_part: ConversationPartData | None,
        root_call_id: str | None,
        all_agent_parts: list[ConversationPartData],
        exec_parts: list[ConversationPartData],
        direct_interaction_parts: list[ConversationPartData],
        full_content: str,
        is_cancelled_root: bool,
    ) -> list[dict[str, Any]]:
        """Build the unifiedEvents array for an assistant message."""
        unified_events: list[dict[str, Any]] = []
        has_nested_events = bool(exec_parts or direct_interaction_parts)
        root_started_at, root_completed_at, root_duration_ms = self._root_agent_bounds(all_agent_parts, exec_parts)
        memory_recall_event = self._build_memory_recall_event(
            user_part,
            call_id=root_call_id,
            parent_call_id=None,
            root_call_id=root_call_id,
            seq=user_part.seq if user_part and user_part.seq is not None else 0,
            call_name="Assistant",
        )

        # Agent START event
        if root_call_id and (has_nested_events or len(all_agent_parts) > 1):
            unified_events.append(
                self._root_agent_start_event(
                    root_call_id,
                    all_agent_parts,
                    exec_parts,
                    direct_interaction_parts,
                    memory_recall_event,
                    root_started_at,
                )
            )

        if memory_recall_event is not None:
            unified_events.append(memory_recall_event)

        # Agent text, reasoning, and durable agent-local events
        for ap in all_agent_parts:
            ap_extra = ap.extra_metadata
            if ap.part_type not in AGENT_TRANSCRIPT_PART_TYPES or not ap.content:
                continue
            is_reasoning = ap.part_type == AGENT_REASONING_PART_TYPE
            event: dict[str, Any] = {
                "type": "delta",
                "call_id": root_call_id,
                "parent_call_id": None,
                "root_call_id": root_call_id,
                "content": ap.content,
                "timestamp": ap.started_at.isoformat() if ap.started_at else None,
                "call_type": "agent",
                "call_name": "Assistant",
                "seq": ap.seq,
            }
            if is_reasoning:
                event["metadata"] = {
                    "content_type": "reasoning",
                    "show_in_timeline": bool(ap_extra.get("show_in_timeline", False)),
                }
            unified_events.append(event)

        for interaction_part in direct_interaction_parts:
            interaction_type = _interaction_event_type(interaction_part.extra_metadata, part=interaction_part)
            if interaction_type is None:
                continue
            unified_events.append(
                self._interaction_event(
                    interaction_part,
                    event_type=interaction_type,
                    call_id=interaction_part.call_id or root_call_id,
                    parent_call_id=None,
                    root_call_id=interaction_part.root_call_id or root_call_id,
                    call_type="agent",
                    call_name="Assistant",
                    seq=interaction_part.seq,
                    show_prompt_to_user=True,
                )
            )

        # Tool/sub-agent execution events
        for ep in exec_parts:
            unified_events.extend(self._build_tool_events(ep))

        # Agent terminal event
        has_root_transcript = any(
            part.part_type in AGENT_TRANSCRIPT_PART_TYPES and not _is_interaction_projection_part(part)
            for part in all_agent_parts
        )
        should_emit_terminal = bool(
            root_call_id
            and has_root_transcript
            and (has_nested_events or len(all_agent_parts) > 1 or is_cancelled_root)
        )
        if should_emit_terminal:
            unified_events.append(
                self._root_agent_terminal_event(
                    root_call_id,
                    unified_events,
                    all_agent_parts,
                    full_content,
                    is_cancelled_root,
                    root_completed_at,
                    root_duration_ms,
                )
            )

        # Sort by seq for deterministic ordering
        unified_events.sort(key=lambda e: (e.get("seq", 0), 0 if e.get("type") == "start" else 1))
        return unified_events

    def _root_agent_start_event(
        self,
        root_call_id: str,
        all_agent_parts: list[ConversationPartData],
        exec_parts: list[ConversationPartData],
        direct_interaction_parts: list[ConversationPartData],
        memory_recall_event: dict[str, Any] | None,
        root_started_at: datetime | None,
    ) -> dict[str, Any]:
        """Return the root agent start event, placed just before its earliest nested seq."""
        first_part = all_agent_parts[0]
        all_seqs = [ap.seq for ap in all_agent_parts if ap.seq is not None]
        all_seqs.extend(ep.seq for ep in exec_parts if ep.seq is not None)
        all_seqs.extend(p.seq for p in direct_interaction_parts if p.seq is not None)
        if memory_recall_event is not None:
            all_seqs.append(memory_recall_event["seq"])
        min_seq = min(all_seqs) if all_seqs else (first_part.seq if first_part.seq else 0)
        agent_start_seq = min_seq - 1 if min_seq > 0 else 0
        return {
            "type": "start",
            "call_id": root_call_id,
            "parent_call_id": None,
            "root_call_id": root_call_id,
            "content": {},
            "metadata": {"display_name": "Assistant"},
            "timestamp": root_started_at.isoformat()
            if root_started_at
            else (first_part.started_at.isoformat() if first_part.started_at else None),
            "call_type": "agent",
            "call_name": "Assistant",
            "seq": agent_start_seq,
        }

    def _root_agent_terminal_event(
        self,
        root_call_id: str | None,
        unified_events: list[dict[str, Any]],
        all_agent_parts: list[ConversationPartData],
        full_content: str,
        is_cancelled_root: bool,
        root_completed_at: datetime | None,
        root_duration_ms: int | None,
    ) -> dict[str, Any]:
        """Return the root agent end event, placed after every projected seq."""
        max_seq = max((ev.get("seq", 0) for ev in unified_events if isinstance(ev.get("seq"), int)), default=0)
        agent_end_seq = max_seq + 1
        last_agent = next(
            (ap for ap in reversed(all_agent_parts) if ap.part_type == AGENT_TEXT_PART_TYPE),
            all_agent_parts[-1],
        )
        if is_cancelled_root:
            terminal_metadata = {
                "display_name": "Cancelled",
                "icon": "x_circle",
                "execution_status": "cancelled",
                "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
            }
            terminal_content: dict[str, Any] = {
                "result": full_content,
                "cancelled": True,
                "status": "cancelled",
                "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
            }
        else:
            terminal_metadata = {"display_name": "Assistant", "icon": "check_circle"}
            terminal_content = {"result": full_content}
        terminal_event: dict[str, Any] = {
            "type": "end",
            "call_id": root_call_id,
            "parent_call_id": None,
            "root_call_id": root_call_id,
            "content": terminal_content,
            "metadata": terminal_metadata,
            "timestamp": root_completed_at.isoformat()
            if root_completed_at
            else (last_agent.started_at.isoformat() if last_agent.started_at else None),
            "call_type": "agent",
            "call_name": "Assistant",
            "seq": agent_end_seq,
        }
        if root_duration_ms is not None:
            terminal_event["display_config"] = {"duration_ms": root_duration_ms}
        return terminal_event

    def _root_agent_bounds(
        self,
        all_agent_parts: list[ConversationPartData],
        exec_parts: list[ConversationPartData],
    ) -> tuple[datetime | None, datetime | None, int | None]:
        """Return persisted root-agent timing that covers visible text plus execution rows."""
        start_candidates = [self._timeline_datetime(part.started_at) for part in all_agent_parts if part.started_at]
        start_candidates.extend(self._timeline_datetime(part.started_at) for part in exec_parts if part.started_at)

        end_candidates = [
            self._timeline_datetime(completed)
            for part in all_agent_parts
            if (completed := (part.completed_at or part.started_at)) is not None
        ]
        for part in exec_parts:
            response_part = (
                self._response_parts_by_call_id.get(part.call_id)
                if isinstance(part.call_id, str) and part.call_id.strip()
                else None
            )
            terminal_part = response_part or part
            completed = terminal_part.completed_at or terminal_part.started_at or part.completed_at or part.started_at
            if completed is not None:
                end_candidates.append(self._timeline_datetime(completed))

        started_at = min(start_candidates) if start_candidates else None
        completed_at = max(end_candidates) if end_candidates else None
        duration_ms = None
        if started_at is not None and completed_at is not None:
            duration_ms = max(0, int((completed_at - started_at).total_seconds() * 1000))
        return started_at, completed_at, duration_ms

    @staticmethod
    def _timeline_datetime(value: datetime) -> datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)

    def _resolve_assistant_metadata(
        self,
        metric: Any | None,
        root_call_id: str | None,
        has_background_agent: bool,
        is_error_root: bool,
        is_open_root: bool,
    ) -> dict[str, Any]:
        """Build assistant metadata, handling missing metrics gracefully."""
        if metric is None and is_open_root:
            return {}
        if has_background_agent or is_error_root:
            if metric is not None:
                try:
                    return build_assistant_metadata(metric, root_call_id)
                except ValueError:
                    return {}
            return {}

        try:
            return build_assistant_metadata(metric, root_call_id)
        except ValueError as e:
            logger.warning(f"Missing execution metric for assistant turn (call_id={root_call_id}): {e}")
            return {}

    # ------------------------------------------------------------------
    # Terminal event helpers
    # ------------------------------------------------------------------

    def _interaction_event(
        self,
        part: ConversationPartData,
        *,
        event_type: str,
        call_id: str | None,
        parent_call_id: str | None,
        root_call_id: str | None,
        call_type: str,
        call_name: str | None,
        seq: int | None,
        show_prompt_to_user: bool = False,
    ) -> dict[str, Any]:
        extra = part.extra_metadata
        interaction_payload = extra.get("interaction_payload")
        if interaction_payload is None:
            # Read-only support for rows persisted by the original approval timeline projection.
            interaction_payload = extra.get("approval_payload")
        if interaction_payload is None:
            interaction_payload = {}
        if is_nonblocking_question_content(event_type, interaction_payload):
            # A non-blocking question stays answerable after its turn ends, so
            # the reload contract carries its durable answer state.
            answers = self._nonblocking_question_answers.get(interaction_payload["id"])
            interaction_payload = {
                **interaction_payload,
                "status": "pending" if answers is None else "answered",
                "answers": answers,
            }
        event = {
            "type": event_type,
            "call_id": call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "content": interaction_payload,
            "timestamp": part.started_at.isoformat() if part.started_at else None,
            "call_type": call_type,
            "call_name": call_name,
            "seq": seq,
        }
        metadata = _terminal_outcome_metadata(extra)
        if event_type in {"approval_required", "approval_pending"}:
            approval_id = interaction_payload.get("id")
            if not isinstance(approval_id, str) or not approval_id:
                raise ValueError("Approval timeline events require a non-empty request id")
            approval = self._approval_states.get(approval_id)
            if approval is not None:
                metadata["approval_status"] = approval.status.value
                if approval.status != ApprovalStatus.PENDING:
                    end_times = [
                        end
                        for end in (
                            approval.ended_at,
                            self._execution_ends.get(call_id) if call_id is not None else None,
                            self._execution_stops.get(parent_call_id) if parent_call_id is not None else None,
                            self._execution_stops.get(root_call_id) if root_call_id is not None else None,
                        )
                        if end is not None
                    ]
                    if end_times:
                        timing = ApprovalTimelineState(
                            request_id=approval.request_id,
                            status=approval.status,
                            requested_at=approval.requested_at,
                            ended_at=min(end_times),
                        )
                        if timing.wait_duration_ms is not None:
                            metadata["approval_wait_ms"] = timing.wait_duration_ms
        if show_prompt_to_user:
            metadata = {"show_prompt_to_user": True, "display_name": call_name or "Assistant", **metadata}
        if metadata:
            event["metadata"] = metadata
        return event

    @staticmethod
    def _input_as_run(ep: ConversationPartData) -> Any:
        """The arguments a call ran with: what the model emitted plus the values the framework filled in for it."""
        filled_arguments = ep.extra_metadata.get(FILLED_ARGUMENTS_KEY)
        if not filled_arguments or not isinstance(ep.input_data, dict):
            return ep.input_data
        return {**ep.input_data, **filled_arguments}

    @staticmethod
    def _end_event(ep, terminal_part, dm, display_label, call_type, is_non_blocking, execution_status, seq):
        content = _cap_output_for_timeline(terminal_part.output_data, terminal_part.extra_metadata, call_type=call_type)
        if call_type in {"tool", "sub_agent"}:
            # The live END event reports the models from the call's execution metrics, and for a sub-agent call
            # the model and effort it was asked to use; the saved row carries them.
            llm_usage: dict[str, Any] = {}
            models_used = terminal_part.extra_metadata.get("models_used")
            if models_used:
                llm_usage["models_used"] = models_used
                reasoning_effort = terminal_part.extra_metadata.get("primary_reasoning_effort")
                if reasoning_effort is not None:
                    llm_usage["custom_metrics"] = {"primary_reasoning_effort": reasoning_effort}
            if call_type == "tool":
                content = {**cast(dict[str, Any], Event.end(call_id=ep.call_id, result=content).content), **llm_usage}
            else:
                llm_usage.update(recorded_requested_arguments(terminal_part.extra_metadata))
                if llm_usage:
                    if not isinstance(content, dict):
                        raise ValueError(f"Sub-agent call {ep.call_id} saved a result that is not a stored envelope")
                    # A sub-agent's saved result is already its stored ``{"type", "result"}`` envelope.
                    content = {**content, **llm_usage}
        return {
            "type": "end",
            "call_id": ep.call_id,
            "parent_call_id": ep.parent_call_id,
            "root_call_id": ep.root_call_id or ep.call_id,
            "content": content,
            "display_config": {
                "icon": dm.get("icon"),
                "icon_color": dm.get("icon_color"),
                "title": display_label,
                "duration_ms": terminal_part.duration_ms,
            },
            "metadata": {
                "display_name": display_label,
                "content_type": dm.get("content_type"),
                "non_blocking": is_non_blocking,
                "execution_status": execution_status,
                **_terminal_outcome_metadata(terminal_part.extra_metadata),
                **_trace_phase_metadata(terminal_part.extra_metadata),
            },
            "timestamp": terminal_part.completed_at.isoformat(),
            "call_type": call_type,
            "call_name": ep.tool_name,
            "seq": seq,
        }

    @staticmethod
    def _error_event(ep, terminal_part, dm, display_label, call_type, is_non_blocking, execution_status, seq):  # noqa: ARG004 — shared shape with _end_event/_cancelled_event; ``dm`` is part of the unified tuple.
        return {
            "type": "error",
            "call_id": ep.call_id,
            "parent_call_id": ep.parent_call_id,
            "root_call_id": ep.root_call_id or ep.call_id,
            "content": _execution_error_content(terminal_part.error_info, terminal_part.output_data),
            "display_config": {
                "icon": "error",
                "title": display_label if call_type == "tool" else ep.tool_name,
                "duration_ms": terminal_part.duration_ms,
            },
            "metadata": {
                "display_name": display_label,
                "non_blocking": is_non_blocking,
                "execution_status": execution_status,
                **_trace_phase_metadata(terminal_part.extra_metadata),
            },
            "timestamp": (terminal_part.completed_at or terminal_part.started_at).isoformat()
            if (terminal_part.completed_at or terminal_part.started_at)
            else None,
            "call_type": call_type,
            "call_name": ep.tool_name,
            "seq": seq,
        }

    @staticmethod
    def _cancelled_event(ep, terminal_part, dm, display_label, call_type, is_non_blocking, execution_status, seq):
        content = _cap_output_for_timeline(terminal_part.output_data, terminal_part.extra_metadata, call_type=call_type)
        if content is None or (call_type != "tool" and not content):
            content = {"cancelled": True, "status": "cancelled", "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}
        if call_type == "tool":
            content = Event.end(call_id=ep.call_id, result=content).content
        return {
            "type": "end",
            "call_id": ep.call_id,
            "parent_call_id": ep.parent_call_id,
            "root_call_id": ep.root_call_id or ep.call_id,
            "content": content,
            "display_config": {
                "icon": dm.get("icon"),
                "icon_color": dm.get("icon_color"),
                "title": display_label,
                "duration_ms": terminal_part.duration_ms,
            },
            "metadata": {
                "display_name": "Cancelled",
                "non_blocking": is_non_blocking,
                "execution_status": execution_status,
                **_terminal_outcome_metadata(terminal_part.extra_metadata),
                **_trace_phase_metadata(terminal_part.extra_metadata),
            },
            "timestamp": (terminal_part.completed_at or terminal_part.started_at).isoformat()
            if (terminal_part.completed_at or terminal_part.started_at)
            else None,
            "call_type": call_type,
            "call_name": ep.tool_name,
            "seq": seq,
        }

    # ------------------------------------------------------------------
    # Static utilities
    # ------------------------------------------------------------------

    @staticmethod
    def _to_timestamp_ms(*candidates: Any) -> int:
        for value in candidates:
            if value is None:
                continue
            if isinstance(value, datetime):
                dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
                ts = dt.timestamp()
                if ts > 0:
                    return int(ts * 1000)
                continue
            if isinstance(value, (int, float)):
                if value <= 0:
                    continue
                return int(value if value > 10_000_000_000 else value * 1000)
            ts_getter = getattr(value, "timestamp", None)
            if callable(ts_getter):
                try:
                    raw_ts = ts_getter()
                except (TypeError, ValueError):
                    continue
                if not isinstance(raw_ts, (int, float)):
                    continue
                ts = float(raw_ts)
                if ts > 0:
                    return int(ts * 1000)
        return 0

    @staticmethod
    def _part_sort_key(p: ConversationPartData) -> tuple[int, int, str]:
        return (
            int(p.seq) if p.seq is not None else 0,
            int(p.started_at.timestamp() * 1000) if p.started_at else 0,
            str(getattr(p, "id", "")),
        )

    @staticmethod
    def _child_sort_key(cp: ConversationPartData) -> tuple[int, str]:
        return (
            int(cp.seq) if isinstance(cp.seq, int) else 0,
            cp.started_at.isoformat() if cp.started_at else "",
        )

    @staticmethod
    def _is_background_agent_part(part: ConversationPartData) -> bool:
        if part.part_type != AGENT_TEXT_PART_TYPE or _is_interaction_projection_part(part):
            return False
        extra = part.extra_metadata
        return bool(extra.get("background"))

    @staticmethod
    def _call_type(part_type: str) -> str:
        if part_type in {"sub_agent_request", "sub_agent_response"}:
            return "sub_agent"
        if part_type in {"tool_request", "tool_response"}:
            return "tool"
        if part_type in {"phase_request", "phase_response"}:
            return "phase"
        if part_type in AGENT_TRANSCRIPT_PART_TYPES:
            return "agent"
        return part_type

    @staticmethod
    def _system_event_metadata(extra: dict[str, Any]) -> dict[str, Any]:
        """Build the timeline metadata for a registered durable system event."""
        projection = project_system_event_timeline_metadata(extra)
        metadata = dict(projection.metadata)
        trigger_link = TimelineBuilder._trigger_link_metadata(extra)
        if trigger_link is not None:
            metadata["trigger_link"] = trigger_link
        trigger_type = str(metadata["trigger_type"])
        trigger_display = metadata.get("trigger_display")
        for field_name in projection.invalid_required_fields:
            logger.warning(
                f"{trigger_type} event missing/malformed {field_name}",
                data={field_name: extra.get(field_name), "trigger_display": trigger_display},
            )
        if projection.invalid_internal_action:
            logger.warning(
                f"{trigger_type} event has malformed internal_action",
                data={"internal_action": extra.get("internal_action"), "trigger_display": trigger_display},
            )
        return metadata

    @staticmethod
    def _trigger_link_metadata(extra: dict[str, Any]) -> dict[str, str] | None:
        trigger_link = extra.get("trigger_link")
        if not isinstance(trigger_link, dict):
            return None
        url = trigger_link.get("url")
        if not isinstance(url, str) or not url:
            return None
        label = trigger_link.get("label")
        return {
            "url": url,
            "label": label if isinstance(label, str) and label else "Open source",
        }
