"""
Executable base class and event system for tools, agents, and sub-agents.

Execution lifecycle management and event streaming.
LLM features and retry logic handled by dedicated modules.
"""

import asyncio
import contextlib
import dataclasses
import os
import re
import sys
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, TypedDict

from config.settings import DEFAULT_EXECUTABLE_TIMEOUT
from framework.cancellation import OperationCancelled, deregister_call, register_call
from framework.context.tool_context import get_tenant_id, get_user_id
from framework.exceptions import FrameworkError
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.utils.icon_resolver import IconResolver
from framework.utils.serialization import safe_json_loads

logger = get_logger()


class EventType(str, Enum):
    """Core event types for execution streaming."""

    START = "start"
    DELTA = "delta"
    END = "end"
    ERROR = "error"

    # Approval workflow events
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_APPROVED = "approval_approved"
    APPROVAL_DENIED = "approval_denied"
    APPROVAL_TIMEOUT = "approval_timeout"
    APPROVAL_ESCALATED = "approval_escalated"
    APPROVAL_BYPASSED = "approval_bypassed"

    # Structured question workflow events
    QUESTION_REQUIRED = "question_required"
    QUESTION_ANSWERED = "question_answered"
    QUESTION_TIMEOUT = "question_timeout"


USER_INTERACTION_EVENT_TYPES: frozenset[EventType] = frozenset(
    {
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_APPROVED,
        EventType.APPROVAL_DENIED,
        EventType.APPROVAL_TIMEOUT,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_BYPASSED,
        EventType.QUESTION_REQUIRED,
        EventType.QUESTION_ANSWERED,
        EventType.QUESTION_TIMEOUT,
    }
)


@dataclass(frozen=True)
class EventMetadata:
    """Metadata for events."""

    icon: str | None = None
    display_name: str | None = None
    label: str | None = None
    description: str | None = None
    content_type: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    show_prompt_to_user: bool = False
    show_in_timeline: bool = True
    show_in_panel: bool = False
    source_type: str | None = None
    additional_data: dict[str, Any] = field(default_factory=dict)

    def with_content_type(self, content_type: str) -> "EventMetadata":
        """Return metadata with specified content_type."""
        if self.content_type == content_type:
            return self
        return replace(self, content_type=content_type)

    def with_description(self, description: str) -> "EventMetadata":
        """Return metadata with specified description."""
        if self.description == description:
            return self
        return replace(self, description=description)


@dataclass
class ExecutionContext:
    """
    Context for execution with metrics collection.

    Attributes:
        call_id: Unique identifier for this execution.
        parent_call_id: Parent execution ID for nested calls.
        root_call_id: Root execution ID for the entire call chain.
        stream: Controls response delivery mode.
            - True: DELTA events are yielded immediately as they occur (streaming).
            - False: DELTA events are aggregated and sent in the final END event.
        verbose: Controls visibility of nested execution events (tools, sub-agents).
            - True: All nested START/DELTA/END events are emitted to the client.
            - False: Nested events are suppressed; only this execution's events are emitted.
            Note: Approval/question events always emit regardless of this setting.
    """

    call_id: str
    parent_call_id: str | None = None
    root_call_id: str | None = None
    stream: bool = True
    verbose: bool = False
    metadata: EventMetadata | None = None
    conversation_id: str | None = None
    message_id: str | None = None
    conversation_history: list[dict[str, Any]] | None = None
    cancellation_token: asyncio.Event | None = None
    bearer_token: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None

    class LLMMetrics(TypedDict):
        total_tokens: int
        input_tokens: int
        output_tokens: int
        total_cost: float
        llm_calls: int
        models_used: set[str]
        context_window_size: int | None
        context_usage_percentage: float | None

    metrics_collector: "ExecutionContext.LLMMetrics" = field(
        default_factory=lambda: {
            "total_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_cost": 0.0,
            "llm_calls": 0,
            "models_used": set(),
            "context_window_size": None,
            "context_usage_percentage": None,
        }
    )
    custom_metrics: dict[str, Any] = field(default_factory=dict)
    seq_counter: int = field(default=0)
    depth: int = field(default=0)
    initial_seq: int | None = field(default=None)
    conversation_history_seq_map: list[int | None] | None = field(default=None)

    def __post_init__(self):
        if self.initial_seq is not None:
            self.seq_counter = self.initial_seq
        if self.root_call_id is None:
            self.root_call_id = self.call_id
        if self.conversation_history is None:
            self.conversation_history = []

    def next_seq(self) -> int:
        """Get the next sequence number and increment the counter.

        Safe to call from concurrent asyncio tasks sharing the same context:
        the read-increment is synchronous with no await between read and write,
        so CPython's single-threaded event loop cannot interleave it.
        """
        current = self.seq_counter
        self.seq_counter += 1
        return current

    def add_llm_metrics(
        self,
        input_tokens: int,
        output_tokens: int,
        cost: float,
        model: str,
        context_window_size: int | None = None,
        context_usage_percentage: float | None = None,
    ):
        """Add LLM usage metrics."""
        self.metrics_collector["input_tokens"] += input_tokens
        self.metrics_collector["output_tokens"] += output_tokens
        self.metrics_collector["total_tokens"] += input_tokens + output_tokens
        self.metrics_collector["total_cost"] += cost
        self.metrics_collector["llm_calls"] += 1
        self.metrics_collector["models_used"].add(model)
        if context_window_size is not None:
            self.metrics_collector["context_window_size"] = context_window_size
        if context_usage_percentage is not None:
            self.metrics_collector["context_usage_percentage"] = context_usage_percentage

    def get_llm_metrics(self) -> dict[str, Any]:
        """Get aggregated LLM metrics."""
        return {
            "total_tokens": self.metrics_collector["total_tokens"],
            "input_tokens": self.metrics_collector["input_tokens"],
            "output_tokens": self.metrics_collector["output_tokens"],
            "total_cost": self.metrics_collector["total_cost"],
            "llm_calls": self.metrics_collector["llm_calls"],
            "models_used": list(self.metrics_collector["models_used"]),
            "context_window_size": self.metrics_collector["context_window_size"],
            "context_usage_percentage": self.metrics_collector["context_usage_percentage"],
        }

    def add_custom_metric(self, key: str, value: Any):
        self.custom_metrics[key] = value

    def get_custom_metrics(self) -> dict[str, Any]:
        return self.custom_metrics


