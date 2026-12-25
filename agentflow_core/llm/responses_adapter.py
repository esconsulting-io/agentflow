# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""Translate Responses API events and terminal metadata into chat completion channels."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from agentflow_core.llm.billing.provider_receipts import (
    openrouter_generation_id,
    openrouter_request_id,
)
from agentflow_core.llm.billing.provider_usage_pricing import (
    provider_cost_receipt_or_none,
    response_service_tier,
)
from agentflow_core.llm.billing.provider_usage_recording import (
    redacted_provider_usage,
    response_identity_metadata,
)
from agentflow_core.llm.llm_clock import llm_clock
from agentflow_core.llm.model_dispatch import (
    _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
    ResponseMetadata,
    _set_diagnostic_fields,
)
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.provider_stream import _ResponsesEventHeartbeat
from agentflow_core.llm.providers.errors import LLMProtocolError
from agentflow_core.llm.providers.responses import ResponsesFunctionItem
from agentflow_core.llm.stream_protocol import (
    _RESPONSES_COMPLETED,
    _RESPONSES_FAILURE_EVENT_TYPES,
    _RESPONSES_FUNCTION_CALL_ARGUMENTS_DELTA,
    _RESPONSES_FUNCTION_CALL_ARGUMENTS_DONE,
    _RESPONSES_FUNCTION_ITEM_TYPE,
    _RESPONSES_IGNORED_EVENT_TYPES,
    _RESPONSES_INCOMPLETE,
    _RESPONSES_OUTPUT_ITEM_ADDED,
    _RESPONSES_OUTPUT_TEXT_DELTA,
    _RESPONSES_REASONING_DELTA_TYPES,
    _RESPONSES_REFUSAL_DELTA,
    _RESPONSES_TEXT_ITEM_TYPE,
    ResponsesPreOutputEOFError,
    _event_diagnostic,
    _event_type_value,
    _PublicTextProtocolGate,
    _responses_item_dict,
    _responses_output_index,
    _responses_provider_failure_fields,
    _responses_string_attr,
)
from agentflow_core.llm.usage_helpers import (
    extract_cache_tokens,
    extract_reasoning_tokens,
    usage_field,
    usage_int,
)
from agentflow_core.security.redaction import redact_text


