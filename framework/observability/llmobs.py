"""Safe wrappers around Datadog LLM Observability.

These helpers degrade to no-ops when ddtrace, ddtrace.llmobs, or the required
environment flags are unavailable. The rest of the codebase can call them
unconditionally without paying a failure penalty in local/dev environments.
"""

from __future__ import annotations

import contextlib
import dataclasses
from dataclasses import dataclass
import hashlib
import json
import os
import re
from typing import TYPE_CHECKING, Any

from framework.context.tool_context import get_tenant_id, get_user_id
from framework.observability._noop import NOOP_SPAN
from framework.security.redaction import redact_text

if TYPE_CHECKING:
    from framework.execution.runtime_context import RuntimeContext
    from framework.models.executable import ExecutionContext

_LLMOBS = None
_LLMOBS_LOAD_ERROR: Exception | None = None

_NOOP_SPAN = NOOP_SPAN

_SENSITIVE_LLMOBS_KEY_RE = re.compile(
    r"(?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret|password|api[_-]?key|authorization|bearer|cookie|credential|passwd|private[_-]?key)",
    re.IGNORECASE,
)

# Cached at module import — these env vars don't change during process lifetime.
_DD_ML_APP_ENV = (os.environ.get("DD_LLMOBS_ML_APP") or "").strip() or None
_DD_SERVICE_ENV = (os.environ.get("DD_SERVICE") or "").strip() or None


# Read through ``settings`` so this stays in lockstep with the Pydantic
# ``DD_LLMOBS_CAPTURE_CONTENT: bool`` field — Pydantic accepts a wider
# truthy set (e.g. ``"t"``, ``"y"``, ``"on"``, ``"YES"``) than a local
# in-set check would, so deferring to Pydantic keeps the flag's
# interpretation identical across the app. The import is inline rather
# than top-level so the observability module stays importable from
# settings.py without circularity risk. Re-evaluate on every call so
# ``monkeypatch.setattr(settings, ...)`` in tests (and any future
# runtime reconfiguration) takes effect.
def _resolve_capture_content() -> bool:
    from config.settings import settings

    return bool(settings.DD_LLMOBS_CAPTURE_CONTENT)


def resolve_ml_app(fallback: str | None = None, *, use_service_fallback: bool = True) -> str | None:
    """Return the ml_app name for LLMObs spans.

    Resolution is ``DD_LLMOBS_ML_APP`` → ``DD_SERVICE`` → caller's ``fallback``.
    The ``DD_SERVICE`` step matches the value ``LLMObs.enable()`` uses (in
    prod, Dockerfile/docker-compose set ``DD_SERVICE=agentflow``), so spans
    line up with the runtime ml_app dimension instead of fragmenting it.

    Call sites that want strict env-only behavior (e.g. litellm_service.py
    passing ``None`` when ``DD_LLMOBS_ML_APP`` is unset) pass
    ``use_service_fallback=False``.

    Returns ``None`` when no source is set — LLMObs span creation treats
    that as disabled and skips its work.
    """
    if use_service_fallback:
        return _DD_ML_APP_ENV or _DD_SERVICE_ENV or fallback
    return _DD_ML_APP_ENV or fallback


def _llmobs_enabled() -> bool:
    # Keep this truthy set in sync with app/lifespan.py::_enable_llmobs.
    # If this accepts a value lifespan doesn't, startup won't call
    # LLMObs.enable() and per-call helpers would attempt spans against an
    # uninitialized backend.
    return os.environ.get("DD_LLMOBS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def llmobs_capture_content_enabled() -> bool:
    """Return true when raw prompt/tool content may be sent to LLMObs."""
    return _resolve_capture_content()


def llmobs_active() -> bool:
    """Return true when Datadog LLMObs can consume per-call payloads."""
    return _load_llmobs() is not None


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


def _filter_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in kwargs.items() if value is not None}


def _enter_context_manager(factory: Any, kwargs: dict[str, Any], default_span: Any = _NOOP_SPAN):
    """Enter a Datadog context manager, or return a no-op span on failure."""
    try:
        cm = factory(**_filter_kwargs(kwargs))
        span = cm.__enter__()
        return cm, span
    except Exception:  # noqa: BLE001 — best-effort; ddtrace raises internal types
        return contextlib.nullcontext(default_span), default_span


def _looks_like_signature_mismatch(error: TypeError) -> bool:
    message = str(error).lower()
    return "unexpected keyword" in message or "positional argument" in message or "required positional" in message


