# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""Manage stream admission, retries, usage accounting and completion metrics."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import random
from types import SimpleNamespace
from typing import Any

from agentflow_core.budget import provider_dispatch_attempt as dispatch_attempts
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.cancellation import OperationCancelled, await_with_cancellation
import agentflow_core.config.settings as config
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.llm._prompt_cache import (
    _emit_anthropic_cache_metric,
    _supports_anthropic_prompt_cache,
)
from agentflow_core.llm.billing import (
    provider_usage_pricing,
    usage_recording,
)
from agentflow_core.llm.billing.errors import StreamTokenCountingError
from agentflow_core.llm.billing.pricing import get_pricing_version
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_receipts import (
    ProviderCostReceipt,
    openrouter_generation_id,
    openrouter_request_id,
)
from agentflow_core.llm.billing.provider_usage_pricing import (
    charge_rate_card_id,
    provider_cost_receipt_or_none,
    read_provider_service_tier,
    sum_costs,
)
from agentflow_core.llm.billing.provider_usage_recording import (
    provider_usage_metadata,
    response_identity_metadata,
)
from agentflow_core.llm.billing.usage_recording import (
    CostAmount,
    _decimal_cost,
)
from agentflow_core.llm.capacity import ProviderCapacity
from agentflow_core.llm.llm_clock import llm_clock
from agentflow_core.llm.model_dispatch import (
    _OMITTED_REASONING_FIELDS,
    _PREPARE_MODEL_STREAM_DIAGNOSTIC,
    _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
    ResponseMetadata,
    _diagnostic_span,
    _finish_diagnostic_span,
    _reasoning_span_tags,
    _record_dispatched_charge_unknown,
    _resolve_request_timeout,
    _serialize_tool_call,
    _set_diagnostic_fields,
    _start_diagnostic_span,
)
from agentflow_core.llm.model_registry import (
    get_canonical_model_id,
    get_model_context_window,
    get_model_provider,
)
from agentflow_core.llm.provider_request_ledger import NonStreamUsage
from agentflow_core.llm.provider_stream import (
    StreamIdleTimeout,
    _await_stream_chunk,
    _close_async_resource,
    _count_stream_fallback_tokens,
    _emit_llm_histograms_async,
    _join_completion_text,
    _LLMSlotStream,
    _ResponsesEventHeartbeat,
    _stream_chunk_has_terminal_provider_evidence,
    _StreamSlotHandle,
)
from agentflow_core.llm.providers.errors import interactive_retryable_errors
from agentflow_core.llm.responses_adapter import ResponsesAdapterMixin
from agentflow_core.llm.retry_manager import log_provider_retry_exhausted, provider_retry_after_seconds
from agentflow_core.llm.stream_protocol import (
    _chunk_has_model_payload,
    _chunk_has_visible_content,
    _PublicTextProtocolGate,
    _redact_provider_diagnostic,
    _should_split_thinking_tags_from_public_text,
    _ThinkingTagSplitter,
)
from agentflow_core.llm.usage_helpers import (
    TokenUsage,
    usage_field,
)
from agentflow_core.observability import llmobs, runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llmobs import LLMObsSpanHandle
from agentflow_core.observability.usage_context import llm_metrics_context
from agentflow_core.usage_contracts.execution_charges import ExecutionCharge
from agentflow_core.utils.async_tasks import await_cancellation_safe, fire_and_forget

logger = get_logger()


@dataclass(frozen=True)
class _StreamAccountingResult:
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    total_cost: Decimal | None
    input_cost: Decimal | None
    output_cost: Decimal | None