class ResponsesAdapterMixin:
    """Convert provider events into the chunks consumed by the shared stream reader."""

    @staticmethod
    def _uses_responses_transport(model: str) -> bool:
        """Whether the catalog routes ``model``'s agent turns through the Responses API.

        A model the catalog does not describe (a tenant's own BYO route) uses
        Chat Completions, the transport every LiteLLM provider adapter serves.
        """
        spec = get_model_spec(model)
        return spec is not None and spec.transport == "responses"

    @staticmethod
    def _make_stream_chunk(
        content=None,
        tool_calls=None,
        reasoning_content=None,
        finish_reason=None,
        **extra_delta_fields,
    ):
        """Build a chat-completion-compatible streaming chunk."""
        delta = SimpleNamespace(
            content=content,
            tool_calls=tool_calls,
            reasoning_content=reasoning_content,
            **extra_delta_fields,
        )
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])

    @staticmethod
    def _encrypted_reasoning_items(output_items: list) -> list[dict[str, Any]]:
        """Extract replayable encrypted reasoning items from response output.

        Only present when the request included ``reasoning.encrypted_content``
        or the model returns it unasked (xAI ``grok-4.7``). Each entry records ``next_call_id`` — the ``call_id`` of the
        first function_call item following the reasoning item in the output —
        so the replay path can restore the original adjacency. The Responses
        API rejects a replayed reasoning item that is not immediately followed
        by its original next item ("provided without its required following
        item"); ``next_call_id=None`` means the next item was the assistant
        message.
        """
        captured: list[dict[str, Any]] = []
        for index, item in enumerate(output_items):
            if getattr(item, "type", "") != "reasoning":
                continue
            item_id = getattr(item, "id", None)
            encrypted_content = getattr(item, "encrypted_content", None)
            if not isinstance(item_id, str) or not item_id or not isinstance(encrypted_content, str):
                continue
            next_call_id: str | None = None
            for following in output_items[index + 1 :]:
                following_type = getattr(following, "type", "")
                if following_type == "reasoning":
                    continue
                if following_type == _RESPONSES_FUNCTION_ITEM_TYPE:
                    raw_call_id = getattr(following, "call_id", None)
                    next_call_id = raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None
                break
            summary: list[dict[str, Any]] = []
            for summary_part in getattr(item, "summary", None) or []:
                text = getattr(summary_part, "text", None)
                if isinstance(summary_part, dict):
                    text = summary_part.get("text")
                if isinstance(text, str):
                    summary.append({"type": "summary_text", "text": text})
            captured.append(
                {
                    "id": item_id,
                    "encrypted_content": encrypted_content,
                    "summary": summary,
                    "next_call_id": next_call_id,
                }
            )
        return captured

    def _capture_responses_terminal_metadata(
        self,
        response: Any,
        response_metadata: ResponseMetadata,
        *,
        model: str,
    ) -> None:
        response_metadata["response_id"] = usage_field(response, "id")
        response_metadata.setdefault("_provider_response_metadata", {}).update(response_identity_metadata(response))
        generation_id = openrouter_generation_id(response)
        if generation_id is not None:
            response_metadata["_provider_generation_id"] = generation_id
        request_id = openrouter_request_id(response)
        if request_id is not None:
            response_metadata["_provider_request_id"] = request_id
        service_tier = response_service_tier(response, None)
        if service_tier is not None:
            response_metadata["service_tier"] = service_tier
        raw_output = usage_field(response, "output")
        output = [] if raw_output is None else raw_output
        if not isinstance(output, list):
            raise LLMProtocolError("Responses API output must be a list")
        output_types = [usage_field(item, "type") for item in output]
        response_metadata["_responses_terminal"] = {
            "output_item_count": len(output_types),
            "message_item_count": sum(1 for item_type in output_types if item_type == _RESPONSES_TEXT_ITEM_TYPE),
            "function_call_item_count": sum(
                1 for item_type in output_types if item_type == _RESPONSES_FUNCTION_ITEM_TYPE
            ),
            "reasoning_item_count": sum(1 for item_type in output_types if item_type == "reasoning"),
        }
        self._extract_reasoning_from_output(output, response_metadata)
        reasoning_items = self._encrypted_reasoning_items(output)
        usage = usage_field(response, "usage")
        if reasoning_items:
            if not usage:
                raise LLMProtocolError("Responses API returned encrypted reasoning without usage")
            # A replayed item is billed at the reasoning tokens that produced
            # it, not at its ciphertext length; the context counter prices it so.
            response_metadata["reasoning_items"] = {
                "items": reasoning_items,
                "reasoning_tokens": extract_reasoning_tokens(usage),
            }
        # Surface provider-reported usage so _wrap_stream_with_metrics can use
        # it instead of manually counting tokens. Cache counters come from the
        # same payload: Anthropic exposes flat cache_{read,creation}_input_tokens
        # fields, and OpenAI nests cached_tokens under a details sub-object. See
        # extract_cache_tokens for the normalised reader.
        usage = usage_field(response, "usage")
        if usage:
            receipt = provider_cost_receipt_or_none(
                requested_model_name=model,
                result=response,
                usage=usage,
            )
            if receipt is not None:
                response_metadata["_provider_cost_receipt"] = receipt
            provider_usage = redacted_provider_usage(usage)
            cache_usage = extract_cache_tokens(usage)
            cache_read = cache_usage.cache_read_tokens
            cache_create = cache_usage.cache_creation_tokens
            input_tokens = usage_int(usage, "input_tokens", "prompt_tokens")
            output_tokens = usage_int(usage, "output_tokens", "completion_tokens")
            response_metadata["_usage"] = {  # type: ignore[misc]
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read,
                "cache_creation_tokens": cache_create,
                "cache_write_5m_tokens": cache_usage.cache_write_5m_tokens,
                "cache_write_1h_tokens": cache_usage.cache_write_1h_tokens,
                "cache_write_ttl_breakdown_present": cache_usage.ttl_breakdown_present,
                "reasoning_tokens": extract_reasoning_tokens(usage),
                "service_tier": service_tier,
            }
            if provider_usage is not None:
                response_metadata["_usage"]["provider_usage"] = provider_usage  # type: ignore[index]

    async def _adapt_responses_stream(
        self,
        stream,
        response_metadata: ResponseMetadata,
        *,
        expected_tool_names: set[str] | None = None,
        model: str = "unknown",
        responses_event_heartbeat: _ResponsesEventHeartbeat | None = None,
        allow_pre_output_eof_retry: bool = False,
    ):
        """
        Normalize Responses API streaming events to chat-completion-compatible chunks.

        Handles the supported native Responses providers (OpenAI and xAI).
        Other model families route through the chat adapter before this boundary.

        Populates *response_metadata* with response_id and reasoning_summary
        as the stream is consumed. Marks *responses_event_heartbeat* on every raw event —
        including ones that yield no adapted chunk — so the idle-timeout
        logic in ``_await_stream_chunk`` measures Responses-event heartbeat rather
        than adapter output.
        """
        adapter = _ResponseEvents(
            service=self,
            response_metadata=response_metadata,
            expected_tool_names=expected_tool_names,
            model=model,
            responses_event_heartbeat=responses_event_heartbeat,
            allow_pre_output_eof_retry=allow_pre_output_eof_retry,
        )
        adapter.initialize()
        from agentflow_core.llm.providers.litellm_transport import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: a Responses stream exists only after LiteLLM sent the request
            responses_events,
        )

        async for event in responses_events(stream):
            et = adapter.observe(event)

            # --- Text deltas ---
            if et == _RESPONSES_OUTPUT_TEXT_DELTA:
                # Emit provider text verbatim. Multiple content parts within
                # one message are contiguous prose — the Responses API does
                # not delimit them, and any fabricated separator here is read
                # downstream as literal model output, corrupting the persisted
                # content buffer and artifact/JSON parsing in Agent.chat().
                idx = _responses_output_index(event)
                output_item_type = adapter.output_item_types_by_index.get(idx)
                if output_item_type is not None and output_item_type != _RESPONSES_TEXT_ITEM_TYPE:
                    raise LLMProtocolError(
                        "Responses stream emitted public text delta for non-message output item "
                        f"(event_type={et!r}, output_index={idx}, item_type={output_item_type!r}, "
                        f"event={_event_diagnostic(event)})"
                    )
                delta = _responses_string_attr(event, "delta", "text delta")
                released_delta = adapter.public_text_gate.push(delta, event=event)
                if released_delta:
                    adapter.public_text_chunk_count += 1
                    yield self._make_stream_chunk(content=released_delta)

            # --- Reasoning summary deltas ---
            elif et in _RESPONSES_REASONING_DELTA_TYPES:
                delta = _responses_string_attr(event, "delta", "reasoning delta")
                adapter.reasoning_chunk_count += 1
                yield self._make_stream_chunk(
                    reasoning_content=delta,
                    reasoning_summary_index=getattr(event, "summary_index", None),
                    reasoning_item_id=getattr(event, "item_id", None),
                )

            elif et == _RESPONSES_REFUSAL_DELTA:
                delta = _responses_string_attr(event, "delta", "refusal delta")
                released_delta = adapter.public_text_gate.push(delta, event=event)
                if released_delta:
                    adapter.public_text_chunk_count += 1
                    yield self._make_stream_chunk(content=released_delta)

            # --- Function-call argument deltas ---
            elif et == _RESPONSES_FUNCTION_CALL_ARGUMENTS_DELTA:
                if tool_delta := adapter.argument_delta(event, et):
                    yield self._make_stream_chunk(tool_calls=[tool_delta])

            # --- New output item (capture tool call name + call_id) ---
            elif et == _RESPONSES_OUTPUT_ITEM_ADDED:
                if (call := adapter.start_item(event, et)) is not None:
                    yield self._make_stream_chunk(tool_calls=[call])

            # --- Function-call arguments done (confirm final input and identity) ---
            elif et == _RESPONSES_FUNCTION_CALL_ARGUMENTS_DONE:
                if tool_delta := adapter.finish_item(event, et):
                    yield self._make_stream_chunk(tool_calls=[tool_delta])

            # --- Response completed (capture metadata) ---
            elif et == _RESPONSES_COMPLETED:
                adapter.record_terminal(event, et)
                break
            elif et == _RESPONSES_INCOMPLETE:
                adapter.record_terminal(event, et)
                flushed_text = adapter.public_text_gate.flush()
                if flushed_text:
                    adapter.public_text_chunk_count += 1
                    yield self._make_stream_chunk(content=flushed_text)
                adapter._record_terminal_trace()
                if adapter.tool_calls_by_index:
                    raise LLMProtocolError("Responses stream ended incomplete with function calls", model=model)
                yield self._make_stream_chunk(finish_reason="length")
                return
            elif et in _RESPONSES_FAILURE_EVENT_TYPES:
                adapter.record_terminal(event, et)
                adapter._record_terminal_trace()
                provider_error_type, provider_error_code = _responses_provider_failure_fields(event)
                raise LLMProtocolError(
                    f"Responses stream ended with provider failure event (event_type={et!r}, "
                    f"event={_event_diagnostic(event)})",
                    provider_error_type=provider_error_type,
                    provider_error_code=provider_error_code,
                    model=model,
                )
            elif et in _RESPONSES_IGNORED_EVENT_TYPES:
                continue
            elif getattr(event, "delta", None) is not None or getattr(event, "item", None) is not None:
                raise LLMProtocolError(
                    f"Unsupported Responses stream event with output payload (event_type={et!r}, "
                    f"event={_event_diagnostic(event)})"
                )

        adapter.check_terminal()

        flushed_text = adapter.public_text_gate.flush()
        if flushed_text:
            adapter.public_text_chunk_count += 1
            yield self._make_stream_chunk(content=flushed_text)

        adapter._record_terminal_trace()

        if adapter.tool_calls_by_index:
            if any(item.call_id is None for item in adapter.tool_calls_by_index.values()):
                raise LLMProtocolError("Responses stream ended without identifying a function call")
            yield self._make_stream_chunk(finish_reason="tool_calls")

    @staticmethod
    def _extract_reasoning_from_output(
        output_items: list,
        response_metadata: ResponseMetadata,
    ) -> None:
        """Extract reasoning summary from response output items.

        OpenAI/xAI Responses API ships reasoning as ``summary[].text``. The
        LiteLLM bridge can surface the same summary as ``content[].text``.

        Reasoning items may be present with an empty ``summary`` when the
        provider produced hidden reasoning but no public summary text. Treat
        those like the no-reasoning-summary case: leave ``response_metadata``
        unchanged instead of aborting the user-visible stream.
        """

        for output_item in output_items:
            if getattr(output_item, "type", "") != "reasoning":
                continue
            supported_shape_seen = False
            summary_list = getattr(output_item, "summary", None) or []
            content_list = []
            texts: list[str] = []
            for summary in summary_list:
                if hasattr(summary, "text"):
                    supported_shape_seen = True
                    if summary.text:
                        texts.append(summary.text)
            if not texts:
                content_list = getattr(output_item, "content", None) or []
                for content in content_list:
                    if getattr(content, "type", "") == "output_text" and hasattr(content, "text"):
                        supported_shape_seen = True
                        if content.text:
                            texts.append(content.text)
            if not texts:
                if (summary_list or content_list) and not supported_shape_seen:
                    raise ValueError(
                        "Reasoning output item missing supported summary/content text — provider shape regression"
                    )
                continue
            response_metadata["reasoning_summary"] = "\n".join(texts)
            return