def _open_llmobs_context_manager(factory: Any, candidate_kwargs: list[dict[str, Any]]) -> tuple[Any, Any]:
    """Try factory(**kwargs) for each candidate-kwargs shape in order.

    ``ddtrace``'s workflow/tool/agent span factories have evolved their
    signatures across versions. Callers that want to stay compatible pass
    a list of kwarg shapes in order of richness; we try each and fall
    back on signature mismatch.
    """
    for kwargs in candidate_kwargs:
        try:
            cm = factory(**_filter_kwargs(kwargs))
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
    return contextlib.nullcontext(_NOOP_SPAN), _NOOP_SPAN


@dataclass(slots=True)
class LLMObsSpanHandle:
    """Small wrapper around a managed LLM span."""

    span: Any
    _context_manager: Any
    active: bool = True

    def annotate(
        self,
        *,
        input_data: Any | None = None,
        output_data: Any | None = None,
        metadata: dict[str, Any] | None = None,
        metrics: dict[str, float] | None = None,
        tags: dict[str, Any] | None = None,
    ) -> None:
        annotate_llmobs_span(
            span=self.span,
            input_data=input_data,
            output_data=output_data,
            metadata=metadata,
            metrics=metrics,
            tags=tags,
        )

    def close(self, exc_info: tuple[Any, Any, Any] | None = None) -> None:
        if not self.active:
            return
        self.active = False
        if exc_info is None:
            exc_info = (None, None, None)
        with contextlib.suppress(Exception):
            self._context_manager.__exit__(*exc_info)


def start_llm_span(
    *,
    name: str = "llm",
    ml_app: str | None = None,
    model_name: str | None = None,
    model_provider: str | None = None,
    input_data: Any | None = None,
    output_data: Any | None = None,
    metadata: dict[str, Any] | None = None,
    metrics: dict[str, float] | None = None,
    tags: dict[str, Any] | None = None,
) -> LLMObsSpanHandle:
    """Start a Datadog LLM span, or return a no-op span handle."""
    llmobs = _load_llmobs()
    if llmobs is None:
        return LLMObsSpanHandle(span=_NOOP_SPAN, _context_manager=contextlib.nullcontext(_NOOP_SPAN), active=False)

    factory = getattr(llmobs, "llm", None)
    if not callable(factory):
        return LLMObsSpanHandle(span=_NOOP_SPAN, _context_manager=contextlib.nullcontext(_NOOP_SPAN), active=False)

    # ``LLMObs.llm()`` accepts only span identity; payload fields are
    # annotations. Passing them to the factory raises ``TypeError``, which
    # ``_enter_context_manager`` turns into a no-op span, so no framework LLM
    # span was ever exported.
    cm, span = _enter_context_manager(
        factory,
        {"name": name, "ml_app": ml_app, "model_name": model_name, "model_provider": model_provider},
    )
    handle = LLMObsSpanHandle(span=span, _context_manager=cm, active=True)
    if any(value is not None for value in (input_data, output_data, metadata, metrics, tags)):
        handle.annotate(
            input_data=input_data,
            output_data=output_data,
            metadata=metadata,
            metrics=metrics,
            tags=tags,
        )
    return handle


@contextlib.contextmanager
def annotation_context(
    *,
    prompt: dict[str, Any] | None = None,
    tags: dict[str, Any] | None = None,
) -> Any:
    """Best-effort Datadog annotation context used for prompt tracking."""
    llmobs = _load_llmobs()
    if llmobs is None:
        yield None
        return

    factory = getattr(llmobs, "annotation_context", None)
    if not callable(factory):
        yield None
        return

    cm, _span = _enter_context_manager(factory, {"prompt": prompt, "tags": tags})
    with cm:
        yield _span