_LLMOBS: Any | None = None
_LLMOBS_LOAD_ERROR: Exception | None = None
_SENSITIVE_LLMOBS_KEY_RE = re.compile(
    r"(?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret|password|api[_-]?key|authorization|bearer|cookie|credential|passwd|private[_-]?key)",
    re.IGNORECASE,
)


class _NoOpLLMObsSpan:
    trace_id: int = 0
    span_id: int = 0

    def __enter__(self) -> "_NoOpLLMObsSpan":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:  # noqa: ARG002
        return None

    def set_tag(self, key: str, value: Any) -> None:  # noqa: ARG002
        pass

    def set_metric(self, key: str, value: float) -> None:  # noqa: ARG002
        pass

    def finish(self) -> None:
        pass


_NOOP_LLMOBS_SPAN = _NoOpLLMObsSpan()


@dataclass(slots=True)
class LLMObsSpanHandle:
    span: Any
    _context_manager: Any
    active: bool = True

    def close(self, exc_info: tuple[Any, Any, Any] | None = None) -> None:
        if not self.active:
            return
        self.active = False
        if exc_info is None:
            exc_info = (None, None, None)
        with contextlib.suppress(Exception):
            self._context_manager.__exit__(*exc_info)


def _llmobs_enabled() -> bool:
    return os.environ.get("DD_LLMOBS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def _load_llmobs() -> Any | None:
    global _LLMOBS, _LLMOBS_LOAD_ERROR
    if _LLMOBS_LOAD_ERROR is not None:
        return None
    if _LLMOBS is not None:
        return _LLMOBS
    if not _llmobs_enabled():
        return None
    try:
        from ddtrace.llmobs import LLMObs

        _LLMOBS = LLMObs
    except (ImportError, ValueError, TypeError, RuntimeError) as exc:  # pragma: no cover - environment dependent
        _LLMOBS_LOAD_ERROR = exc
        _LLMOBS = None
    return _LLMOBS


def _filter_none(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in kwargs.items() if value is not None}


def _looks_like_signature_mismatch(error: TypeError) -> bool:
    message = str(error).lower()
    return "unexpected keyword" in message or "positional argument" in message or "required positional" in message


def _open_llmobs_context_manager(factory: Any, candidate_kwargs: list[dict[str, Any]]) -> tuple[Any, Any]:
    for kwargs in candidate_kwargs:
        try:
            cm = factory(**_filter_none(kwargs))
            if hasattr(cm, "__enter__"):
                span = cm.__enter__()
                return cm, span
            return contextlib.nullcontext(cm), cm
        except TypeError as exc:
            if _looks_like_signature_mismatch(exc):
                continue
            break
        except (ValueError, RuntimeError):
            continue
    return contextlib.nullcontext(_NOOP_LLMOBS_SPAN), _NOOP_LLMOBS_SPAN


def _stringify_llmobs_tag(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def sanitize_llmobs_value(
    value: Any,
    *,
    max_depth: int = 4,
    max_items: int = 25,
    max_string: int = 4096,
    _depth: int = 0,
    _seen: set[int] | None = None,
) -> Any:
    """Best-effort redaction and truncation for LLMObs annotations."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) <= max_string:
            return value
        return f"{value[:max_string]}…<truncated {len(value) - max_string} chars>"
    if isinstance(value, (bytes, bytearray)):
        decoded = bytes(value).decode("utf-8", errors="replace")
        return sanitize_llmobs_value(decoded, max_depth=max_depth, max_items=max_items, max_string=max_string)
    if _seen is None:
        _seen = set()
    if _depth >= max_depth:
        return "<max_depth_exceeded>"

    object_id = id(value)
    if object_id in _seen:
        return "<recursive>"
    _seen.add(object_id)
    try:
        if isinstance(value, dict):
            sanitized: dict[Any, Any] = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= max_items:
                    sanitized["<truncated>"] = f"{len(value) - max_items} additional items omitted"
                    break
                key_text = str(key)
                if _SENSITIVE_LLMOBS_KEY_RE.search(key_text):
                    sanitized[key] = "[REDACTED]"
                else:
                    sanitized[key] = sanitize_llmobs_value(
                        item,
                        max_depth=max_depth,
                        max_items=max_items,
                        max_string=max_string,
                        _depth=_depth + 1,
                        _seen=_seen,
                    )
            return sanitized
        if isinstance(value, (list, tuple, set, frozenset)):
            sanitized_items = [
                sanitize_llmobs_value(
                    item,
                    max_depth=max_depth,
                    max_items=max_items,
                    max_string=max_string,
                    _depth=_depth + 1,
                    _seen=_seen,
                )
                for item in list(value)[:max_items]
            ]
            if len(value) > max_items:
                sanitized_items.append(f"<truncated {len(value) - max_items} items>")
            return sanitized_items
        if dataclasses.is_dataclass(value):
            return sanitize_llmobs_value(
                dataclasses.asdict(value),
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
                _depth=_depth + 1,
                _seen=_seen,
            )
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            try:
                dumped = model_dump(mode="json")
            except TypeError:
                dumped = model_dump()
            return sanitize_llmobs_value(
                dumped,
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
                _depth=_depth + 1,
                _seen=_seen,
            )
        if hasattr(value, "__dict__") and value.__dict__:
            return sanitize_llmobs_value(
                dict(value.__dict__),
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
                _depth=_depth + 1,
                _seen=_seen,
            )
        return _stringify_llmobs_tag(value)
    finally:
        _seen.discard(object_id)


def build_llmobs_context_tags(
    context: ExecutionContext,
    *,
    executable_name: str | None = None,
    executable_role: str | None = None,
    request_context: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build flat tags for Datadog LLM Observability and APM spans."""
    tags: dict[str, str] = {}

    def _set(key: str, value: Any | None) -> None:
        if value is None:
            return
        text = _stringify_llmobs_tag(value).strip()
        if text:
            tags[key] = text

    _set("call_id", context.call_id)
    _set("root_call_id", context.root_call_id)
    _set("parent_call_id", context.parent_call_id)
    _set("conversation_id", context.conversation_id)
    _set("message_id", context.message_id)
    _set("session_id", context.conversation_id or context.root_call_id or context.call_id)
    _set("tenant_id", context.tenant_id or get_tenant_id())
    _set("user_id", context.user_id or get_user_id())
    _set("execution.depth", context.depth)
    if executable_name:
        _set("executable.name", executable_name)
    if executable_role:
        _set("executable.role", executable_role)

    if isinstance(request_context, dict):
        for key in ("user_name", "user_email", "user_company", "user_title", "user_department", "user_timezone"):
            _set(key, request_context.get(key))
        _set("request_context.session_id", request_context.get("session_id"))
        _set("request_context.user_id", request_context.get("user_id"))
        _set("request_context.tenant_id", request_context.get("tenant_id"))

    return tags


def start_llmobs_span(
    kind: str,
    *,
    name: str,
    ml_app: str | None = None,
    session_id: str | None = None,
    input_data: Any | None = None,
    output_data: Any | None = None,
    metadata: dict[str, Any] | None = None,
    metrics: dict[str, float] | None = None,
    tags: dict[str, Any] | None = None,
) -> LLMObsSpanHandle:
    """Start a Datadog LLMObs span, or return a no-op handle when unavailable."""
    llmobs = _load_llmobs()
    if llmobs is None:
        return LLMObsSpanHandle(
            span=_NOOP_LLMOBS_SPAN,
            _context_manager=contextlib.nullcontext(_NOOP_LLMOBS_SPAN),
            active=False,
        )

    factory = getattr(llmobs, kind, None)
    if not callable(factory):
        return LLMObsSpanHandle(
            span=_NOOP_LLMOBS_SPAN,
            _context_manager=contextlib.nullcontext(_NOOP_LLMOBS_SPAN),
            active=False,
        )

    candidate_kwargs = [
        {
            "name": name,
            "ml_app": ml_app,
            "session_id": session_id,
            "input_data": input_data,
            "output_data": output_data,
            "metadata": metadata,
            "metrics": metrics,
            "tags": tags,
        },
        {"name": name, "ml_app": ml_app, "session_id": session_id},
        {"name": name, "ml_app": ml_app},
        {"name": name, "session_id": session_id},
        {"name": name},
        {},
    ]
    cm, span = _open_llmobs_context_manager(factory, candidate_kwargs)
    handle = LLMObsSpanHandle(span=span, _context_manager=cm, active=True)
    if any(value is not None for value in (input_data, output_data, metadata, metrics, tags)):
        annotate_llmobs_span(
            span=span,
            input_data=input_data,
            output_data=output_data,
            metadata=metadata,
            metrics=metrics,
            tags=tags,
        )
    return handle


def annotate_llmobs_span(
    *,
    span: Any | None = None,
    input_data: Any | None = None,
    output_data: Any | None = None,
    metadata: dict[str, Any] | None = None,
    metrics: dict[str, float] | None = None,
    tags: dict[str, Any] | None = None,
) -> None:
    """Annotate a Datadog LLMObs span, or no-op when unavailable."""
    llmobs = _load_llmobs()
    if llmobs is not None:
        annotate = getattr(llmobs, "annotate", None)
        if callable(annotate):
            kwargs = {
                "span": span,
                "input_data": input_data,
                "output_data": output_data,
                "metadata": metadata,
                "metrics": metrics,
                "tags": tags,
            }
            try:
                annotate(**_filter_none(kwargs))
                return
            except TypeError:
                pass
            except (ValueError, RuntimeError):
                pass

    if span is None:
        return

    if metadata and hasattr(span, "set_tag"):
        for key, value in metadata.items():
            span.set_tag(f"metadata.{key}", value)
    if tags and hasattr(span, "set_tag"):
        for key, value in tags.items():
            span.set_tag(key, value)
    if metrics and hasattr(span, "set_metric"):
        for key, value in metrics.items():
            span.set_metric(key, float(value))


@dataclass
class ExecutionMetrics:
    """Metrics for execution performance and LLM usage."""

    duration: float | None = None
    success: bool = True
    error_type: str | None = None
    error_message: str | None = None
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_cost: float = 0.0
    llm_calls: int = 0
    models_used: list[str] | None = None
    context_window_size: int | None = None
    context_usage_percentage: float | None = None
    custom_metrics: dict[str, Any] | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self):
        if self.models_used is None:
            self.models_used = []
        if self.custom_metrics is None:
            self.custom_metrics = {}

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for event content."""
        return {
            "duration": self.duration,
            "success": self.success,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "total_tokens": self.total_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_cost": self.total_cost,
            "llm_calls": self.llm_calls,
            "models_used": self.models_used,
            "context_window_size": self.context_window_size,
            "context_usage_percentage": self.context_usage_percentage,
            "custom_metrics": self.custom_metrics,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass
class Event:
    """Universal event object for streaming execution results."""

    type: EventType
    call_id: str
    parent_call_id: str | None = None
    root_call_id: str | None = None
    content: Any | None = None
    metadata: EventMetadata | None = None
    timestamp: datetime | None = None
    seq: int | None = None  # Sequence number for deterministic ordering

    def __post_init__(self):
        if self.timestamp is None:
            self.timestamp = datetime.now(timezone.utc)
        # Ensure root_call_id is always set for timeline reconstruction.
        if self.root_call_id is None:
            self.root_call_id = self.call_id

    @classmethod
    def start(
        cls,
        call_id: str,
        name: str,
        role: ExecutionType | str,
        input: Any,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        seq: int | None = None,
    ) -> "Event":
        """Create a start event."""
        role_value = role.value if hasattr(role, "value") else str(role)
        return cls(
            EventType.START,
            call_id,
            parent_call_id,
            root_call_id,
            {"name": name, "role": role_value, "input": input},
            (metadata or EventMetadata(content_type="json")).with_content_type("json"),
            seq=seq,
        )

    @classmethod
    def delta(
        cls,
        call_id: str,
        content: Any,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        seq: int | None = None,
    ) -> "Event":
        """Create a delta event."""
        return cls(EventType.DELTA, call_id, parent_call_id, root_call_id, content, metadata, seq=seq)

    @classmethod
    def end(
        cls,
        call_id: str,
        result: Any = None,
        metrics: ExecutionMetrics | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        seq: int | None = None,
    ) -> "Event":
        """Create an end event."""
        content = {"result": result, **(metrics.to_dict() if metrics else {})}
        if metadata and metadata.content_type:
            resolved_metadata = metadata
        else:
            if isinstance(result, (dict, list)):
                inferred = "json"
            elif isinstance(result, str):
                inferred = "markdown"
            else:
                inferred = "text"
            resolved_metadata = (metadata or EventMetadata()).with_content_type(inferred)
        return cls(EventType.END, call_id, parent_call_id, root_call_id, content, resolved_metadata, seq=seq)

    @classmethod
    def error(
        cls,
        call_id: str,
        error_message: str,
        error_type: str = "ExecutionError",
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        seq: int | None = None,
    ) -> "Event":
        """Create an error event."""
        return cls(
            EventType.ERROR,
            call_id,
            parent_call_id,
            root_call_id,
            {"error_message": error_message, "error_type": error_type},
            (metadata or EventMetadata(content_type="json")).with_content_type("json"),
            seq=seq,
        )


class Executable(ABC):
    """
    Base class for executable components (agents, tools, sub-agents).
    Provides execution lifecycle, event streaming, and performance metrics.
    """

    def __init__(
        self,
        name: str | None = None,
        description: str | None = None,
        label: str | None = None,
        icon: str | None = None,
        icon_type: str | None = None,
        verbose: bool = False,
        timeout: float | None = None,
        enable_metrics: bool = True,
    ):
        """Initialize an Executable with core functionality."""
        self.name = name or getattr(self, "name", self.__class__.__name__)
        self.description = description or getattr(self, "description", f"Executable: {self.name}")
        self.label = label or getattr(self, "label", None)
        self.icon = icon or getattr(self.__class__, "_default_icon", None)
        self.icon_type = icon_type or getattr(self, "icon_type", "heroicon")
        self.verbose = verbose
        self.timeout = DEFAULT_EXECUTABLE_TIMEOUT if timeout is None else timeout
        self.enable_metrics = enable_metrics

        self.request_count = 0
        self.total_duration = 0.0
        self.success_count = 0
        self.error_count = 0

    @property
    def role(self) -> ExecutionType:
        """
        Execution type for this executable (AGENT, SUB_AGENT, TOOL, SUB_TOOL).
        """
        class_role = getattr(self.__class__, "_role", None)
        if class_role is not None:
            return class_role
        raise NotImplementedError(f"{self.__class__.__name__} must define a 'role' property or '_role' class attribute")

    def get_display_metadata(self) -> dict[str, Any]:
        """Return display metadata for timeline/event rendering.

        Cache the computed values once, but return a fresh shallow copy so callers
        cannot mutate shared state across concurrent tool executions.
        """
        if not hasattr(self, "_display_metadata_cache"):
            name = self.name
            self._display_metadata_cache = {
                "icon": self.icon,
                "icon_color": getattr(self, "icon_color", None),
                "animation_type": getattr(self, "animation_type", None),
                "content_type": getattr(self, "inferred_content_type", None),
                "display_name": name,
                "label": self.label or name,
                "description": self.description,
                "source_type": getattr(self, "source_type", None),
                "show_prompt_to_user": getattr(self, "show_prompt_to_user", False),
                "show_in_timeline": getattr(self, "show_in_timeline", True),
                "show_in_panel": getattr(self, "show_in_panel", False),
            }
        return dict(self._display_metadata_cache)

    async def run(
        self,
        input: str,
        *,
        stream: bool = True,
        verbose: bool | None = None,
        call_id: str | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        initial_seq: int | None = None,
        cancellation_token: asyncio.Event | None = None,
        **kwargs,
    ) -> AsyncGenerator[Event, None]:
        """
        Execute with lifecycle management and streaming.

        Args:
            input: Input to process.
            stream: Controls response delivery mode.
                - True: DELTA events are yielded immediately as they occur (streaming).
                - False: DELTA events are aggregated; final result sent in END event only.
            verbose: Controls visibility of nested execution events (tools, sub-agents).
                - True: All nested START/DELTA/END events are emitted to the client.
                - False: Nested events are suppressed; only this execution's events are emitted.
                Note: Approval events always emit regardless of this setting.
            call_id: Unique identifier for this execution.
            parent_call_id: Parent execution ID for nesting.
            root_call_id: Root execution ID for the entire call chain.
            metadata: Additional metadata.
            conversation_id: Conversation context ID.
            message_id: Message context ID.
            conversation_history: Conversation history for context.
            initial_seq: Starting sequence number (for continuing existing conversations).
            cancellation_token: External cancellation token from parent execution.
                If provided, this execution shares the parent's cancellation signal
                and will not register/deregister its own call in the cancellation registry.

        Yields:
            Event: Stream of execution events (START, DELTA*, END or ERROR).
        """
        if call_id is None:
            call_id = str(uuid.uuid4())

        if verbose is None:
            verbose = self.verbose

        # If external cancellation token provided, use it; otherwise register our own
        if cancellation_token is not None:
            owns_registration = False
        else:
            cancellation_token = await register_call(call_id)
            owns_registration = True

        context = ExecutionContext(
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=stream,
            verbose=verbose,
            metadata=metadata
            or EventMetadata(
                icon=self.icon,
                display_name=self.name,
                label=self.label,
                description=self.description,
            ),
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history,
            cancellation_token=cancellation_token,
            tenant_id=kwargs.get("tenant_id") or get_tenant_id(),
            user_id=kwargs.get("user_id") or get_user_id(),
            initial_seq=initial_seq,
            depth=kwargs.get("depth", 0),
        )

        # Default agent/sub-agent textual output to markdown for UI rendering unless explicitly overridden.
        # Tools already provide an explicit content_type via Tool.run().
        if (
            context.metadata
            and not context.metadata.content_type
            and self.role in (ExecutionType.AGENT, ExecutionType.SUB_AGENT)
        ):
            context.metadata = context.metadata.with_content_type("markdown")

        # Emit START for the root execution regardless of verbose so clients can
        # reliably bind stream lifecycle to a call_id. Nested START events remain
        # gated by verbose to avoid exposing tool/sub-agent containers when verbose=False.
        if verbose or parent_call_id is None:
            yield Event.start(
                call_id=call_id,
                name=self.name,
                role=self.role,
                input=input,
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            )

        start_time = time.perf_counter()
        success = True
        final_result = None
        terminal_error_type: str | None = None
        terminal_error_message: str | None = None

        from framework.observability.metrics import MetricsClient
        from framework.observability.tracing import start_span
        from framework.observability.tracing import tag_span as _tag_span

        request_context = kwargs.get("request_context") if isinstance(kwargs.get("request_context"), dict) else None
        span_tags = build_llmobs_context_tags(
            context,
            executable_name=self.name,
            executable_role=self.role.value,
            request_context=request_context,
        )

        _obs_span_cm = start_span(
            f"{self.role.value}.execute",
            resource=self.name,
            tags={
                "call_id": call_id,
                "parent_call_id": parent_call_id or "",
                "agent.name": self.name,
                "agent.role": self.role.value,
                **span_tags,
            },
        )
        _obs_span = _obs_span_cm.__enter__()
        _obs_span_closed = False

        llmobs_handle: LLMObsSpanHandle | None = None
        if context.parent_call_id is None:
            llmobs_kind = "workflow" if self.role in (ExecutionType.AGENT, ExecutionType.SUB_AGENT) else "tool"
            llmobs_handle = start_llmobs_span(
                llmobs_kind,
                name=self.name,
                ml_app=os.environ.get("DD_LLMOBS_ML_APP") or os.environ.get("DD_SERVICE") or self.name,
                session_id=context.conversation_id or context.root_call_id or context.call_id,
                input_data=sanitize_llmobs_value(input),
                tags=span_tags,
            )

        try:
            full_result = []

            async for event in self._do(input, context, **kwargs):
                if context.cancellation_token and context.cancellation_token.is_set():
                    raise OperationCancelled(context.call_id)

                is_nested_call = event.call_id != call_id
                is_this_call = not is_nested_call

                is_user_interaction_event = event.type in USER_INTERACTION_EVENT_TYPES

                # Determine if this event should be yielded to the client
                should_yield = False

                if is_user_interaction_event:
                    # Approval/question events always emit
                    should_yield = True
                elif is_nested_call:
                    # Nested events (tools, sub-agents) only emit when verbose=True
                    should_yield = verbose
                elif event.type == EventType.DELTA:
                    # This execution's DELTA events: yield immediately if streaming,
                    # otherwise they're aggregated and included in END event
                    should_yield = stream
                else:
                    # This execution's START/END/ERROR events always emit
                    should_yield = True

                if should_yield:
                    yield event

                # Always aggregate this execution's deltas for the final result
                if is_this_call and event.type == EventType.DELTA and event.content is not None:
                    full_result.append(event.content)

            if full_result:
                final_result = self._aggregate_deltas(full_result)

            self.success_count += 1

        except OperationCancelled:
            success = False
            final_result = None
            self.error_count += 1
            terminal_error_type = "OperationCancelled"
            terminal_error_message = "Operation cancelled by user request"

            try:
                _obs_span_cm.__exit__(*sys.exc_info())
                _obs_span_closed = True
            except (ConnectionError, TimeoutError, ValueError):
                pass

            # Persist a root-level cancelled assistant segment so timeline reconstruction
            # preserves the assistant turn across page refreshes.
            if context.conversation_id and self.role == ExecutionType.AGENT and parent_call_id is None:
                try:
                    from framework.services.execution_service import ExecutionService

                    await ExecutionService.record_text_segment(
                        conversation_id=context.conversation_id,
                        call_id=call_id,
                        parent_call_id=None,
                        root_call_id=context.root_call_id,
                        content="",
                        seq=context.next_seq(),
                        extra_metadata={"cancelled": True},
                        status="cancelled",
                    )
                except (ValueError, TypeError, RuntimeError):
                    # Never block cancellation event streaming on persistence failures.
                    pass

            yield Event.error(
                call_id=call_id,
                error_message="Operation cancelled by user request",
                error_type="OperationCancelled",
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            )
            return

        except asyncio.CancelledError:
            # Preserve cooperative cancellation semantics end-to-end.
            raise

        except Exception as e:  # noqa: BLE001 — top-level execution catch-all; CancelledError handled above
            success = False
            final_result = None
            self.error_count += 1
            terminal_error_type = type(e).__name__
            terminal_error_message = str(e)

            try:
                _obs_span_cm.__exit__(*sys.exc_info())
                _obs_span_closed = True
            except (ValueError, TypeError, RuntimeError):
                pass

            error_info = None
            if isinstance(e, FrameworkError):
                try:
                    error_info = e.to_error_info().model_dump()  # type: ignore[attr-defined]
                except (ValueError, TypeError, RuntimeError):
                    error_info = None

            # Persist error as agent text part for root-level agent executions only.
            # This ensures errors are visible on page refresh.
            if (
                context.conversation_id
                and self.role == ExecutionType.AGENT
                and parent_call_id is None  # Only root agent, not nested
            ):
                try:
                    from framework.services.execution_service import ExecutionService

                    error_content = "**Error**: Something went wrong while processing your request."
                    await ExecutionService.record_text_segment(
                        conversation_id=context.conversation_id,
                        call_id=call_id,
                        parent_call_id=parent_call_id,
                        root_call_id=call_id,
                        content=error_content,
                        seq=context.next_seq(),
                        extra_metadata={
                            "is_error": True,
                            "error_type": type(e).__name__,
                            "error_message": str(e),
                            "error_info": error_info,
                        },
                    )
                except (ValueError, TypeError, RuntimeError) as persist_err:
                    logger.error(
                        "Failed to persist error text conversation_id=%s call_id=%s: %s",
                        context.conversation_id,
                        call_id,
                        persist_err,
                    )

            # Preserve stable keys (error_message/error_type) while adding minimal context
            # for debugging and downstream handling.
            yield Event(
                type=EventType.ERROR,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                content={
                    "error_message": str(e),
                    "error_type": type(e).__name__,
                    "error_info": error_info,
                    "executable": {
                        "name": self.name,
                        "role": self.role.value,
                        "class": f"{self.__class__.__module__}.{self.__class__.__name__}",
                    },
                },
                metadata=(context.metadata or EventMetadata(content_type="json")).with_content_type("json"),
                seq=context.next_seq(),
            )
            return

        finally:
            # Only deregister if we registered (not using parent's token)
            if owns_registration:
                await deregister_call(call_id)

            duration = time.perf_counter() - start_time
            self.request_count += 1
            self.total_duration += duration

            if llmobs_handle is not None:
                llmobs_status = (
                    "success" if success else ("cancelled" if terminal_error_type == "OperationCancelled" else "error")
                )
                llmobs_output = (
                    sanitize_llmobs_value(final_result)
                    if success
                    else sanitize_llmobs_value(
                        {
                            "status": llmobs_status,
                            "error_type": terminal_error_type,
                            "error_message": terminal_error_message,
                            "result": final_result,
                        }
                    )
                )
                with contextlib.suppress(Exception):
                    annotate_llmobs_span(
                        span=llmobs_handle.span,
                        output_data=llmobs_output,
                        metrics={"duration_ms": duration * 1000},
                        tags={**span_tags, "status": llmobs_status},
                    )
                llmobs_handle.close()

            # Close observability span and emit metrics
            try:
                _tag_span("success", success)
                if hasattr(_obs_span, "set_metric"):
                    _obs_span.set_metric("duration_ms", duration * 1000)
                else:
                    _tag_span("duration_ms", duration * 1000)
                if not success and terminal_error_type:
                    _tag_span("error.type", terminal_error_type)
                    _tag_span("error.msg", terminal_error_message or "")
                if not _obs_span_closed:
                    _obs_span_cm.__exit__(None, None, None)
            except (ValueError, TypeError, RuntimeError):
                pass

            try:
                _obs_metrics = MetricsClient.get()
                _obs_tags = [
                    f"name:{self.name}",
                    f"role:{self.role.value}",
                    f"success:{str(success).lower()}",
                ]
                _obs_metrics.histogram("execution.duration_seconds", duration, tags=_obs_tags)
                _obs_metrics.increment("execution.count", tags=_obs_tags)
                if not success:
                    _obs_metrics.increment("execution.errors", tags=_obs_tags)
            except (ValueError, TypeError, RuntimeError):
                pass

            # Failed/cancelled root agent runs: clear stale response chain and persist metrics.
            if not success and self.role == ExecutionType.AGENT and parent_call_id is None and context.conversation_id:
                context.custom_metrics.pop("last_response_id", None)
                context.custom_metrics.pop("last_response_provider", None)
                try:
                    from framework.services.conversation_service import ConversationService

                    await ConversationService.clear_last_response_id(context.conversation_id)
                except (ValueError, TypeError, RuntimeError) as e:
                    from framework.logging.enhanced_logger import get_logger as _get_logger

                    _get_logger().warning(
                        "Failed to clear last_response_id after failed root execution for conversation '%s': %s",
                        context.conversation_id,
                        e,
                    )
                try:
                    from framework.services.execution_service import ExecutionService

                    llm_metrics = context.get_llm_metrics()
                    custom_metrics = dict(context.get_custom_metrics() or {})
                    models_used = llm_metrics.get("models_used") or []
                    primary_model = custom_metrics.get("primary_model") or (
                        models_used[0] if models_used else "unknown"
                    )
                    primary_total_tokens = custom_metrics.get("primary_total_tokens")
                    if primary_total_tokens is None:
                        primary_total_tokens = llm_metrics.get("total_tokens", 0)
                    primary_context_window_size = custom_metrics.get("primary_context_window_size")
                    if primary_context_window_size is None:
                        primary_context_window_size = llm_metrics.get("context_window_size")
                    if primary_context_window_size is None:
                        primary_context_window_size = 0
                    primary_context_usage_percentage = custom_metrics.get("primary_context_usage_percentage")
                    if primary_context_usage_percentage is None:
                        primary_context_usage_percentage = llm_metrics.get("context_usage_percentage")
                    if primary_context_usage_percentage is None:
                        primary_context_usage_percentage = 0.0

                    custom_metrics["primary_model"] = primary_model
                    custom_metrics["primary_total_tokens"] = primary_total_tokens
                    custom_metrics["primary_context_window_size"] = primary_context_window_size
                    custom_metrics["primary_context_usage_percentage"] = primary_context_usage_percentage

                    await ExecutionService.log_execution_metrics(
                        call_id=call_id,
                        conversation_id=context.conversation_id,
                        execution_type=ExecutionType.AGENT,
                        metrics=ExecutionMetrics(
                            duration=duration,
                            success=False,
                            error_type=terminal_error_type or "ExecutionError",
                            error_message=terminal_error_message,
                            total_tokens=llm_metrics.get("total_tokens", 0),
                            input_tokens=llm_metrics.get("input_tokens", 0),
                            output_tokens=llm_metrics.get("output_tokens", 0),
                            total_cost=llm_metrics.get("total_cost", 0.0),
                            llm_calls=llm_metrics.get("llm_calls", 0),
                            models_used=models_used,
                            context_window_size=llm_metrics.get("context_window_size"),
                            context_usage_percentage=llm_metrics.get("context_usage_percentage"),
                            custom_metrics=custom_metrics,
                        ),
                    )
                except (ValueError, TypeError, RuntimeError):
                    # Never block terminal stream events on metrics persistence failures.
                    pass

            if success:
                has_error = isinstance(final_result, dict) and "error_message" in final_result
                was_successful = not has_error

                if self.enable_metrics:
                    llm_metrics = context.get_llm_metrics()
                    metrics = ExecutionMetrics(
                        duration=duration,
                        success=was_successful,
                        error_type="ToolError" if has_error else None,
                        error_message=str(final_result.get("error_message", ""))
                        if has_error and isinstance(final_result, dict)
                        else None,
                        total_tokens=llm_metrics["total_tokens"],
                        input_tokens=llm_metrics["input_tokens"],
                        output_tokens=llm_metrics["output_tokens"],
                        total_cost=llm_metrics["total_cost"],
                        llm_calls=llm_metrics["llm_calls"],
                        models_used=llm_metrics["models_used"],
                        context_window_size=llm_metrics["context_window_size"],
                        context_usage_percentage=llm_metrics["context_usage_percentage"],
                        custom_metrics=context.get_custom_metrics(),
                    )
                else:
                    metrics = None

                yield Event.end(
                    call_id=call_id,
                    result=final_result,
                    metrics=metrics,
                    parent_call_id=parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                    seq=context.next_seq(),
                )

    def get_performance_stats(self) -> dict[str, Any]:
        """Get performance statistics."""
        return {
            "name": self.name,
            "total_requests": self.request_count,
            "success_count": self.success_count,
            "error_count": self.error_count,
            "success_rate": self.success_count / self.request_count if self.request_count > 0 else 0.0,
            "total_duration": self.total_duration,
            "avg_duration": self.total_duration / self.request_count if self.request_count > 0 else 0.0,
        }

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for API responses."""
        # Resolve icon metadata
        icon_metadata = IconResolver.get_icon_metadata(icon=self.icon, icon_type=getattr(self, "icon_type", None))

        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "icon": icon_metadata.get("icon"),
            "icon_type": icon_metadata.get("type"),
            "icon_url": icon_metadata.get("url"),
            "icon_display": icon_metadata.get("display"),
            "role": self.role.value,
            "performance_stats": self.get_performance_stats(),
        }

    @abstractmethod
    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        """Execute core business logic. Yield Event.delta() for results."""
        raise NotImplementedError("Subclasses must implement _do method")
        if False:  # pragma: no cover
            yield Event.delta(call_id="noop", content=None)

    def _aggregate_deltas(self, full_result: list[Any]) -> Any:
        """Aggregate delta events into final result."""
        if not full_result:
            return None
        if len(full_result) == 1:
            return full_result[0]
        if all(isinstance(c, str) and c for c in full_result):
            joined = "".join(full_result)
            parsed = safe_json_loads(joined)
            # Don't treat valid JSON "null"/"true"/"false"/numbers/strings as a failed parse.
            if parsed is not None:
                return parsed
            stripped = joined.strip()
            if stripped in {"null", "true", "false"}:
                return parsed
            return joined
        return next((r for r in reversed(full_result) if not isinstance(r, str)), full_result[-1])


__all__ = [
    "EventType",
    "EventMetadata",
    "ExecutionContext",
    "ExecutionMetrics",
    "Event",
    "Executable",
    "LLMObsSpanHandle",
    "annotate_llmobs_span",
    "build_llmobs_context_tags",
    "sanitize_llmobs_value",
    "start_llmobs_span",
]
