"""Safe wrappers around Datadog LLM Observability.

These helpers degrade to no-ops when ddtrace, ddtrace.llmobs, or the required
environment flags are unavailable. The rest of the codebase can call them
unconditionally without paying a failure penalty in local/dev environments.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any

_LLMOBS = None
_LLMOBS_LOAD_ERROR: Exception | None = None


class _NoOpSpan:
    """Minimal stand-in for a Datadog span."""

    trace_id: int = 0
    span_id: int = 0

    def set_tag(self, key: str, value: Any) -> None:  # noqa: ARG002
        pass

    def set_metric(self, key: str, value: float) -> None:  # noqa: ARG002
        pass

    def finish(self) -> None:
        pass


_NOOP_SPAN = _NoOpSpan()


def _llmobs_enabled() -> bool:
    return os.environ.get("DD_LLMOBS_ENABLED", "").strip().lower() in {"1", "true", "yes"}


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
    except (ValueError, TypeError, RuntimeError) as exc:  # pragma: no cover - import path depends on environment
        _LLMOBS_LOAD_ERROR = exc
        _LLMOBS = None
    return _LLMOBS


def _filter_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in kwargs.items() if value is not None}


def _looks_like_signature_mismatch(error: TypeError) -> bool:
    message = str(error).lower()
    return "unexpected keyword" in message or "positional argument" in message or "required positional" in message


def _enter_context_manager(factory: Any, candidate_kwargs: list[dict[str, Any]], default_span: Any = _NOOP_SPAN):
    """Best-effort entry into a Datadog context manager with fallback signatures."""
    for kwargs in candidate_kwargs:
        try:
            cm = factory(**_filter_kwargs(kwargs))
            span = cm.__enter__()
            return cm, span
        except TypeError as exc:
            if _looks_like_signature_mismatch(exc):
                continue
            break
        except (ValueError, RuntimeError):
            continue
    return contextlib.nullcontext(default_span), default_span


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
        annotate_llm_span(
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

    candidate_kwargs = [
        {
            "name": name,
            "ml_app": ml_app,
            "model_name": model_name,
            "model_provider": model_provider,
            "input_data": input_data,
            "output_data": output_data,
            "metadata": metadata,
            "metrics": metrics,
            "tags": tags,
        },
        {"name": name, "ml_app": ml_app, "model_name": model_name, "model_provider": model_provider},
        {"name": name, "ml_app": ml_app},
        {"name": name},
        {},
    ]
    cm, span = _enter_context_manager(factory, candidate_kwargs)
    return LLMObsSpanHandle(span=span, _context_manager=cm, active=True)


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

    candidate_kwargs = [
        {"prompt": prompt, "tags": tags},
        {"prompt": prompt},
        {"tags": tags},
        {},
    ]
    cm, _span = _enter_context_manager(factory, candidate_kwargs)
    with cm:
        yield _span


def annotate_llm_span(
    *,
    span: Any | None = None,
    input_data: Any | None = None,
    output_data: Any | None = None,
    metadata: dict[str, Any] | None = None,
    metrics: dict[str, float] | None = None,
    tags: dict[str, Any] | None = None,
) -> None:
    """Annotate the active LLM span, or silently no-op if unavailable."""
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
                annotate(**_filter_kwargs(kwargs))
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


def finish_llm_span(handle: LLMObsSpanHandle | None, exc_info: tuple[Any, Any, Any] | None = None) -> None:
    """Finish a managed LLM span handle."""
    if handle is None:
        return
    handle.close(exc_info=exc_info)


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
        role_value = role.value if hasattr(role, "value") else str(role)
        if role_value != "system":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            system_messages.append(content.strip())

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
    input_data: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        role_value = role.value if hasattr(role, "value") else str(role)
        entry: dict[str, Any] = {"role": role_value}

        content = message.get("content")
        if content is not None:
            entry["content"] = content

        reasoning_content = message.get("reasoning_content")
        if isinstance(reasoning_content, str) and reasoning_content.strip():
            entry["reasoning_content"] = reasoning_content

        if role_value == "assistant":
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                entry["tool_calls"] = [
                    {
                        "name": (
                            (tool_call.get("function") or {}).get("name") if isinstance(tool_call, dict) else None
                        ),
                        "arguments": (
                            (tool_call.get("function") or {}).get("arguments") if isinstance(tool_call, dict) else None
                        ),
                        "tool_id": (tool_call.get("id") if isinstance(tool_call, dict) else None),
                        "type": (tool_call.get("type") if isinstance(tool_call, dict) else None),
                    }
                    for tool_call in tool_calls
                    if isinstance(tool_call, dict)
                ]
        elif role_value == "tool":
            tool_call_id = message.get("tool_call_id")
            if isinstance(tool_call_id, str) and tool_call_id.strip():
                entry["tool_results"] = [
                    {
                        "result": content if content is not None else "",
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
    output: list[dict[str, Any]] = []

    if content is not None or tool_calls:
        entry: dict[str, Any] = {
            "role": "assistant",
            "content": content or "",
        }
        if tool_calls:
            entry["tool_calls"] = [
                {
                    "name": ((tool_call.get("function") or {}).get("name") if isinstance(tool_call, dict) else None),
                    "arguments": (
                        (tool_call.get("function") or {}).get("arguments") if isinstance(tool_call, dict) else None
                    ),
                    "tool_id": (tool_call.get("id") if isinstance(tool_call, dict) else None),
                    "type": (tool_call.get("type") if isinstance(tool_call, dict) else None),
                }
                for tool_call in tool_calls
                if isinstance(tool_call, dict)
            ]
        output.append(entry)

    if reasoning_summary:
        output.append(
            {
                "role": "assistant",
                "content": reasoning_summary,
                "metadata": {"content_type": "reasoning"},
            }
        )

    return output


def build_metrics(
    *,
    input_tokens: int,
    output_tokens: int,
    total_cost: float | None,
    input_cost: float | None = None,
    output_cost: float | None = None,
    time_to_first_token: float | None = None,
) -> dict[str, float]:
    """Build a compact metrics payload for Datadog LLMObs annotations."""
    metrics: dict[str, float] = {
        "input_tokens": float(input_tokens),
        "output_tokens": float(output_tokens),
        "total_tokens": float(input_tokens + output_tokens),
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