def finish_llm_span(handle: LLMObsSpanHandle | None, exc_info: tuple[Any, Any, Any] | None = None) -> None:
    """Finish a managed LLM span handle."""
    if handle is None:
        return
    handle.close(exc_info=exc_info)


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
    """Start a Datadog LLMObs span for an arbitrary span kind.

    Pass ``kind`` as one of ddtrace's LLMObs span factories — ``workflow``,
    ``tool``, ``agent``, ``retrieval``, etc. ``start_llm_span`` is the
    sibling specialisation pinned to ``kind="llm"`` with model-name +
    model-provider metadata.

    Returns a no-op handle when ddtrace is unavailable, not enabled, or
    the requested ``kind`` factory doesn't exist on the installed
    version. Tries a ladder of kwarg shapes so callers don't have to
    know exactly what the installed ddtrace accepts.
    """
    llmobs = _load_llmobs()
    if llmobs is None:
        return LLMObsSpanHandle(span=_NOOP_SPAN, _context_manager=contextlib.nullcontext(_NOOP_SPAN), active=False)

    factory = getattr(llmobs, kind, None)
    if not callable(factory):
        return LLMObsSpanHandle(span=_NOOP_SPAN, _context_manager=contextlib.nullcontext(_NOOP_SPAN), active=False)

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
    """Annotate a Datadog LLMObs span, or no-op when unavailable.

    Works for any span kind — ``llm`` from ``start_llm_span`` and
    ``workflow`` / ``tool`` / ``agent`` / ``retrieval`` from
    ``start_llmobs_span``. Falls back to direct ``span.set_tags`` /
    ``span.set_metric`` calls when LLMObs isn't loaded or the
    ``LLMObs.annotate`` call raises.
    """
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
            with contextlib.suppress(Exception):  # noqa: BLE001 — best-effort; ddtrace raises internal types
                annotate(**_filter_kwargs(kwargs))
                return

    if span is None:
        return
    if (metadata or tags) and hasattr(span, "set_tags"):
        merged: dict[str, Any] = {}
        if metadata:
            merged.update({f"metadata.{key}": value for key, value in metadata.items()})
        if tags:
            merged.update(tags)
        span.set_tags(merged)
    if metrics and hasattr(span, "set_metric"):
        for key, value in metrics.items():
            span.set_metric(key, float(value))


def mark_llmobs_span_error(
    *,
    span: Any | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
) -> None:
    """Mark a native Datadog LLMObs span as an application failure.

    LLMObs derives its serialized ``status`` from the underlying ddtrace
    span's ``error`` flag. Application failures are often represented by an
    emitted terminal event or a result object, so there is no exception for
    the context manager to observe at close time. Set the flag explicitly and
    attach bounded, redacted diagnostics without manufacturing an exception
    (and therefore without recording a raw traceback).
    """
    if span is None or span is _NOOP_SPAN:
        return

    try:
        span.error = 1
        error_tags: dict[str, str] = {}
        if error_type:
            error_tags["error.type"] = redact_text(str(error_type), max_chars=256)
        if error_message:
            error_tags["error.message"] = redact_text(str(error_message))
        if error_tags:
            span.set_tags(error_tags)
    except Exception:  # noqa: BLE001 — observability must never affect execution
        pass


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
    """Best-effort redaction + truncation for LLMObs annotations.

    Redacts values under keys matching ``_SENSITIVE_LLMOBS_KEY_RE``
    (tokens, secrets, credentials). Truncates long strings and large
    collections. Unwraps dataclasses / Pydantic models / objects with
    ``__dict__``. Breaks cycles with an id-based visited set.
    """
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
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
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
    request_context: RuntimeContext | None = None,
) -> dict[str, str]:
    """Build flat tags for Datadog LLM Observability and APM spans.

    Pulls call_id / root_call_id / parent_call_id / conversation_id /
    message_id / session_id / tenant_id / user_id / depth from the
    ``ExecutionContext`` and splats user fields from ``RuntimeContext``
    if provided. Empty / None values are dropped.
    """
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

    if request_context is not None:
        _set("user_name", request_context.user_name)
        _set("user_email", request_context.user_email)
        _set("user_company", request_context.user_company)
        _set("user_title", request_context.user_title)
        _set("user_department", request_context.user_department)
        _set("user_timezone", request_context.user_timezone)

    return tags


def build_prompt_metadata(
    *,
    messages: list[dict[str, Any]],
    model: str,
    stream: bool,
    tool_choice: str | None,
    tool_count: int,
    reasoning_effort: str | None,
    reasoning_summary: str | None,
    operation: str = "create_response",
) -> dict[str, Any]:
    """Build prompt/version metadata for LLM prompt tracking."""
    system_messages = []
    for message in messages:
        role = message.get("role")
        role_value = role.value if role is not None and hasattr(role, "value") else str(role)
        if role_value != "system":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            if llmobs_capture_content_enabled():
                system_messages.append(sanitize_llmobs_value(content.strip(), max_string=4096))
            else:
                system_messages.append(f"<redacted system message chars={len(content)}>")

    prompt_template = {
        "system_messages": system_messages,
        "model": model,
        "stream": stream,
        "tool_choice": tool_choice or "auto",
        "tool_count": tool_count,
        "reasoning_effort": reasoning_effort,
        "reasoning_summary": reasoning_summary,
    }
    template_text = json.dumps(prompt_template, sort_keys=True, ensure_ascii=False)
    version = hashlib.sha256(template_text.encode("utf-8")).hexdigest()[:12]
    return {
        "id": f"agentflow.litellm_service.{operation}",
        "chat_template": template_text,
        "version": f"sha256:{version}",
        "variables": {
            "model": model,
            "stream": stream,
            "tool_choice": tool_choice or "auto",
            "tool_count": tool_count,
            "reasoning_effort": reasoning_effort,
            "reasoning_summary": reasoning_summary,
        },
    }