@dataclass(eq=False, repr=False)
class _ResponseEvents:
    """Track output item identity and terminal evidence for a Responses stream."""

    service: ResponsesAdapterMixin
    response_metadata: ResponseMetadata
    expected_tool_names: set[str] | None
    model: str
    responses_event_heartbeat: _ResponsesEventHeartbeat | None
    allow_pre_output_eof_retry: bool

    def initialize(self) -> None:
        self.tool_calls_by_index: dict[int, ResponsesFunctionItem] = {}
        self.output_item_types_by_index: dict[int, str] = {}
        enabled_tool_names = self.expected_tool_names or set()
        self.public_text_gate = _PublicTextProtocolGate(
            enabled_tool_names=enabled_tool_names,
            model=self.model,
            operation="responses_api",
        )
        self.saw_terminal_event = False
        self.terminal_event_type: str | None = None
        self.public_text_chunk_count = 0
        self.reasoning_chunk_count = 0
        self.raw_event_count = 0
        self.last_event_type: str | None = None
        self.observed_response_id: str | None = None
        self.observed_response_status: str | None = None
        # Includes downstream backpressure; provider opening has its own span.
        self.stream_started_at = llm_clock().perf_counter()

    def observe(self, event):
        self.raw_event_count += 1
        et = _event_type_value(event)
        self.last_event_type = et
        response = usage_field(event, "response")
        if response is not None:
            response_id = usage_field(response, "id")
            if isinstance(response_id, str):
                self.observed_response_id = redact_text(response_id, max_chars=512)
            response_status = usage_field(response, "status")
            if isinstance(response_status, str):
                self.observed_response_status = redact_text(response_status, max_chars=128)
            self.response_metadata.setdefault("_provider_response_metadata", {}).update(
                response_identity_metadata(response)
            )
        if self.responses_event_heartbeat is not None:
            self.responses_event_heartbeat.mark_event_seen(et)
        return et

    def record_terminal(self, event, et) -> None:
        self.saw_terminal_event = True
        self.terminal_event_type = et
        resp = getattr(event, "response", None)
        if resp:
            self.service._capture_responses_terminal_metadata(resp, self.response_metadata, model=self.model)

    def argument_delta(self, event, et):
        idx = _responses_output_index(event)
        output_item_type = self.output_item_types_by_index.get(idx)
        if output_item_type is not None and output_item_type != _RESPONSES_FUNCTION_ITEM_TYPE:
            raise LLMProtocolError(
                "Responses stream emitted function-call arguments for non-function output item "
                f"(event_type={et!r}, output_index={idx}, item_type={output_item_type!r}, "
                f"event={_event_diagnostic(event)})"
            )
        delta = _responses_string_attr(event, "delta", "function-call argument delta")
        if idx not in self.tool_calls_by_index:
            self.tool_calls_by_index[idx] = ResponsesFunctionItem(idx)
        self.tool_calls_by_index[idx].bind_item(usage_field(event, "item_id"))
        return self.tool_calls_by_index[idx].append(delta)

    def start_item(self, event, et):
        item_dict = _responses_item_dict(event)
        idx = _responses_output_index(event)
        if item_dict is None:
            raise LLMProtocolError(
                f"Responses stream output_item.added must carry an object item "
                f"(event_type={et!r}, output_index={idx}, event={_event_diagnostic(event)})"
            )
        item_type = item_dict.get("type")
        if not isinstance(item_type, str) or not item_type:
            raise LLMProtocolError(
                f"Responses stream output_item.added must carry string item.type "
                f"(event_type={et!r}, output_index={idx}, event={_event_diagnostic(event)})"
            )
        self.output_item_types_by_index[idx] = item_type
        if item_type == _RESPONSES_FUNCTION_ITEM_TYPE:
            if idx not in self.tool_calls_by_index:
                self.tool_calls_by_index[idx] = ResponsesFunctionItem(idx)
            call = self.tool_calls_by_index[idx].start(item_dict)
            if any(
                other_index != idx and other.call_id == call.id
                for other_index, other in self.tool_calls_by_index.items()
            ):
                raise LLMProtocolError("Responses stream reused a function call ID across output indices")
            return call

    def finish_item(self, event, et):
        idx = _responses_output_index(event)
        output_item_type = self.output_item_types_by_index.get(idx)
        if output_item_type is not None and output_item_type != _RESPONSES_FUNCTION_ITEM_TYPE:
            raise LLMProtocolError(
                "Responses stream finalized function-call arguments for non-function output item "
                f"(event_type={et!r}, output_index={idx}, item_type={output_item_type!r}, "
                f"event={_event_diagnostic(event)})"
            )
        arguments = _responses_string_attr(event, "arguments", "function-call arguments.done")
        if idx not in self.tool_calls_by_index:
            self.tool_calls_by_index[idx] = ResponsesFunctionItem(idx)
        self.tool_calls_by_index[idx].bind_item(usage_field(event, "item_id"))
        return self.tool_calls_by_index[idx].finish(arguments, name=usage_field(event, "name"))

    def check_terminal(self) -> None:
        if not self.saw_terminal_event:
            self._record_terminal_trace()
            if (
                self.allow_pre_output_eof_retry
                and self.public_text_chunk_count == 0
                and self.reasoning_chunk_count == 0
                and not any(item.call_id for item in self.tool_calls_by_index.values())
            ):
                raise ResponsesPreOutputEOFError(
                    "Responses stream ended without a terminal event",
                    model=self.model,
                    provider_accepted=self.raw_event_count > 0,
                )
            raise LLMProtocolError("Responses stream ended without a terminal event")

    def _record_terminal_trace(self) -> None:
        terminal_shape = self.response_metadata.get("_responses_terminal") or {}
        terminal_reasoning_items = int(terminal_shape.get("reasoning_item_count") or 0)
        terminal_message_items = int(terminal_shape.get("message_item_count") or 0)
        terminal_function_items = int(terminal_shape.get("function_call_item_count") or 0)
        visible_output_empty = self.public_text_chunk_count == 0 and not self.tool_calls_by_index
        reasoning_only_output = visible_output_empty and (
            self.reasoning_chunk_count > 0
            or bool(self.response_metadata.get("reasoning_summary"))
            or terminal_reasoning_items > 0
        )
        _set_diagnostic_fields(
            self.response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            responses_terminal_event=self.terminal_event_type,
            responses_event_count=self.raw_event_count,
            responses_last_event_type=redact_text(self.last_event_type, max_chars=128)
            if self.last_event_type
            else None,
            responses_observed_response_id=self.observed_response_id,
            responses_observed_status=self.observed_response_status,
            responses_adapter_elapsed_ms=round((llm_clock().perf_counter() - self.stream_started_at) * 1000, 1),
            responses_visible_output_empty=visible_output_empty,
            responses_reasoning_only_output=reasoning_only_output,
            responses_public_text_chunk_count=self.public_text_chunk_count,
            responses_reasoning_chunk_count=self.reasoning_chunk_count,
            responses_tool_call_count=len(self.tool_calls_by_index),
            responses_terminal_message_item_count=terminal_message_items,
            responses_terminal_function_item_count=terminal_function_items,
            responses_terminal_reasoning_item_count=terminal_reasoning_items,
        )