class StreamAccountingMixin(ResponsesAdapterMixin):
    """Stream a provider result and settle usage when consumption ends."""

    _provider_capacity: ProviderCapacity
    request_timeout: int

    @contextlib.asynccontextmanager
    async def _llm_stream_slot(
        self,
        tenant_id: str | None,
        *,
        response_metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[_StreamSlotHandle]:
        """Time admission and transfer its permits to the provider stream until it closes."""
        async with contextlib.AsyncExitStack() as admission:
            with _diagnostic_span(
                response_metadata, _PREPARE_MODEL_STREAM_DIAGNOSTIC, "llm_semaphore_wait", "LLM semaphore wait"
            ):
                permits = await admission.enter_async_context(self._provider_capacity.slot(tenant_id))
            handle = _StreamSlotHandle(permits)
            try:
                yield handle
            except BaseException:
                if handle.slot_stream is not None:
                    await handle.slot_stream.aclose()
                raise

    async def _open_stream_with_retry(
        self,
        open_fn: Callable[[], Awaitable[Any]],
        *,
        response_metadata: dict[str, Any] | None = None,
        retry: bool = True,
    ) -> Any:
        """Open a provider stream, retrying idempotent transient open failures.

        This is the only retry owner for interactive model calls: litellm's own
        retries are disabled (``num_retries=0``) and the agent turn loop does not
        reopen a failed stream. ``open_fn`` performs exactly one open attempt:
        it acquires a slot via ``_llm_stream_slot``, opens the provider stream,
        wraps it, and returns the managed stream. Only the open is retried, never
        a partially consumed stream.

        - A failed attempt has already released its slot when its exception
          leaves ``open_fn``, so the slot is never held across a backoff sleep.
        - The wait before the next attempt is the provider's ``Retry-After``
          when it sent one, otherwise a jittered exponential backoff drawn
          uniformly between ``LLM_STREAM_RETRY_BASE_DELAY`` and
          ``base x LLM_STREAM_RETRY_BACKOFF_FACTOR ** (attempt + 1)``, capped at
          ``LLM_STREAM_RETRY_MAX_DELAY``.
        - Retrying stops after ``LLM_STREAM_RETRY_MAX_ATTEMPTS`` opens, or as
          soon as the next wait would end past ``LLM_STREAM_RETRY_MAX_TOTAL``
          seconds from the first open. A rate limit whose ``Retry-After`` cannot
          fit in that budget therefore fails on its first attempt.
        - The final transient failure is logged once at WARN without the
          provider's message text, then re-raised with its typed identity.
          Non-transient errors (context window, auth, budget) propagate
          immediately without retry.
        """
        attempts = 0
        jitter_ceiling = min(
            config.LLM_STREAM_RETRY_MAX_DELAY,
            config.LLM_STREAM_RETRY_BASE_DELAY * config.LLM_STREAM_RETRY_BACKOFF_FACTOR,
        )
        backoff_seconds = 0.0
        started = llm_clock().perf_counter()
        try:
            if not retry:
                attempts = 1
                return await open_fn()
            while True:
                attempts += 1
                try:
                    return await open_fn()
                except interactive_retryable_errors() as exc:
                    retry_after_seconds = provider_retry_after_seconds(exc)
                    jitter_ceiling = min(
                        config.LLM_STREAM_RETRY_MAX_DELAY,
                        jitter_ceiling * config.LLM_STREAM_RETRY_BACKOFF_FACTOR,
                    )
                    wait_seconds = (
                        retry_after_seconds
                        if retry_after_seconds is not None
                        else random.uniform(  # noqa: S311 — backoff jitter, not security
                            config.LLM_STREAM_RETRY_BASE_DELAY,
                            jitter_ceiling,
                        )
                    )
                    elapsed_seconds = llm_clock().perf_counter() - started
                    attempts_exhausted = attempts >= config.LLM_STREAM_RETRY_MAX_ATTEMPTS
                    if not attempts_exhausted and elapsed_seconds + wait_seconds < config.LLM_STREAM_RETRY_MAX_TOTAL:
                        await llm_clock().sleep(wait_seconds)
                        backoff_seconds += wait_seconds
                        elapsed_seconds = llm_clock().perf_counter() - started
                        if elapsed_seconds < config.LLM_STREAM_RETRY_MAX_TOTAL:
                            continue
                    log_provider_retry_exhausted(
                        exc,
                        owner="service",
                        attempts=attempts,
                        elapsed_seconds=elapsed_seconds,
                        stop_reason="max_attempts" if attempts_exhausted else "retry_budget",
                    )
                    raise
        finally:
            _set_diagnostic_fields(
                response_metadata,
                _PREPARE_MODEL_STREAM_DIAGNOSTIC,
                retry_attempt_count=attempts,
                retry_backoff_ms=int(backoff_seconds * 1000),
            )

    async def _extract_stream_usage_tokens(
        self,
        *,
        response_metadata: dict[str, Any],
        last_chunk_usage: Any,
        messages: list[dict],
        collected_content: list[str],
        collected_reasoning: list[str],
        tool_call_slots: dict[int | str, dict[str, Any]],
        model: str,
        completed: bool,
        tenant_id: str | None,
    ) -> TokenUsage:
        provider_usage = response_metadata.get("_usage")
        if provider_usage:
            return TokenUsage(
                input_tokens=provider_usage["input_tokens"],
                output_tokens=provider_usage["output_tokens"],
                cache_read_tokens=provider_usage["cache_read_tokens"],
                cache_creation_tokens=provider_usage["cache_creation_tokens"],
                cache_write_5m_tokens=provider_usage.get("cache_write_5m_tokens", 0),
                cache_write_1h_tokens=provider_usage.get("cache_write_1h_tokens", 0),
                cache_write_ttl_breakdown_present=provider_usage.get("cache_write_ttl_breakdown_present", False),
                reasoning_tokens=provider_usage["reasoning_tokens"],
                provider_reported=True,
            )
        if last_chunk_usage:
            return TokenUsage.from_provider(last_chunk_usage)
        if not messages:
            return TokenUsage(0, 0, 0, 0, 0, 0, False, 0, False)

        output_text = _join_completion_text(collected_content, collected_reasoning, tool_call_slots)
        try:
            input_tokens, output_tokens = await asyncio.to_thread(
                _count_stream_fallback_tokens,
                model=model,
                messages=messages,
                output_text=output_text,
            )
        except (ConnectionError, TimeoutError, ValueError, RuntimeError) as e:
            logger.error(
                "Fallback token counting failed on streaming turn",
                event="llm.stream.fallback_token_counting_failed",
                data={"model": model, "tenant_id": tenant_id, "error": str(e)},
            )
            if completed:
                raise StreamTokenCountingError(model) from e
            return TokenUsage(0, 0, 0, 0, 0, 0, False, 0, False)
        return TokenUsage(input_tokens, output_tokens, 0, 0, 0, 0, False, 0, False)

    async def _record_stream_usage_accounting(
        self,
        *,
        response_metadata: dict[str, Any],
        last_chunk_usage: Any,
        messages: list[dict],
        collected_content: list[str],
        collected_reasoning: list[str],
        tool_call_slots: dict[int | str, dict[str, Any]],
        model: str,
        observed_model: str,
        context: Any,
        reasoning_fields: Mapping[str, Any],
        requested_service_tier: str | None,
        provider_reported_service_tier: str | None,
        llmobs_operation: str,
        tenant_id: str | None,
        completed: bool,
        stream_error_type: str | None,
        stream_start: float,
        first_token_time: float | None,
        usage_event_key: str | None = None,
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
        charge_plan: ProviderChargePlan | None = None,
        requested_model: str | None = None,
        parent_span_id: int | None = None,
        provider_charge_final: bool = False,
    ) -> _StreamAccountingResult:
        return await _StreamUsage(
            service=self,
            response_metadata=response_metadata,
            last_chunk_usage=last_chunk_usage,
            messages=messages,
            collected_content=collected_content,
            collected_reasoning=collected_reasoning,
            tool_call_slots=tool_call_slots,
            model=model,
            observed_model=observed_model,
            context=context,
            reasoning_fields=reasoning_fields,
            requested_service_tier=requested_service_tier,
            provider_reported_service_tier=provider_reported_service_tier,
            llmobs_operation=llmobs_operation,
            tenant_id=tenant_id,
            completed=completed,
            stream_error_type=stream_error_type,
            stream_start=stream_start,
            first_token_time=first_token_time,
            usage_event_key=usage_event_key,
            provider_dispatch_attempt=provider_dispatch_attempt,
            charge_plan=charge_plan,
            requested_model=requested_model,
            parent_span_id=parent_span_id,
            provider_charge_final=provider_charge_final,
        ).execute()

    def _finalize_stream_llmobs(
        self,
        *,
        response_metadata: dict[str, Any],
        completed: bool,
        llmobs_span: LLMObsSpanHandle | None,
        llmobs_input_data: list[dict[str, Any]] | None,
        llmobs_model_provider: str | None,
        llmobs_operation: str,
        llmobs_reasoning_summary: str | None,
        collected_content: list[str],
        collected_reasoning: list[str],
        tool_call_slots: dict[int | str, dict[str, Any]],
        model: str,
        stream: bool,
        first_token_time: float | None,
        stream_start: float,
        accounting: _StreamAccountingResult,
        reasoning_fields: Mapping[str, Any],
    ) -> None:
        if llmobs_span is None:
            return

        try:
            if completed:
                output_text = "".join(collected_content) if collected_content else None
                reasoning_text = (
                    llmobs_reasoning_summary
                    or response_metadata.get("reasoning_summary")
                    or "".join(collected_reasoning)
                    or None
                )
                for slot in tool_call_slots.values():
                    slot["function"]["arguments"] = "".join(slot.pop("_argument_parts", []))
                collected_tool_calls = [_serialize_tool_call(tc) for tc in tool_call_slots.values()]
                llmobs.annotate_llmobs_span(
                    span=llmobs_span.span,
                    input_data=llmobs_input_data,
                    output_data=llmobs.build_output_data(
                        content=output_text,
                        reasoning_summary=reasoning_text,
                        tool_calls=collected_tool_calls or None,
                    ),
                    metadata={
                        "model_name": model,
                        "model_provider": llmobs_model_provider,
                        "operation": llmobs_operation,
                        **reasoning_fields,
                    },
                    metrics=llmobs.build_metrics(
                        input_tokens=accounting.input_tokens,
                        output_tokens=accounting.output_tokens,
                        reasoning_tokens=int(accounting.reasoning_tokens or 0),
                        total_cost=accounting.total_cost,
                        input_cost=accounting.input_cost,
                        output_cost=accounting.output_cost,
                        time_to_first_token=(first_token_time - stream_start if first_token_time is not None else None),
                    ),
                    tags={
                        "llm.model": model,
                        "llm.stream": str(stream),
                        "llm.operation": llmobs_operation,
                        **_reasoning_span_tags(reasoning_fields),
                    },
                )
        finally:
            llmobs.finish_llm_span(llmobs_span)

    def _finalize_stream_observability(
        self,
        *,
        response_metadata: dict[str, Any],
        completed: bool,
        llmobs_span: LLMObsSpanHandle | None,
        llmobs_input_data: list[dict[str, Any]] | None,
        llmobs_model_provider: str | None,
        llmobs_operation: str,
        llmobs_reasoning_summary: str | None,
        collected_content: list[str],
        collected_reasoning: list[str],
        tool_call_slots: dict[int | str, dict[str, Any]],
        model: str,
        stream: bool,
        first_token_time: float | None,
        stream_start: float,
        accounting: _StreamAccountingResult,
        reasoning_fields: Mapping[str, Any],
        provider_chunk_count: int,
        emitted_chunk_count: int,
        adapter_processing_seconds: float,
        stream_consumption_start: float,
    ) -> None:
        try:
            self._finalize_stream_llmobs(
                response_metadata=response_metadata,
                completed=completed,
                llmobs_span=llmobs_span,
                llmobs_input_data=llmobs_input_data,
                llmobs_model_provider=llmobs_model_provider,
                llmobs_operation=llmobs_operation,
                llmobs_reasoning_summary=llmobs_reasoning_summary,
                collected_content=collected_content,
                collected_reasoning=collected_reasoning,
                tool_call_slots=tool_call_slots,
                model=model,
                stream=stream,
                first_token_time=first_token_time,
                stream_start=stream_start,
                accounting=accounting,
                reasoning_fields=reasoning_fields,
            )
            _set_diagnostic_fields(
                response_metadata,
                _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                provider_chunk_count=provider_chunk_count,
                emitted_chunk_count=emitted_chunk_count,
                output_chunk_count=emitted_chunk_count,
                input_tokens=int(accounting.input_tokens or 0),
                output_tokens=int(accounting.output_tokens or 0),
                reasoning_tokens=int(accounting.reasoning_tokens or 0),
                total_tokens=int((accounting.input_tokens or 0) + (accounting.output_tokens or 0)),
                total_cost=float(accounting.total_cost or 0.0),
                adapter_processing_ms=int(adapter_processing_seconds * 1000),
                stream_consumption_ms=int(max(0.0, llm_clock().perf_counter() - stream_consumption_start) * 1000),
            )
        except Exception as observability_error:  # noqa: BLE001 — telemetry must not mask a completed stream
            logger.warning(
                "Streaming observability finalization failed",
                event="llm.stream.observability_finalization_failed",
                data={
                    "model": model,
                    "operation": llmobs_operation,
                    "error": _redact_provider_diagnostic(observability_error),
                },
                exc_info=True,
            )

    async def _wrap_stream_with_metrics(  # pyright: ignore[reportGeneralTypeIssues]
        self,
        stream_generator,
        messages,
        model,
        context,
        stream: bool,
        request_start=None,
        reasoning_fields: Mapping[str, Any] = _OMITTED_REASONING_FIELDS,
        response_metadata: dict | None = None,
        span: Any | None = None,
        span_cm: Any | None = None,
        llmobs_span: LLMObsSpanHandle | None = None,
        llmobs_input_data: list[dict[str, Any]] | None = None,
        llmobs_model_provider: str | None = None,
        llmobs_reasoning_summary: str | None = None,
        llmobs_operation: str = "responses_api",
        tenant_id: str | None = None,
        service_tier: str | None = None,
        expected_tool_names: set[str] | None = None,
        responses_event_heartbeat: _ResponsesEventHeartbeat | None = None,
        provider_accepted: bool = False,
        usage_event_key: str | None = None,
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
        charge_plan: ProviderChargePlan | None = None,
        requested_model: str | None = None,
        stream_cleanup: _LLMSlotStream | None = None,
    ):
        """Wrap streaming response to calculate metrics after completion.

        Token counts come from the provider's response.completed usage data
        (surfaced via response_metadata["_usage"]) rather than manual counting.
        This avoids blocking the first token on expensive token_counter calls.
        """
        metrics = _StreamMetrics(
            service=self,
            stream_generator=stream_generator,
            messages=messages,
            model=model,
            context=context,
            stream=stream,
            request_start=request_start,
            reasoning_fields=reasoning_fields,
            initial_metadata=response_metadata,
            span=span,
            span_cm=span_cm,
            llmobs_span=llmobs_span,
            llmobs_input_data=llmobs_input_data,
            llmobs_model_provider=llmobs_model_provider,
            llmobs_reasoning_summary=llmobs_reasoning_summary,
            llmobs_operation=llmobs_operation,
            tenant_id=tenant_id,
            service_tier=service_tier,
            expected_tool_names=expected_tool_names,
            responses_event_heartbeat=responses_event_heartbeat,
            provider_accepted=provider_accepted,
            usage_event_key=usage_event_key,
            provider_dispatch_attempt=provider_dispatch_attempt,
            charge_plan=charge_plan,
            requested_model=requested_model,
            stream_cleanup=stream_cleanup,
        )
        metrics.initialize()

        metrics.start_reading()

        try:
            while True:
                chunk_timeout = (
                    config.LLM_STREAM_IDLE_TIMEOUT
                    if metrics.seen_first_chunk
                    else config.LLM_STREAM_FIRST_CHUNK_TIMEOUT
                )
                try:
                    chunk = await metrics.read_chunk(chunk_timeout)
                except StopAsyncIteration:
                    metrics.stream_exhausted = True
                    break
                usage = metrics.observe(chunk)

                suppress_withheld_content_chunk = metrics.process_delta(chunk)

                if (
                    metrics.public_text_gate.has_pending
                    and usage
                    and not (chunk and hasattr(chunk, "choices") and chunk.choices)
                ):
                    flushed_content = metrics.public_text_gate.flush()
                    if flushed_content:
                        metrics.collected_content.append(flushed_content)
                        metrics._record_adapter_processing(metrics.adapter_processing_started)
                        metrics.emitted_chunk_count += 1
                        yield self._make_stream_chunk(content=flushed_content)
                        metrics.adapter_processing_started = llm_clock().perf_counter()

                if suppress_withheld_content_chunk and not usage:
                    metrics._record_adapter_processing(metrics.adapter_processing_started)
                    continue

                metrics._record_adapter_processing(metrics.adapter_processing_started)
                metrics.emitted_chunk_count += 1
                yield chunk

            flushed_content = metrics.public_text_gate.flush()
            if flushed_content:
                metrics.collected_content.append(flushed_content)
                metrics.emitted_chunk_count += 1
                yield self._make_stream_chunk(content=flushed_content)

            if metrics.thinking_tag_splitter.inside_thinking:
                # Everything after the unmatched <thinking> already streamed out
                # as reasoning deltas, so the visible answer ends where the tag
                # opened — surface that instead of failing silently.
                logger.warning(
                    "Bedrock thinking tag never closed before stream end; remainder streamed as reasoning",
                    event="llm.bedrock.thinking_tag_unclosed",
                    data={"model": model, "operation": llmobs_operation},
                )
            trailing_split = metrics.thinking_tag_splitter.flush()
            if trailing_split.public_text:
                released_content = metrics.public_text_gate.push(
                    trailing_split.public_text,
                    event=metrics.last_stream_chunk_for_protocol_gate,
                )
                flushed_content = f"{released_content}{metrics.public_text_gate.flush()}"
                if flushed_content:
                    metrics.collected_content.append(flushed_content)
                    metrics.emitted_chunk_count += 1
                    yield self._make_stream_chunk(content=flushed_content)
            if trailing_split.reasoning_text:
                metrics.collected_reasoning.append(trailing_split.reasoning_text)
                metrics.emitted_chunk_count += 1
                yield self._make_stream_chunk(reasoning_content=trailing_split.reasoning_text)

            metrics.completed = True
        except (OperationCancelled, asyncio.CancelledError) as exc:
            metrics.stream_error_type = type(exc).__name__
            metrics.stream_exception = exc
            raise
        except StreamIdleTimeout as exc:
            # Preserve the typed timeout (don't mask it as a generic
            # RuntimeError) so callers can tell a provider stall apart from
            # other stream failures. Cleanup still runs in ``finally``.
            metrics.stream_error_type = type(exc).__name__
            metrics.stream_exception = exc
            exc.add_note(f"Streaming stalled for model '{model}'")
            raise
        except Exception as stream_error:
            metrics.stream_error_type = type(stream_error).__name__
            metrics.stream_exception = stream_error
            stream_error.add_note(f"Streaming failed for model '{model}'")
            raise
        finally:
            await metrics.finish()

    def _begin_provider_request(
        self,
        model: str,
        *,
        tenant_id: str | None,
        response_metadata: ResponseMetadata | None,
        request_timeout: int | float | None,
    ) -> tuple[float, str | None, ResponseMetadata]:
        """Pre-flight shared by both API styles: timeout, model presence, tenant and the accounting guard."""
        effective_request_timeout = _resolve_request_timeout(self.request_timeout, request_timeout)
        if not model:
            raise ValueError("Model must be specified")
        if tenant_id is None:
            tenant_id = get_tenant_id()
        usage_recording.require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
        if response_metadata is None:
            response_metadata = {}
        return effective_request_timeout, tenant_id, response_metadata

    def _record_nonstream_context_metrics(
        self,
        context: Any | None,
        *,
        model: str,
        requested_model: str,
        usage: NonStreamUsage,
        cost: Any,
        total_cost_usd: Any,
        reasoning_effort: str | None,
        label: str,
    ) -> None:
        metrics_context = llm_metrics_context(context)
        if metrics_context is None:
            return
        self._record_context_metrics(
            metrics_context,
            model=model,
            requested_model=requested_model,
            resolved_model=model,
            served_model=usage.cost_model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
            cost=cost,
            reasoning_effort=reasoning_effort,
            label=label,
            cache_read_tokens=usage.cache_read_tokens,
            cache_creation_tokens=usage.cache_creation_tokens,
            input_cost_usd=_decimal_cost(usage.usage_input_cost),
            output_cost_usd=_decimal_cost(usage.output_cost or 0),
            cached_cost_usd=_decimal_cost(usage.cached_cost),
            cache_write_cost_usd=_decimal_cost(usage.cache_write_cost),
            total_cost_usd=total_cost_usd,
            pricing_basis=usage.pricing_basis,
        )

    def _record_context_metrics(
        self,
        context: Any,
        *,
        model: str,
        requested_model: str | None = None,
        resolved_model: str | None = None,
        served_model: str | None = None,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        cost: CostAmount,
        reasoning_effort: str | None,
        label: str,
        cache_read_tokens: int,
        cache_creation_tokens: int,
        input_cost_usd: CostAmount = Decimal(0),
        output_cost_usd: CostAmount = Decimal(0),
        cached_cost_usd: CostAmount = Decimal(0),
        cache_write_cost_usd: CostAmount = Decimal(0),
        total_cost_usd: CostAmount | None = None,
        pricing_basis: Mapping[str, Any] | None = None,
    ) -> None:
        context_window = get_model_context_window(model)
        context_usage_pct = (total_tokens / context_window * 100.0) if context_window and total_tokens else None
        exact_cost = _decimal_cost(cost)
        context.add_llm_metrics(input_tokens, output_tokens, exact_cost, model, context_window, context_usage_pct)
        self._record_primary_metrics(
            context,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            model=model,
            requested_model=requested_model,
            resolved_model=resolved_model,
            served_model=served_model,
            context_window_size=context_window,
            context_usage_percentage=context_usage_pct,
            reasoning_effort=reasoning_effort,
            label=label,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            input_cost_usd=_decimal_cost(input_cost_usd),
            output_cost_usd=_decimal_cost(output_cost_usd),
            cached_cost_usd=_decimal_cost(cached_cost_usd),
            cache_write_cost_usd=_decimal_cost(cache_write_cost_usd),
            total_cost_usd=_decimal_cost(total_cost_usd) if total_cost_usd is not None else exact_cost,
            pricing_basis=pricing_basis,
        )

    def _record_primary_metrics(
        self,
        context: Any,
        *,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        model: str,
        requested_model: str | None = None,
        resolved_model: str | None = None,
        served_model: str | None = None,
        context_window_size: int | None,
        context_usage_percentage: float | None,
        reasoning_effort: str | None,
        label: str,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        input_cost_usd: Decimal = Decimal(0),
        output_cost_usd: Decimal = Decimal(0),
        cached_cost_usd: Decimal = Decimal(0),
        cache_write_cost_usd: Decimal = Decimal(0),
        total_cost_usd: Decimal = Decimal(0),
        pricing_basis: Mapping[str, Any] | None = None,
    ) -> None:
        """Record primary token/context metrics on *context* for frontend and persistence.

        ``cache_read_tokens`` / ``cache_creation_tokens`` are the provider-
        reported prompt cache counters (Anthropic: flat ``cache_read_input_tokens``
        / ``cache_creation_input_tokens``; OpenAI: nested ``cached_tokens``).
        Zero-valued calls still emit — a call that reads 0 cached tokens is
        a cache miss and worth graphing. Default to 0 so callers that do not
        know their provider's usage shape can skip passing them.
        """
        if context_window_size is None or context_usage_percentage is None:
            runtime_events.log_llm_context_window_unavailable(logger, model, label)
        context.add_custom_metric("primary_input_tokens", input_tokens)
        context.add_custom_metric("primary_output_tokens", output_tokens)
        context.add_custom_metric("primary_total_tokens", total_tokens)
        effective_served_model = served_model or model
        context.add_custom_metric("primary_model", effective_served_model)
        context.add_custom_metric("primary_requested_model", requested_model or model)
        context.add_custom_metric("primary_resolved_model", resolved_model or model)
        context.add_custom_metric("primary_served_model", effective_served_model)
        provider = get_model_provider(
            get_canonical_model_id(effective_served_model) or effective_served_model,
            default=None,
        )
        if provider:
            context.add_custom_metric("primary_provider", provider)
        context.add_custom_metric("primary_context_window_size", context_window_size or 0)
        context.add_custom_metric("primary_context_usage_percentage", context_usage_percentage or 0.0)
        context.add_custom_metric("primary_cache_read_tokens", cache_read_tokens)
        context.add_custom_metric("primary_cache_creation_tokens", cache_creation_tokens)
        context.add_custom_metric("primary_input_cost_usd", format(input_cost_usd, "f"))
        context.add_custom_metric("primary_output_cost_usd", format(output_cost_usd, "f"))
        context.add_custom_metric("primary_cached_cost_usd", format(cached_cost_usd, "f"))
        context.add_custom_metric("primary_cache_write_cost_usd", format(cache_write_cost_usd, "f"))
        context.add_custom_metric("primary_total_cost_usd", format(total_cost_usd, "f"))
        if pricing_basis:
            context.add_custom_metric("primary_pricing_basis", dict(pricing_basis))
        if reasoning_effort is not None:
            context.add_custom_metric("primary_reasoning_effort", reasoning_effort)


@dataclass(eq=False, repr=False)
class _StreamUsage:
    """Settle a single provider stream and report the resulting usage."""

    service: StreamAccountingMixin
    response_metadata: dict[str, Any]
    last_chunk_usage: Any
    messages: list[dict]
    collected_content: list[str]
    collected_reasoning: list[str]
    tool_call_slots: dict[int | str, dict[str, Any]]
    model: str
    observed_model: str
    context: Any
    reasoning_fields: Mapping[str, Any]
    requested_service_tier: str | None
    provider_reported_service_tier: str | None
    llmobs_operation: str
    tenant_id: str | None
    completed: bool
    stream_error_type: str | None
    stream_start: float
    first_token_time: float | None
    usage_event_key: str | None
    provider_dispatch_attempt: ProviderDispatchAttempt | None
    charge_plan: ProviderChargePlan | None
    requested_model: str | None
    parent_span_id: int | None
    provider_charge_final: bool

    async def execute(self) -> _StreamAccountingResult:
        usage_cost_span = _start_diagnostic_span(
            self.response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "usage_cost_accounting",
            "Usage/cost accounting",
            input_data={"model": self.model, "operation": self.llmobs_operation},
            parent_span_id=self.parent_span_id,
        )
        self.input_cost: CostAmount | None = None
        self.output_cost: CostAmount | None = None
        self.usage_input_cost: CostAmount = 0.0
        self.cached_cost: CostAmount = 0.0
        self.cache_write_cost: CostAmount = 0.0
        self.total_cost: CostAmount | None = None
        self.pricing_version = get_pricing_version()
        self.pricing_basis: dict[str, Any] = {}
        self.execution_charge: ExecutionCharge | None = None
        try:
            await self._resolve_charge()

            await self._record_usage()

            self._report_metrics()
        except BaseException as accounting_exc:
            await _record_dispatched_charge_unknown(self.provider_dispatch_attempt, accounting_exc)
            _finish_diagnostic_span(usage_cost_span, success=False, error=accounting_exc)
            raise

        _finish_diagnostic_span(
            usage_cost_span,
            result={
                "input_tokens": int(self.tokens.input_tokens or 0),
                "output_tokens": int(self.tokens.output_tokens or 0),
                "cache_read_tokens": int(self.tokens.cache_read_tokens or 0),
                "cache_creation_tokens": int(self.tokens.cache_creation_tokens or 0),
                "cache_hit_ratio": (
                    round(self.tokens.cache_read_tokens / self.tokens.input_tokens, 6)
                    if self.tokens.input_tokens > 0
                    else 0.0
                ),
                "reasoning_tokens": int(self.tokens.reasoning_tokens or 0),
                "charge_source": self.execution_charge.source if self.execution_charge is not None else None,
            },
        )
        return _StreamAccountingResult(
            input_tokens=self.tokens.input_tokens,
            output_tokens=self.tokens.output_tokens,
            reasoning_tokens=self.tokens.reasoning_tokens,
            total_cost=self.total_cost,
            input_cost=self.input_cost,
            output_cost=self.output_cost,
        )

    async def _resolve_charge(self) -> None:
        self.tokens = await self.service._extract_stream_usage_tokens(
            response_metadata=self.response_metadata,
            last_chunk_usage=self.last_chunk_usage,
            messages=self.messages,
            collected_content=self.collected_content,
            collected_reasoning=self.collected_reasoning,
            tool_call_slots=self.tool_call_slots,
            model=self.model,
            completed=self.completed,
            tenant_id=self.tenant_id,
        )
        self.total_tokens = self.tokens.input_tokens + self.tokens.output_tokens
        metadata_usage = self.response_metadata.get("_usage")
        self.provider_usage = (
            metadata_usage.get("provider_usage")
            if isinstance(metadata_usage, dict) and metadata_usage.get("provider_usage") is not None
            else self.last_chunk_usage
        )
        self.billable_final = self.completed or self.provider_charge_final
        self.accounting_model = self.observed_model
        if self.model and self.billable_final:
            captured_receipt = self.response_metadata.get("_provider_cost_receipt")
            breakdown, self.accounting_model, _ = provider_usage_pricing.priced_execution_breakdown(
                requested_model=self.model,
                charge_plan=self.charge_plan,
                tenant_id=self.tenant_id,
                operation=self.llmobs_operation,
                result={"model": self.observed_model, "service_tier": self.provider_reported_service_tier},
                usage=self.provider_usage,
                tokens=self.tokens,
                requested_service_tier=self.requested_service_tier,
                receipt=captured_receipt if isinstance(captured_receipt, ProviderCostReceipt) else None,
            )
            self.input_cost = sum_costs(
                breakdown["input_cost_usd"],
                breakdown["cached_cost_usd"],
                breakdown["cache_write_cost_usd"],
            )
            self.usage_input_cost = breakdown["input_cost_usd"]
            self.output_cost = breakdown["output_cost_usd"]
            self.cached_cost = breakdown["cached_cost_usd"]
            self.cache_write_cost = breakdown["cache_write_cost_usd"]
            self.total_cost = breakdown["total_cost_usd"]
            self.pricing_version = breakdown["pricing_version"]
            self.pricing_basis = breakdown["pricing_basis"]
            self.execution_charge = breakdown["execution_charge"]
        # Spend is settled by evidence, not by how the stream ended: a
        # ceiling on a broken stream owns its hold exactly like an exact
        # charge on a clean one.
        self.charge_recorded = self.execution_charge is not None

    async def _record_usage(self) -> None:
        if self.provider_dispatch_attempt is not None and not self.charge_recorded and not self.billable_final:
            # Dispatched, then ended before any charge evidence arrived (a
            # stall, a provider error mid-stream): money may have moved. The
            # exposure stays durable as ``unknown`` with its hold. A usage row
            # here would carry no charge and no terminal outcome, which the
            # ledger rejects on every outbox retry.
            await dispatch_attempts.record_provider_dispatch_unknown(
                self.provider_dispatch_attempt,
                reason="stream_ended_without_charge_evidence",
                incomplete_usage={
                    "input_tokens": self.tokens.input_tokens,
                    "output_tokens": self.tokens.output_tokens,
                    "cached_tokens": self.tokens.cache_read_tokens,
                    "cache_write_tokens": self.tokens.cache_creation_tokens,
                    "reasoning_tokens": self.tokens.reasoning_tokens,
                    "source": "provider" if self.tokens.provider_reported else "local_estimate",
                },
            )
        else:
            await usage_recording.record_llm_usage_event(
                tenant_id=self.tenant_id,
                context=self.context,
                model=self.accounting_model,
                input_tokens=int(self.tokens.input_tokens or 0),
                output_tokens=int(self.tokens.output_tokens or 0),
                cached_tokens=int(self.tokens.cache_read_tokens or 0),
                cache_write_tokens=int(self.tokens.cache_creation_tokens or 0),
                reasoning_tokens=int(self.tokens.reasoning_tokens or 0),
                input_cost_usd=self.usage_input_cost,
                output_cost_usd=self.output_cost or 0.0,
                cached_cost_usd=self.cached_cost,
                cache_write_cost_usd=self.cache_write_cost,
                total_cost_usd=self.total_cost or 0.0,
                pricing_version=self.pricing_version,
                pricing_basis=self.pricing_basis,
                usage_event_key=self.usage_event_key,
                duration_ms=int((llm_clock().perf_counter() - self.stream_start) * 1000),
                success=self.billable_final,
                error_type=self.stream_error_type,
                metadata={
                    "operation": self.llmobs_operation,
                    "stream": True,
                    **self.reasoning_fields,
                    **provider_usage_metadata(self.provider_usage),
                    **self.response_metadata["_provider_response_metadata"],
                },
                provider_dispatch_attempt=self.provider_dispatch_attempt if self.charge_recorded else None,
                execution_charge=self.execution_charge,
                installation_id=(
                    self.charge_plan.installation_id if self.charge_recorded and self.charge_plan is not None else None
                ),
                billing_scope_id=self.charge_plan.billing_scope_id
                if self.charge_recorded and self.charge_plan is not None
                else None,
                credential_version_id=(
                    self.charge_plan.credential_version_id
                    if self.charge_recorded and self.charge_plan is not None
                    else None
                ),
                rate_card_id=charge_rate_card_id(self.execution_charge, self.charge_plan),
                billing_provider=self.charge_plan.provider if self.charge_plan is not None else None,
                requested_model_name=self.requested_model or self.model,
                resolved_model_name=self.model,
                served_model_name=self.accounting_model,
            )

    def _report_metrics(self) -> None:
        metrics_context = llm_metrics_context(self.context)
        if self.completed and metrics_context is not None:
            self.service._record_context_metrics(
                metrics_context,
                model=self.model,
                requested_model=self.requested_model or self.model,
                resolved_model=self.model,
                served_model=self.accounting_model,
                input_tokens=self.tokens.input_tokens,
                output_tokens=self.tokens.output_tokens,
                total_tokens=self.total_tokens,
                cost=self.total_cost or 0.0,
                reasoning_effort=self.reasoning_fields["reasoning_effort"],
                label="streaming",
                cache_read_tokens=self.tokens.cache_read_tokens,
                cache_creation_tokens=self.tokens.cache_creation_tokens,
                input_cost_usd=_decimal_cost(self.usage_input_cost),
                output_cost_usd=_decimal_cost(self.output_cost or 0),
                cached_cost_usd=_decimal_cost(self.cached_cost),
                cache_write_cost_usd=_decimal_cost(self.cache_write_cost),
                total_cost_usd=_decimal_cost(self.total_cost or 0),
                pricing_basis=self.pricing_basis,
            )

        stream_histograms: dict[str, float] = {
            "llm.input_tokens": self.tokens.input_tokens,
            "llm.output_tokens": self.tokens.output_tokens,
            "llm.cache_read_tokens": self.tokens.cache_read_tokens,
            "llm.cache_creation_tokens": self.tokens.cache_creation_tokens,
        }
        if self.total_cost is not None:
            stream_histograms["llm.cost"] = float(self.total_cost)
        if self.first_token_time is not None:
            stream_histograms["llm.ttft_seconds"] = self.first_token_time - self.stream_start
        if self.tokens.input_tokens > 0:
            stream_histograms["llm.cache_hit_ratio"] = self.tokens.cache_read_tokens / self.tokens.input_tokens
        stream_counters = (
            {"llm.cost_accounting.estimated_ceiling": 1}
            if self.execution_charge is not None and self.execution_charge.source == "estimated_ceiling"
            else None
        )
        _emit_llm_histograms_async(model=self.model, histograms=stream_histograms, counters=stream_counters)

        if _supports_anthropic_prompt_cache(self.model):
            _emit_anthropic_cache_metric(self.model, self.tokens.cache_read_tokens, self.tokens.cache_creation_tokens)


@dataclass(eq=False, repr=False)
class _StreamMetrics:
    """Track provider progress and billing through cleanup, including cancellation."""

    service: StreamAccountingMixin
    stream_generator: Any
    messages: Any
    model: Any
    context: Any
    stream: bool
    request_start: Any
    reasoning_fields: Mapping[str, Any]
    initial_metadata: dict | None
    span: Any | None
    span_cm: Any | None
    llmobs_span: LLMObsSpanHandle | None
    llmobs_input_data: list[dict[str, Any]] | None
    llmobs_model_provider: str | None
    llmobs_reasoning_summary: str | None
    llmobs_operation: str
    tenant_id: str | None
    service_tier: str | None
    expected_tool_names: set[str] | None
    responses_event_heartbeat: _ResponsesEventHeartbeat | None
    provider_accepted: bool
    usage_event_key: str | None
    provider_dispatch_attempt: ProviderDispatchAttempt | None
    charge_plan: ProviderChargePlan | None
    requested_model: str | None
    stream_cleanup: _LLMSlotStream | None

    def initialize(self) -> None:
        self.response_metadata = self.initial_metadata if self.initial_metadata is not None else {}
        self.provider_response_metadata = self.response_metadata.setdefault("_provider_response_metadata", {})
        self.first_token_time = None
        self.stream_start = self.request_start or llm_clock().perf_counter()
        self.stream_iteration_start = llm_clock().perf_counter()
        self.last_chunk_usage = None
        self.last_visible_content_perf: float | None = None
        self.last_visible_content_at: datetime | None = None
        self.last_provider_chunk_perf: float | None = None
        self.collected_content: list[str] = []
        self.collected_reasoning: list[str] = []
        # Raw tool-call deltas accumulated by stream index (or id when the
        # provider omits index). Serialised once at stream end (see finally)
        # — never per delta: a large tool argument streamed over hundreds of
        # deltas would otherwise re-run the full model_dump/dict-copy on
        # every token (O(n²) on the hot path).
        self.tool_call_slots: dict[int | str, dict[str, Any]] = {}
        self.completed = False
        self.stream_error_type: str | None = None
        self.observed_model = self.model
        self.provider_reported_service_tier = None
        self.provider_charge_final = False
        enabled_tool_names = self.expected_tool_names or set()
        self.public_text_gate = _PublicTextProtocolGate(
            enabled_tool_names=enabled_tool_names,
            model=self.model,
            operation=self.llmobs_operation,
        )
        self.thinking_tag_splitter = _ThinkingTagSplitter(
            enabled=_should_split_thinking_tags_from_public_text(self.model),
        )
        self.strip_next_public_text_after_thinking = False
        self.last_stream_chunk_for_protocol_gate = None
        self.logged_thinking_tag_split = False
        self.provider_chunk_count = 0
        self.emitted_chunk_count = 0
        self.adapter_processing_seconds = 0.0
        self.stream_exception: BaseException | None = None
        # Opened before ``first_chunk_wait`` because it *contains* it: this span
        # runs until the stream is drained and closed, while the first-chunk
        # wait ends on the first chunk. Open order is what decides parentage, so
        # opening them the other way round reports the whole stream as a child
        # of the wait for its first chunk — backwards, and it makes the wait
        # look like it covers work that happened long after it ended.
        self.provider_stream_span = _start_diagnostic_span(
            self.response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "provider_stream_duration",
            "Provider stream duration",
            input_data={"model": self.model, "operation": self.llmobs_operation},
        )
        self.first_chunk_wait_span = _start_diagnostic_span(
            self.response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "first_chunk_wait",
            "First chunk wait",
            input_data={"model": self.model, "operation": self.llmobs_operation},
        )
        self.stream_processing_span: dict[str, Any] | None = None
        _set_diagnostic_fields(
            self.response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            operation=self.llmobs_operation,
            effective_model=self.model,
            service_tier=self.service_tier,
            reasoning_effort=self.reasoning_fields["reasoning_effort"],
            stream=True,
        )

    def start_reading(self) -> None:
        # ``asyncio.wait_for`` around ``create_response`` only bounds stream
        # *opening*. Once the provider starts streaming, a wedged connection
        # that never sends another chunk would hang the turn for the full
        # ``DEFAULT_LLM_TIMEOUT`` budget (or forever, for paths without one)
        # while pinning a global LLM slot. ``_await_stream_chunk`` bounds the
        # idle gap so a stalled stream fails fast with ``StreamIdleTimeout``,
        # which unwinds through the ``finally`` below and closes the slot
        # stream. On the Responses path ``responses_event_heartbeat`` makes that
        # bound measure raw Responses events, not adapted chunks — the adapter can
        # legitimately consume events for minutes without yielding (tool-call
        # argument accumulation, reasoning without summary text), and a
        # healthy stream must not be killed for that.
        #
        # The first chunk gets a separate, larger budget: the pre-first-chunk
        # gap is the provider doing server-side work that emits nothing
        # (o-series high reasoning, large Anthropic thinking, long tool
        # preambles). Holding it to the tight inter-chunk bound would abort
        # legitimate long reasoning, so only chunks *after* the first are
        # held to ``LLM_STREAM_IDLE_TIMEOUT``.
        self.stream_iter = self.stream_generator.__aiter__()
        self.stream_exhausted = False
        self.seen_first_chunk = False
        self.preserve_terminal_billing = self.provider_dispatch_attempt is not None
        self.pending_read: asyncio.Task[Any] | None = None
        self.cancellation_token = getattr(self.context, "cancellation_token", None)

    async def _drain_billing(self) -> None:
        self.cleanup_cancellation: asyncio.CancelledError | None = None
        # Normal exhaustion already consumed all available evidence and
        # may have closed the slot-owned provider. Drain only early exits;
        # reading an exhausted LiteLLM wrapper again can read a closed body.
        if self.preserve_terminal_billing and not self.provider_charge_final and not self.stream_exhausted:

            async def _drain_terminal_billing() -> None:
                while not self.provider_charge_final:
                    try:
                        if self.pending_read is not None:
                            try:
                                chunk = await self.pending_read
                            finally:
                                self.pending_read = None
                        else:
                            chunk = await _await_stream_chunk(
                                self.stream_iter,
                                model=self.model,
                                timeout=config.LLM_STREAM_IDLE_TIMEOUT,
                                stage="terminal_receipt",
                                responses_event_heartbeat=self.responses_event_heartbeat,
                                provider_accepted=self.provider_accepted,
                            )
                    except StopAsyncIteration:
                        # The provider ended the stream: whatever evidence
                        # it sent is its terminal evidence, exactly as on
                        # normal exhaustion (``completed``).
                        self.provider_charge_final = True
                        break
                    self.provider_chunk_count += 1
                    self.last_provider_chunk_perf = llm_clock().perf_counter()
                    self._capture_billing_evidence(chunk)

            try:
                async with asyncio.timeout(config.LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT):
                    await _drain_terminal_billing()
            except TimeoutError:
                self.stream_error_type = self.stream_error_type or "TerminalReceiptDrainTimeout"
                self.response_metadata["_terminal_receipt_drain_timed_out"] = True
                logger.warning(
                    f"Terminal receipt deadline reached for model '{self.model}'; "
                    "preserving unresolved charge evidence",
                    event="llm.stream.terminal_billing_drain_timeout",
                    data={"model": self.model, "timeout_seconds": config.LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT},
                )
            except asyncio.CancelledError:  # allow[ASYNC-2/cancel-swallow:process-boundary]: shutdown drain
                # Shutdown may stop receipt collection. Close the provider
                # and record unresolved evidence so durable recovery retains
                # ownership of the charge instead of dropping accounting.
                logger.warning(
                    f"Terminal billing drain interrupted for model '{self.model}'; recording available evidence",
                    event="llm.stream.terminal_billing_drain_interrupted",
                )
            except Exception as drain_error:  # noqa: BLE001 - accounting owns the rest of this finally.
                # A stalled or broken terminal drain is exactly when the
                # provider is most likely to have been paid already.
                # Aborting the finally here would skip closing the
                # iterator AND skip accounting entirely, so the turn would
                # end with the money spent and nothing recorded.
                logger.error(
                    f"Terminal billing drain failed for model '{self.model}'; "
                    f"accounting continues with the evidence collected so far: "
                    f"{_redact_provider_diagnostic(drain_error)}",
                    event="llm.stream.terminal_billing_drain_failed",
                    data={
                        "model": self.model,
                        "operation": self.llmobs_operation,
                        "error_type": type(drain_error).__name__,
                        "provider_chunk_count": self.provider_chunk_count,
                    },
                    exc_info=True,
                )

    async def _close_provider(self) -> None:
        # Closing either provider owner must not skip the other owner or
        # the usage write. Propagate cancellation after accounting teardown.
        for resource in (self.stream_iter, self.stream_cleanup):
            if resource is None:
                continue
            try:
                await _close_async_resource(resource)
            except asyncio.CancelledError as exc:
                self.cleanup_cancellation = self.cleanup_cancellation or exc
                self.stream_exception = self.stream_exception or exc
        if (
            not self.provider_charge_final
            and isinstance(self.response_metadata.get("_provider_cost_receipt"), ProviderCostReceipt)
            and self.response_metadata.get("_responses_terminal") is not None
        ):
            # Responses adapters keep the provider's terminal receipt on
            # the metadata side channel while yielding normalized chunks.
            # A consumer can close immediately after that final chunk, or
            # protocol validation can fail after the provider completed;
            # either way the provider's terminal receipt remains billable.
            self.provider_charge_final = True
        if self.first_chunk_wait_span is not None:
            _finish_diagnostic_span(
                self.first_chunk_wait_span,
                success=self.stream_exception is None,
                error=self.stream_exception,
                result={"chunk_received": False, "provider_chunk_count": self.provider_chunk_count},
            )
        if self.stream_processing_span is None:
            self.stream_processing_span = _start_diagnostic_span(
                self.response_metadata,
                _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                "stream_processing",
                "Process provider stream",
                input_data={"model": self.model, "operation": self.llmobs_operation},
                parent_span_id=None,
            )
        # Both recorded while ``provider_stream_span`` is still open so they
        # land as its children, and both are backdated: neither boundary is
        # recognisable until the stream ends.
        #
        # The split matters because the two halves have different owners. A
        # real trace showed a model finish its visible answer in 127ms and
        # the stream stay open 7.1s longer. That was not us being slow — the
        # adapter was accumulating function-call argument deltas, which
        # yield no adapted chunk (see _ResponsesEventHeartbeat), so the model
        # was still working. Charging it to a drain would have blamed our
        # teardown for the provider's generation.
        if self.last_visible_content_at is not None:
            # Last raw provider activity, which on the Responses path keeps
            # ticking through argument accumulation and summary-less
            # reasoning; on the chat path adapted chunks are provider chunks,
            # so the last chunk is the last activity.
            if self.responses_event_heartbeat is not None:
                last_activity_perf = self.responses_event_heartbeat.last_event_at
            else:
                last_activity_perf = self.last_provider_chunk_perf or self.last_visible_content_perf
            last_activity_perf = max(last_activity_perf or 0.0, self.last_visible_content_perf or 0.0)
            last_activity_at = datetime.now(timezone.utc) - timedelta(
                seconds=max(0.0, llm_clock().perf_counter() - last_activity_perf)
            )

            # The model still producing after the visible answer: tool-call
            # arguments, reasoning that carries no summary text.
            _finish_diagnostic_span(
                _start_diagnostic_span(
                    self.response_metadata,
                    _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                    "post_answer_generation",
                    "Post-answer generation",
                    input_data={"model": self.model, "operation": self.llmobs_operation},
                    started_at=self.last_visible_content_at,
                    started_perf=self.last_visible_content_perf,
                    parent_span_id=self.provider_stream_span.get("span_id") if self.provider_stream_span else None,
                ),
                success=self.completed,
                error=None if self.completed else self.stream_exception,
                result={"provider_chunk_count": self.provider_chunk_count},
            )
            # Everything after the provider went quiet: its final chunk, the
            # post-loop flushes, and closing the iterator. This one is ours,
            # and it should be near zero.
            _finish_diagnostic_span(
                _start_diagnostic_span(
                    self.response_metadata,
                    _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                    "stream_drain",
                    "Stream drain",
                    input_data={"model": self.model, "operation": self.llmobs_operation},
                    started_at=last_activity_at,
                    started_perf=last_activity_perf,
                    parent_span_id=self.provider_stream_span.get("span_id") if self.provider_stream_span else None,
                ),
                success=self.completed,
                error=None if self.completed else self.stream_exception,
                result={"provider_chunk_count": self.provider_chunk_count},
            )
        _finish_diagnostic_span(
            self.provider_stream_span,
            success=self.completed and self.cleanup_cancellation is None,
            error=self.stream_exception,
            result={
                "provider_chunk_count": self.provider_chunk_count,
                "emitted_chunk_count": self.emitted_chunk_count,
            },
        )

    async def _account(self) -> None:
        try:
            self.accounting = await await_cancellation_safe(
                self.service._record_stream_usage_accounting(
                    response_metadata=self.response_metadata,
                    last_chunk_usage=self.last_chunk_usage,
                    messages=self.messages,
                    collected_content=self.collected_content,
                    collected_reasoning=self.collected_reasoning,
                    tool_call_slots=self.tool_call_slots,
                    model=self.model,
                    observed_model=self.observed_model,
                    requested_model=self.requested_model,
                    context=self.context,
                    reasoning_fields=self.reasoning_fields,
                    requested_service_tier=self.service_tier,
                    provider_reported_service_tier=self.provider_reported_service_tier,
                    llmobs_operation=self.llmobs_operation,
                    tenant_id=self.tenant_id,
                    completed=self.completed,
                    provider_charge_final=self.provider_charge_final,
                    stream_error_type=self.stream_error_type,
                    stream_start=self.stream_start,
                    first_token_time=self.first_token_time,
                    usage_event_key=self.usage_event_key,
                    provider_dispatch_attempt=self.provider_dispatch_attempt,
                    charge_plan=self.charge_plan,
                    parent_span_id=self.stream_processing_span.get("span_id") if self.stream_processing_span else None,
                )
            )
        except (Exception, asyncio.CancelledError) as accounting_error:
            _finish_diagnostic_span(
                self.stream_processing_span,
                success=False,
                error=self.stream_exception or accounting_error,
                result={"provider_chunk_count": self.provider_chunk_count},
            )
            self.stream_processing_span = None
            if isinstance(accounting_error, asyncio.CancelledError):
                raise accounting_error
            if self.stream_exception is not None:
                raise self.stream_exception from accounting_error
            raise

    def _finish_observation(self) -> None:
        observability_error: BaseException | None = None
        try:
            try:
                if self.span is not None:
                    self.span.set_tag("llm.input_tokens", self.accounting.input_tokens)
                    self.span.set_tag("llm.output_tokens", self.accounting.output_tokens)
                    self.span.set_tag("llm.reasoning_tokens", int(self.accounting.reasoning_tokens or 0))
                    if self.accounting.total_cost is not None:
                        self.span.set_tag("llm.cost", self.accounting.total_cost)
                    if self.first_token_time is not None:
                        self.span.set_tag("llm.ttft_seconds", self.first_token_time - self.stream_start)
                if self.span_cm is not None:
                    self.span_cm.__exit__(None, None, None)
            except (ConnectionError, TimeoutError, ValueError, RuntimeError):
                pass

            self.service._finalize_stream_observability(
                response_metadata=self.response_metadata,
                completed=self.completed,
                llmobs_span=self.llmobs_span,
                llmobs_input_data=self.llmobs_input_data,
                llmobs_model_provider=self.llmobs_model_provider,
                llmobs_operation=self.llmobs_operation,
                llmobs_reasoning_summary=self.llmobs_reasoning_summary,
                collected_content=self.collected_content,
                collected_reasoning=self.collected_reasoning,
                tool_call_slots=self.tool_call_slots,
                model=self.model,
                stream=self.stream,
                first_token_time=self.first_token_time,
                stream_start=self.stream_start,
                accounting=self.accounting,
                reasoning_fields=self.reasoning_fields,
                provider_chunk_count=self.provider_chunk_count,
                emitted_chunk_count=self.emitted_chunk_count,
                adapter_processing_seconds=self.adapter_processing_seconds,
                stream_consumption_start=self.stream_iteration_start,
            )
        except asyncio.CancelledError as error:
            observability_error = error
            if self.stream_exception is not None:
                raise self.stream_exception from error
            raise
        finally:
            _finish_diagnostic_span(
                self.stream_processing_span,
                success=self.completed and observability_error is None and self.cleanup_cancellation is None,
                error=self.stream_exception or observability_error,
                result={"provider_chunk_count": self.provider_chunk_count},
            )

    def observe(self, chunk):
        self.provider_chunk_count += 1
        provider_chunk_started_at = datetime.now(timezone.utc)
        self.last_provider_chunk_perf = llm_clock().perf_counter()
        self.adapter_processing_started = llm_clock().perf_counter()
        if not self.seen_first_chunk:
            _finish_diagnostic_span(
                self.first_chunk_wait_span,
                result={"chunk_received": True, "provider_chunk_count": self.provider_chunk_count},
            )
            self.first_chunk_wait_span = None
            self.stream_processing_span = _start_diagnostic_span(
                self.response_metadata,
                _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                "stream_processing",
                "Process provider stream",
                input_data={"model": self.model, "operation": self.llmobs_operation},
                # This span continues through usage accounting and
                # observability teardown after the provider envelope
                # closes, so it is a sibling of that envelope.
                parent_span_id=None,
                started_at=provider_chunk_started_at,
                started_perf=self.last_provider_chunk_perf,
            )
        self.seen_first_chunk = True
        self.last_stream_chunk_for_protocol_gate = chunk

        self._capture_billing_evidence(chunk)

        # Check cancellation on each chunk for responsive cancellation
        if (
            self.context is not None
            and hasattr(self.context, "cancellation_token")
            and self.context.cancellation_token
            and self.context.cancellation_token.is_set()
        ):
            raise OperationCancelled(getattr(self.context, "call_id", "unknown"))

        if _chunk_has_model_payload(chunk) and self.first_token_time is None:
            self.first_token_time = llm_clock().perf_counter()
            ttft = self.first_token_time - self.stream_start
            logger.info(f"TTFT for model '{self.model}': {ttft:.3f}s")
        if _chunk_has_visible_content(chunk):
            self.last_visible_content_perf = llm_clock().perf_counter()
            self.last_visible_content_at = datetime.now(timezone.utc)

        usage = usage_field(chunk, "usage")
        return usage

    def _release_text(self, chunk, delta, content, reasoning):
        suppress_withheld_content_chunk = False
        original_content = content
        split_content = self.thinking_tag_splitter.push(content)
        content = split_content.public_text
        split_changed_public_text = content != original_content
        if split_changed_public_text:
            delta.content = content or None
        if split_changed_public_text and not self.logged_thinking_tag_split:
            logger.info(
                "Split Bedrock thinking tags out of streaming public assistant text",
                event="llm.bedrock.thinking_tags_split",
                data={"model": self.model, "operation": self.llmobs_operation},
            )
            self.logged_thinking_tag_split = True
        if split_content.reasoning_text:
            reasoning = (
                f"{reasoning}{split_content.reasoning_text}"
                if isinstance(reasoning, str)
                else split_content.reasoning_text
            )
            delta.reasoning_content = reasoning
        if split_changed_public_text and not self.collected_content:
            self.strip_next_public_text_after_thinking = True
        if content and self.strip_next_public_text_after_thinking and not self.collected_content:
            content = content.lstrip()
            if content:
                self.strip_next_public_text_after_thinking = False
        if content:
            released_content = self.public_text_gate.push(content, event=chunk)
            if released_content != content:
                delta.content = released_content or None
                suppress_withheld_content_chunk = not released_content
            else:
                delta.content = content
        else:
            # The whole chunk was consumed (reasoning span,
            # buffered partial tag, or stripped separator) —
            # nothing public to emit. The reasoning/tool_calls
            # checks below clear the flag when the delta still
            # carries those fields.
            delta.content = None
            released_content = ""
            suppress_withheld_content_chunk = True
        if released_content:
            self.collected_content.append(released_content)
        return reasoning, suppress_withheld_content_chunk

    async def read_chunk(self, chunk_timeout):
        read = _await_stream_chunk(
            self.stream_iter,
            model=self.model,
            timeout=chunk_timeout,
            stage="inter_chunk" if self.seen_first_chunk else "first_chunk",
            responses_event_heartbeat=self.responses_event_heartbeat,
            provider_accepted=self.provider_accepted,
        )
        if self.preserve_terminal_billing:
            # The accounting finalizer takes ownership of this read on
            # cancellation; cancelling the shield must not close HTTP.
            self.pending_read = asyncio.create_task(read)
            read = asyncio.shield(self.pending_read)
        chunk = await await_with_cancellation(
            read,
            cancellation_token=self.cancellation_token,
            call_id=getattr(self.context, "call_id", "unknown"),
        )
        self.pending_read = None
        return chunk

    def process_delta(self, chunk) -> bool:
        suppress_withheld_content_chunk = False
        if chunk and hasattr(chunk, "choices") and chunk.choices:
            choice = chunk.choices[0]
            delta = getattr(choice, "delta", None)
            tool_calls = None
            if delta is not None:
                content = getattr(delta, "content", None)
                reasoning = getattr(delta, "reasoning_content", None)
                tool_calls = getattr(delta, "tool_calls", None)
                if isinstance(content, str) and content:
                    reasoning, suppress_withheld_content_chunk = self._release_text(chunk, delta, content, reasoning)
                if isinstance(reasoning, str) and reasoning:
                    suppress_withheld_content_chunk = False
                    self.collected_reasoning.append(reasoning)
                if isinstance(tool_calls, list) and tool_calls:
                    suppress_withheld_content_chunk = False
                    for tc_delta in tool_calls:
                        # Key by index first: chat-completion argument
                        # continuations omit the id but keep a stable
                        # index, so interleaved multi-tool streams must
                        # not append fragments to the wrong call.
                        tc_index = getattr(tc_delta, "index", None)
                        tc_id = getattr(tc_delta, "id", None)
                        if tc_index is not None:
                            key = tc_index
                        elif tc_id:
                            key = tc_id
                        elif len(self.tool_call_slots) == 1:
                            # Some providers omit both id and index on continuation deltas.
                            # With exactly one open call, attach the fragment there.
                            key = next(iter(self.tool_call_slots))
                        else:
                            continue
                        slot = self.tool_call_slots.get(key)
                        if slot is None:
                            slot = {
                                "id": tc_id or "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                                "_argument_parts": [],
                            }
                            self.tool_call_slots[key] = slot
                        elif tc_id:
                            slot["id"] = tc_id
                        tc_fn = getattr(tc_delta, "function", None)
                        if tc_fn is not None:
                            fn_name = getattr(tc_fn, "name", None)
                            if fn_name:
                                # The name arrives whole; some bridges resend it on
                                # every delta, so assign (don't accumulate) to avoid
                                # ``search_web`` -> ``search_websearch_web``. Arguments
                                # below legitimately stream as fragments.
                                slot["function"]["name"] = fn_name
                            fn_args = getattr(tc_fn, "arguments", None)
                            if fn_args:
                                slot["_argument_parts"].append(fn_args)

            if self.public_text_gate.has_pending and (
                getattr(choice, "finish_reason", None) is not None or (isinstance(tool_calls, list) and tool_calls)
            ):
                flushed_content = self.public_text_gate.flush()
                if flushed_content:
                    existing_content = getattr(delta, "content", None) if delta is not None else None
                    if delta is not None:
                        delta.content = f"{existing_content or ''}{flushed_content}"
                    else:
                        chunk.choices[0].delta = SimpleNamespace(
                            content=flushed_content,
                            tool_calls=None,
                            reasoning_content=None,
                        )
                    self.collected_content.append(flushed_content)
                    suppress_withheld_content_chunk = False
        return suppress_withheld_content_chunk

    async def finish(self) -> None:
        if self.preserve_terminal_billing:
            # Only provider receipts, accounting and observability continue.
            # No chunks can reach the agent after this ownership transfer.
            finalization = fire_and_forget(self.finalize_stream(), description=f"LLM billing: {self.model}")
            cancelled = isinstance(self.stream_exception, (OperationCancelled, asyncio.CancelledError)) or (
                self.cancellation_token is not None and self.cancellation_token.is_set()
            )
            if cancelled and self.completed and self.stream_exception is None:
                raise OperationCancelled(getattr(self.context, "call_id", "unknown"))
            if not cancelled:
                # Stop can also arrive after provider exhaustion, while final
                # usage is being recorded. Keep that write off the Stop path.
                await await_with_cancellation(
                    asyncio.shield(finalization),
                    cancellation_token=self.cancellation_token,
                    call_id=getattr(self.context, "call_id", "unknown"),
                )
        else:
            await self.finalize_stream()

    def _record_adapter_processing(self, started_at: float) -> None:
        self.adapter_processing_seconds += max(0.0, llm_clock().perf_counter() - started_at)

    def _capture_billing_evidence(self, chunk: Any) -> None:
        self.provider_response_metadata.update(response_identity_metadata(chunk))
        usage = usage_field(chunk, "usage")
        if usage:
            self.last_chunk_usage = usage
        receipt = provider_cost_receipt_or_none(
            requested_model_name=self.model,
            result=chunk,
            usage=usage,
        )
        if receipt is not None:
            self.response_metadata["_provider_cost_receipt"] = receipt
            if _stream_chunk_has_terminal_provider_evidence(chunk, usage):
                self.provider_charge_final = True
        generation_id = openrouter_generation_id(chunk)
        if generation_id is not None:
            self.response_metadata["_provider_generation_id"] = generation_id
            if self.provider_dispatch_attempt is not None:
                self.provider_dispatch_attempt.observe_provider_generation(generation_id)
        request_id = openrouter_request_id(chunk)
        if request_id is not None:
            self.response_metadata["_provider_request_id"] = request_id
        observed_chunk_model = usage_field(chunk, "model")
        if isinstance(observed_chunk_model, str) and observed_chunk_model:
            self.observed_model = observed_chunk_model
        observed_chunk_service_tier = read_provider_service_tier(chunk)
        if observed_chunk_service_tier is not None:
            self.provider_reported_service_tier = observed_chunk_service_tier

    async def finalize_stream(self) -> None:
        await self._drain_billing()
        await self._close_provider()

        await self._account()

        self._finish_observation()
        # An existing stream failure still owns its typed terminal outcome.
        if self.cleanup_cancellation is not None and self.stream_exception is self.cleanup_cancellation:
            raise self.cleanup_cancellation