def build_input_data(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert chat messages into LLMObs input annotations."""
    capture_content = llmobs_capture_content_enabled()
    input_data: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        role_value = role.value if role is not None and hasattr(role, "value") else str(role)
        entry: dict[str, Any] = {"role": role_value}

        content = message.get("content")
        if content is not None:
            if capture_content:
                entry["content"] = sanitize_llmobs_value(content)
            else:
                entry["content_redacted"] = True
                entry["content_chars"] = len(str(content))

        reasoning_content = message.get("reasoning_content")
        if isinstance(reasoning_content, str) and reasoning_content.strip():
            if capture_content:
                entry["reasoning_content"] = sanitize_llmobs_value(reasoning_content)
            else:
                entry["reasoning_content_redacted"] = True
                entry["reasoning_content_chars"] = len(reasoning_content)

        if role_value == "assistant":
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                entry["tool_calls"] = [
                    {
                        "name": (tool_call.get("function") or {}).get("name"),
                        **(
                            {"arguments": sanitize_llmobs_value((tool_call.get("function") or {}).get("arguments"))}
                            if capture_content
                            else {"arguments_redacted": True}
                        ),
                        "tool_id": tool_call.get("id"),
                        "type": tool_call.get("type"),
                    }
                    for tool_call in tool_calls
                    if isinstance(tool_call, dict)
                ]
        elif role_value == "tool":
            tool_call_id = message.get("tool_call_id")
            if isinstance(tool_call_id, str) and tool_call_id.strip():
                entry["tool_results"] = [
                    {
                        **(
                            {"result": sanitize_llmobs_value(content if content is not None else "")}
                            if capture_content
                            else {"result_redacted": True, "result_chars": len(str(content or ""))}
                        ),
                        "name": message.get("name"),
                        "tool_id": tool_call_id.strip(),
                        "type": "function",
                    }
                ]
        input_data.append(entry)
    return input_data


def build_output_data(
    *,
    content: str | None,
    reasoning_summary: str | None,
    tool_calls: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Convert the final assistant output into LLMObs output annotations."""
    capture_content = llmobs_capture_content_enabled()
    output: list[dict[str, Any]] = []

    if content is not None or tool_calls:
        entry: dict[str, Any] = {
            "role": "assistant",
        }
        if capture_content:
            entry["content"] = sanitize_llmobs_value(content or "")
        else:
            entry["content_redacted"] = True
            entry["content_chars"] = len(content or "")
        if tool_calls:
            entry["tool_calls"] = [
                {
                    "name": (tool_call.get("function") or {}).get("name"),
                    **(
                        {"arguments": sanitize_llmobs_value((tool_call.get("function") or {}).get("arguments"))}
                        if capture_content
                        else {"arguments_redacted": True}
                    ),
                    "tool_id": tool_call.get("id"),
                    "type": tool_call.get("type"),
                }
                for tool_call in tool_calls
                if isinstance(tool_call, dict)
            ]
        output.append(entry)

    if reasoning_summary:
        entry = {"role": "assistant", "metadata": {"content_type": "reasoning"}}
        if capture_content:
            entry["content"] = sanitize_llmobs_value(reasoning_summary)
        else:
            entry["content_redacted"] = True
            entry["content_chars"] = len(reasoning_summary)
        output.append(entry)

    return output


def build_metrics(
    *,
    input_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    total_cost: float | None,
    input_cost: float | None = None,
    output_cost: float | None = None,
    time_to_first_token: float | None = None,
) -> dict[str, float]:
    """Build a compact metrics payload for Datadog LLMObs annotations.

    ``reasoning_tokens`` is the provider-reported share of ``output_tokens``
    spent on hidden reasoning; it is reported, never added to the total.
    """
    metrics: dict[str, float] = {
        "input_tokens": float(input_tokens),
        "output_tokens": float(output_tokens),
        "total_tokens": float(input_tokens + output_tokens),
        "reasoning_tokens": float(reasoning_tokens),
    }
    if time_to_first_token is not None:
        metrics["time_to_first_token"] = float(time_to_first_token)
    if total_cost is not None:
        metrics["total_cost"] = float(total_cost)
    if input_cost is not None:
        metrics["input_cost"] = float(input_cost)
    if output_cost is not None:
        metrics["output_cost"] = float(output_cost)
    return metrics
