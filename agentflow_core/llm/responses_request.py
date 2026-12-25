"""Prepare one Responses request and account for every provider attempt."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from agentflow_core import request_capture
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.database.job_control import root_turn_authority
from agentflow_core.llm._prompt_cache import (
    _emit_anthropic_cache_metric,
    _strip_system_cache_breakpoint_offset,
    _supports_anthropic_prompt_cache,
    apply_prompt_cache_routing,
)
from agentflow_core.llm.billing import dispatch_admission
from agentflow_core.llm.billing.errors import LLMUsageAccountingError
from agentflow_core.llm.billing.usage_recording import (
    _decimal_cost,
    _resolve_usage_conversation_id,
    resolve_usage_event_key,
)
from agentflow_core.llm.generation_params import _optional_generation_params
from agentflow_core.llm.http_client import capture_request_timing
from agentflow_core.llm.llm_clock import llm_clock
from agentflow_core.llm.llm_config import validate_top_p_value
from agentflow_core.llm.model_dispatch import (
    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
    _PREPARE_MODEL_STREAM_DIAGNOSTIC,
    ResponseMetadata,
    _bind_request_credentials,
    _capture_chat_charge_plan,
    _diagnostic_span,
    _dispatch_temperature,
    _finish_diagnostic_span,
    _llmobs_setup,
    _prepare_dispatch_messages,
    _reasoning_intent_fields,
    _reasoning_span_tags,
    _record_dispatched_charge_unknown,
    _record_provider_open_timing,
    _record_sampling_param_omission,
    _request_ledger,
    _request_reasoning,
    _resolve_request_model,
    _set_diagnostic_fields,
    _start_diagnostic_span,
    _strip_runtime_context_marker,
    _validate_tool_support,
    attach_provider_request_correlation,
)
from agentflow_core.llm.model_registry import (
    get_model_provider,
    get_model_spec,
    map_text_verbosity_for_model,
    model_max_output_tokens,
    supports_top_p,
    validate_model_response_format,
)
from agentflow_core.llm.provider_request_ledger import attempt_usage_event_key
from agentflow_core.llm.provider_stream import (
    _emit_llm_histograms_async,
    _emit_stream_open_metrics,
    _finish_unstarted_stream,
    _ManagedStream,
    _prime_async_stream,
    _ResponsesEventHeartbeat,
)
from agentflow_core.llm.providers.chat import JSON_OBJECT_INSTRUCTION
from agentflow_core.llm.providers.errors import provider_rejection_proves_no_spend
from agentflow_core.llm.providers.responses import (
    messages_to_responses_input,
    responses_tool_choice,
    tools_to_responses_format,
)
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.llm.service_tier import service_tier_for_model
from agentflow_core.llm.stream_protocol import (
    _assert_responses_nonstream_output_contract,
    _compaction_output,
    _redacted_provider_exc_info,
    _redacted_provider_span,
    _tool_catalog_diagnostics,
    _tool_names_from_response_tools,
)
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.llm.thinking_history import ThinkingHistory, validate_thinking_history
from agentflow_core.llm.usage_helpers import usage_field
from agentflow_core.llm.utils import extract_provider
from agentflow_core.model_requests.parameters import dispatched_generation_parameters
from agentflow_core.model_requests.provider_request import provider_reasoning_effort
from agentflow_core.model_requests.response_formats import to_responses_text_format
from agentflow_core.observability import llmobs, tracing
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llmobs import LLMObsSpanHandle
from agentflow_core.observability.usage_context import get_agent_name

if TYPE_CHECKING:
    from agentflow_core.llm.litellm_service import LiteLLMService

logger = get_logger()


@dataclass(eq=False, repr=False)
class _ResponsesRequest:
    """Coordinate one Responses request and the accounting for its provider attempts."""

    service: LiteLLMService
    admit: Callable[..., Awaitable[None]]
    messages: list[dict]
    model: str
    temperature: float | None
    stream: bool
    tools: list[dict] | None
    tool_choice: str | dict[str, Any] | None
    response_format: dict[str, Any] | None
    max_tokens: int | None
    top_p: float | None
    frequency_penalty: float | None
    presence_penalty: float | None
    verbosity: str | None
    stop: list[str] | None
    seed: int | None
    context: Any | None
    history_windowed: bool
    reasoning: ReasoningConfig | None
    include_reasoning: bool | None
    reasoning_summary: str | None
    tenant_id: str | None
    initial_metadata: ResponseMetadata | None
    service_tier: str | None
    initial_usage_event_key: str | None
    allow_model_policy_fallback: bool
    require_vision_model: bool
    request_timeout: int | float | None
    _resolved_model: ResolvedTenantModel | None
    show_reasoning: bool | None
    compact: bool
    _retry_stream_open: bool
    thinking_history: ThinkingHistory | None

    async def execute(self) -> Any:
        await self._resolve_model()

        # Non-Responses-API providers (Anthropic/Gemini/DeepSeek/Bedrock/OpenRouter)
        # use chat completions: LiteLLM's Responses→chat bridge drops
        # provider-native reasoning payloads on input — Anthropic
        # thinking_blocks lose their signatures, silently downgrading
        # extended thinking after turn 1. Dispatch before tenant/budget
        # governance so create_chat_completion's own gate runs once. Forward
        # response_metadata because it also carries shared trace diagnostics.
        if self.use_chat_completions:
            return await self.service.create_chat_completion(
                messages=self.messages,
                model=self.requested_model,
                temperature=self.temperature,
                stream=self.stream,
                tools=self.tools,
                tool_choice=self.tool_choice,
                response_format=self.response_format,
                max_tokens=self.max_tokens,
                top_p=self.top_p,
                frequency_penalty=self.frequency_penalty,
                presence_penalty=self.presence_penalty,
                verbosity=self.verbosity,
                stop=self.stop,
                seed=self.seed,
                context=self.context,
                history_windowed=self.history_windowed,
                reasoning=self.reasoning,
                include_reasoning=self.include_reasoning,
                thinking_history=self.thinking_history,
                show_reasoning=self.show_reasoning,
                tenant_id=self.tenant_id,
                service_tier=self.service_tier,
                usage_event_key=self.initial_usage_event_key,
                allow_model_policy_fallback=False,
                require_vision_model=False,
                request_timeout=self.effective_request_timeout,
                _resolved_model=self.resolved_model,
                response_metadata=self.response_metadata,
                _retry_stream_open=self._retry_stream_open,
            )

        self.target_spec = get_model_spec(self.target_model)

        # Native Responses API path only (other providers returned above via
        # create_chat_completion, which owns its own key). Resolve the usage-event
        # idempotency key once here so the usage event and the request snapshot
        # share it across the stream / non-stream / error paths below.
        self.usage_event_key = resolve_usage_event_key(self.initial_usage_event_key)

        await self._build_parameters()

        await self._prepare_accounting()

        self.llmobs_span_handle: LLMObsSpanHandle | None = None
        self._resp_span_cm = None
        logger.info(
            f"Starting responses-api request to '{self.target_model}' (reasoning={self.reasoning_param})",
            event="llm.request.started",
            data={
                "model": self.target_model,
                "provider": get_model_provider(self.target_model),
                "operation": "responses_api",
                "tool_choice": self.params.get("tool_choice"),
                **self.tool_catalog_diagnostics,
            },
        )

        if not self.stream:
            return await self._complete()

        return await self._stream()

    async def _open_responses_stream(self) -> Any:
        from agentflow_core.llm.providers.litellm_transport import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only when a Responses request is sent
            send_response,
            shared_request_client,
        )

        self.provider_attempt_number += 1
        provider_event_key = attempt_usage_event_key(self.usage_event_key, self.provider_attempt_number)
        provider_started = False
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None
        # One open attempt; slot scoped to this ``async with``.
        # ``num_retries=0`` disables litellm's internal retry so
        # this is the single retry owner (jittered, no stacking);
        # on a transient open failure the slot is released by
        # ``_llm_stream_slot``'s ``finally`` *before* the retry
        # layer's backoff.
        async with self.service._llm_stream_slot(self.tenant_id, response_metadata=self.diagnostics) as _slot:
            with (
                capture_request_timing() as wire_timing,
                _diagnostic_span(
                    self.diagnostics,
                    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
                    "open_provider_stream",
                    "Open provider stream",
                    input_data={"operation": "responses_api", "model": self.target_model},
                ) as open_span,
            ):
                responses_http_client = shared_request_client(
                    path="responses_api",
                )
                try:
                    request_params, provider_dispatch_attempt = await self.prepare_response_attempt(provider_event_key)
                    self.provider_dispatch_attempt_for_failure = provider_dispatch_attempt
                    root_turn_authority.check_current_root_turn()
                    provider_started = True
                    raw_stream = await send_response(request_params, client=responses_http_client)
                    raw_stream = await _prime_async_stream(raw_stream)
                    _record_provider_open_timing(open_span, wire_timing)
                except (asyncio.CancelledError, Exception) as exc:
                    self.provider_failure_recorded = True
                    await self.ledger.record_attempt_failure(
                        usage_event_key=provider_event_key,
                        error_type=type(exc).__name__,
                        stream=True,
                        reasoning_effort=self.sent_reasoning_effort,
                        provider_started=provider_started,
                        no_spend_proven=provider_rejection_proves_no_spend(exc),
                        provider_dispatch_attempt=provider_dispatch_attempt,
                    )
                    raise

            self.request_duration = llm_clock().perf_counter() - self.request_start
            logger.info(
                f"Responses API stream opened for '{self.target_model}' in {self.request_duration:.3f}s",
            )

            _emit_stream_open_metrics(self._resp_span, model=self.target_model, duration=self.request_duration)

            slot_stream = _slot.attach(raw_stream)
            expected_tool_names = _tool_names_from_response_tools(self.params.get("tools"))
            responses_event_heartbeat = _ResponsesEventHeartbeat()
            request_tools = request_params.get("tools")
            function_tools_only = request_tools is None or (
                isinstance(request_tools, list)
                and all(isinstance(tool, dict) and tool.get("type") == "function" for tool in request_tools)
            )
            adapted = self.service._adapt_responses_stream(
                slot_stream,
                self.response_metadata,
                expected_tool_names=expected_tool_names,
                model=self.target_model,
                responses_event_heartbeat=responses_event_heartbeat,
                allow_pre_output_eof_retry=function_tools_only,
            )
            metrics_stream = self.service._wrap_stream_with_metrics(
                adapted,
                self.messages,
                self.target_model,
                self.context,
                self.stream,
                self.request_start,
                reasoning_fields=self.reasoning_fields,
                response_metadata=self.diagnostics,
                span=self._resp_span,
                span_cm=self._resp_span_cm,
                llmobs_span=self.llmobs_span_handle,
                llmobs_input_data=self.llmobs_input_data,
                llmobs_model_provider=self.llmobs_model_provider,
                llmobs_reasoning_summary=self.reasoning_summary or self.response_metadata.get("reasoning_summary"),
                tenant_id=self.tenant_id,
                service_tier=self.effective_service_tier,
                responses_event_heartbeat=responses_event_heartbeat,
                provider_accepted=raw_stream.provider_accepted,
                usage_event_key=provider_event_key,
                provider_dispatch_attempt=provider_dispatch_attempt,
                charge_plan=self.provider_charge_plan,
                requested_model=self.model,
                stream_cleanup=slot_stream,
            )

            async def _cleanup_unstarted_responses_stream() -> None:
                self.provider_failure_recorded = True
                await _finish_unstarted_stream(
                    metrics_stream=metrics_stream,
                    slot_stream=slot_stream,
                    span_cm=self._resp_span_cm,
                    llmobs_span_handle=self.llmobs_span_handle,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                    record_unconsumed=lambda: self.ledger.record_unconsumed_stream(
                        usage_event_key=provider_event_key,
                        reasoning_effort=self.sent_reasoning_effort,
                        provider_dispatch_attempt=provider_dispatch_attempt,
                    ),
                )

            return _ManagedStream(
                metrics_stream,
                slot_stream,
                on_unstarted_close=_cleanup_unstarted_responses_stream,
            )

    async def _resolve_model(self) -> None:
        self.target_model = self.model
        self.effective_request_timeout, self.tenant_id, self.response_metadata = self.service._begin_provider_request(
            self.target_model,
            tenant_id=self.tenant_id,
            response_metadata=self.initial_metadata,
            request_timeout=self.request_timeout,
        )

        # Diagnostics add private keys to the same mapping the caller reads after streaming.
        self.diagnostics = cast(dict[str, Any], self.response_metadata)
        request_setup_span = _start_diagnostic_span(
            self.diagnostics,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "provider_request_setup",
            "Prepare provider request",
            input_data={"requested_model": self.target_model, "stream": self.stream},
        )
        try:
            self.requested_model = self.target_model
            self.resolved_model = await _resolve_request_model(
                requested_model=self.target_model,
                tenant_id=self.tenant_id,
                resolved_model=self._resolved_model,
                tools=self.tools,
                response_format=self.response_format,
                allow_model_policy_fallback=self.allow_model_policy_fallback,
                require_vision_model=self.require_vision_model,
                response_metadata=self.diagnostics,
            )

            self.target_model = self.resolved_model.model
            if self.thinking_history is not None:
                validate_thinking_history(self.thinking_history, self.target_model)
            self.target_spec = get_model_spec(self.target_model)
            self.use_chat_completions = not self.service._uses_responses_transport(self.target_model)
            if self.compact and (
                self.stream or self.target_spec is None or self.target_spec.native_compaction == "none"
            ):
                raise ValueError(f"Model '{self.target_model}' has no non-stream native compaction")
            if self.compact and self.max_tokens is not None:
                raise ValueError("compact=True takes no max_tokens; the model's published maximum output bounds it")
            if not self.use_chat_completions:
                if self.top_p is not None and supports_top_p(self.target_model):
                    validate_top_p_value(self.target_model, self.top_p, field_name="request")
                self.reasoning_config, self.reasoning_decision = _request_reasoning(
                    self.target_model, get_model_spec(self.target_model), self.reasoning, self.include_reasoning
                )
                self.effective_service_tier = service_tier_for_model(self.service_tier, self.target_model)
                _set_diagnostic_fields(
                    self.diagnostics,
                    _PREPARE_MODEL_STREAM_DIAGNOSTIC,
                    operation="responses_compact" if self.compact else "responses_api",
                    requested_model=self.requested_model,
                    effective_model=self.target_model,
                    model_provider=get_model_provider(self.target_model),
                    service_tier=self.effective_service_tier,
                    stream=self.stream,
                    reasoning_mode=self.reasoning_config.mode,
                    reasoning_decision=self.reasoning_decision.reason,
                )
                _validate_tool_support(self.target_model, self.tools)
                self.tool_catalog_diagnostics = _tool_catalog_diagnostics(self.tools)
        except BaseException as exc:
            _finish_diagnostic_span(request_setup_span, success=False, error=exc)
            raise
        _finish_diagnostic_span(
            request_setup_span,
            result={"effective_model": self.target_model, "chat_completions": self.use_chat_completions},
        )

    async def _build_parameters(self) -> None:
        self.normalized_messages, self.credential_params = await _prepare_dispatch_messages(
            self.messages,
            model=self.target_model,
            tenant_id=self.tenant_id,
            tools=self.tools,
            response_metadata=self.diagnostics,
            responses=True,
            credential_mode=self.resolved_model.policy.mode if self.tenant_id else "active",
        )

        with _diagnostic_span(
            self.diagnostics,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "input_tool_conversion",
            "Input/tool conversion",
            input_data={"message_count": len(self.messages), "tool_count": len(self.tools or [])},
        ) as conversion_span:
            api_input = messages_to_responses_input(self.normalized_messages, model=self.target_model)

            # Strip internal cache/runtime sidecars so no provider receives internal keys.
            api_input = _strip_system_cache_breakpoint_offset(api_input)
            api_input = _strip_runtime_context_marker(api_input)

            self.params: dict[str, Any] = {
                "model": self.target_model,
                "input": api_input,
                "stream": self.stream,
                "timeout": self.effective_request_timeout,
            }
            if self.temperature is not None:
                self.temperature = _dispatch_temperature(self.target_model, self.temperature)

            spec = get_model_spec(self.target_model)
            supported_sampling_params = spec.supported_sampling_params if spec is not None else frozenset()
            has_variable_temperature = spec is None or spec.min_temperature != spec.max_temperature
            if self.temperature is not None and has_variable_temperature and "temperature" in supported_sampling_params:
                self.params["temperature"] = self.temperature

            effective_sampling_params = {
                param_name: value
                for param_name, value in {
                    "top_p": self.top_p,
                    "frequency_penalty": self.frequency_penalty,
                    "presence_penalty": self.presence_penalty,
                }.items()
                if value is not None and param_name in supported_sampling_params
            }
            for param_name, value in {
                "temperature": self.temperature,
                "top_p": self.top_p,
                "frequency_penalty": self.frequency_penalty,
                "presence_penalty": self.presence_penalty,
            }.items():
                if value is not None and param_name not in supported_sampling_params:
                    _record_sampling_param_omission(
                        model_name=self.target_model,
                        param_name=param_name,
                        response_metadata=self.diagnostics,
                    )

            if self.tools:
                self.params["tools"] = tools_to_responses_format(self.tools)
                if self.tool_choice is not None:
                    self.params["tool_choice"] = responses_tool_choice(self.tool_choice)

            if self.max_tokens is None:
                self.max_tokens = model_max_output_tokens(self.target_model)
            self.params.update(
                _optional_generation_params(
                    max_tokens=self.max_tokens,
                    top_p=effective_sampling_params.get("top_p"),
                    frequency_penalty=effective_sampling_params.get("frequency_penalty"),
                    presence_penalty=effective_sampling_params.get("presence_penalty"),
                    stop=self.stop,
                    seed=self.seed,
                    max_tokens_key="max_output_tokens",
                )
            )

            text_params: dict[str, Any] = {}
            if self.response_format is not None:
                validate_model_response_format(self.target_model, self.response_format)
                text_params["format"] = to_responses_text_format(self.response_format)
                if self.response_format["type"] == "json_object":
                    # OpenAI checks the input messages, including on chained requests.
                    self.params["input"] = [
                        {"role": "developer", "content": JSON_OBJECT_INSTRUCTION},
                        *api_input,
                    ]
            mapped_verbosity = map_text_verbosity_for_model(self.verbosity, self.target_model)
            if mapped_verbosity is not None:
                text_params["verbosity"] = mapped_verbosity
            if text_params:
                self.params["text"] = text_params

            if self.effective_service_tier is not None:
                self.params["service_tier"] = self.effective_service_tier

            # Requests are _owner-contained; the provider never keeps a response.
            self.params["store"] = False

            self.prompt_cache_key = apply_prompt_cache_routing(
                self.params,
                model=self.target_model,
                tenant_id=self.tenant_id,
                agent_name=get_agent_name(),
                conversation_id=_resolve_usage_conversation_id(self.context),
            )

            # Only catalog models with a known spec use the Responses transport.
            assert self.target_spec is not None
            if self.reasoning_decision.dispatch_effort is not None:
                effective_summary = "auto" if self.reasoning_summary is None else self.reasoning_summary
                if effective_summary not in {"auto", "concise", "detailed"}:
                    raise ValueError("reasoning_summary must be auto, concise, or detailed")
                effective_effort = self.reasoning_decision.dispatch_effort
                reasoning_params = {"effort": effective_effort}
                if self.target_spec.reasoning_display == "summary":
                    reasoning_params["summary"] = effective_summary
                self.params["reasoning"] = reasoning_params
            # A reasoning model returns its reasoning as encrypted items the
            # agent stores and replays verbatim on later full-history requests
            # (``_messages_to_responses_input``). No reasoning is requested from
            # a model that does not reason or whose reasoning is turned off.
            if (
                self.target_spec.reasoning_artifact == "encrypted_item"
                and provider_reasoning_effort(self.params) != "none"
            ):
                self.params["include"] = ["reasoning.encrypted_content"]
            if conversion_span is not None:
                conversion_span["result"] = {
                    "message_count": len(self.normalized_messages),
                    "input_item_count": len(api_input) if isinstance(api_input, list) else 1,
                    "tool_count": len(self.params.get("tools", []) or []),
                    "has_response_format": self.response_format is not None,
                    "reasoning_mode": self.reasoning_config.mode,
                    "reasoning_decision": self.reasoning_decision.reason,
                    "reasoning_effort": provider_reasoning_effort(self.params),
                }

    async def _prepare_accounting(self) -> None:
        if self.compact:
            self.params = {
                key: self.params[key] for key in ("model", "input", "tools", "timeout") if key in self.params
            }
        _bind_request_credentials(self.credential_params, self.params, self.diagnostics)
        if self.prompt_cache_key is not None and extract_provider(self.target_model, default=None) == "xai":
            self.params["prompt_cache_key"] = self.prompt_cache_key
        self.provider_charge_plan = await _capture_chat_charge_plan(
            model=self.target_model,
            credentials=self.credential_params,
            tenant_id=self.tenant_id,
            params=self.params,
            input_field="input",
            service_tier=self.effective_service_tier,
            native_compaction=self.compact,
        )
        # The snapshot blobs store the *pre-transformation* arrays this function
        # was handed; the wire payload below is what actually went to the
        # provider, after the Responses-API input and tool
        # transformations. They are different bytes, so this is the only
        # record of the real request -- keep it whole; the snapshot removes
        # its credential fields.
        self.retained_parameters = dispatched_generation_parameters(
            self.params,
            model=self.target_model,
            max_tokens=self.params.get("max_output_tokens"),
            response_format=self.response_format,
        )

        self.params["drop_params"] = False

        self.request_start = llm_clock().perf_counter()
        self.reasoning_param = self.params.get("reasoning")
        self.sent_reasoning_effort = provider_reasoning_effort(self.params)
        self.reasoning_fields = _reasoning_intent_fields(self.reasoning_config, self.sent_reasoning_effort)
        self.ledger = _request_ledger(
            tenant_id=self.tenant_id,
            context=self.context,
            model=self.target_model,
            requested_model=self.model,
            operation="responses_compact" if self.compact else "responses_api",
            service_tier=self.effective_service_tier,
            charge_plan=self.provider_charge_plan,
            metadata=self.reasoning_fields,
            request_start=self.request_start,
        )

        _set_diagnostic_fields(
            self.diagnostics,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            reasoning_mode=self.reasoning_config.mode,
            reasoning_decision=self.reasoning_decision.reason,
            reasoning_effort=self.sent_reasoning_effort,
            max_output_tokens=self.max_tokens,
        )
        self.llmobs_model_provider, self.llmobs_prompt, self.llmobs_input_data, self.llmobs_tags = _llmobs_setup(
            target_model=self.target_model,
            normalized_messages=self.normalized_messages,
            stream=self.stream,
            tool_choice=self.tool_choice,
            tools=self.tools,
            reasoning_effort=self.sent_reasoning_effort,
            reasoning_summary=self.reasoning_summary,
            tag_operation="responses_compact" if self.compact else "responses_api",
        )
        self.llmobs_tags.update(_reasoning_span_tags(self.reasoning_fields))
        _set_diagnostic_fields(
            self.diagnostics,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            effective_model=self.target_model,
            service_tier=self.effective_service_tier,
            prompt_cache_key=self.prompt_cache_key,
            reasoning_mode=self.reasoning_config.mode,
            reasoning_decision=self.reasoning_decision.reason,
            reasoning_effort=self.sent_reasoning_effort,
            reasoning=self.reasoning_param,
            tool_count=len(self.params.get("tools", []) or []),
        )

    def _report_completion(self) -> None:
        self._resp_span.set_tag("llm.completion_seconds", self.request_duration)
        self._resp_span.set_tag("llm.input_tokens", self.input_tokens)
        self._resp_span.set_tag("llm.output_tokens", self.output_tokens)
        self._resp_span.set_tag("llm.reasoning_tokens", self.reasoning_tokens)
        if self.total_cost is not None:
            self._resp_span.set_tag("llm.cost", self.total_cost)

        histograms: dict[str, float] = {
            "llm.completion_seconds": self.request_duration,
            "llm.input_tokens": self.input_tokens,
            "llm.output_tokens": self.output_tokens,
            "llm.cache_read_tokens": self.cache_read_tokens,
            "llm.cache_creation_tokens": self.cache_creation_tokens,
        }
        if self.total_cost is not None:
            histograms["llm.cost"] = float(self.total_cost)
        if self.input_tokens > 0:
            histograms["llm.cache_hit_ratio"] = self.cache_read_tokens / self.input_tokens
        _emit_llm_histograms_async(model=self.target_model, histograms=histograms, counters={"llm.calls": 1})
        if _supports_anthropic_prompt_cache(self.target_model):
            _emit_anthropic_cache_metric(self.target_model, self.cache_read_tokens, self.cache_creation_tokens)

        if self.llmobs_span_handle is not None:
            try:
                llmobs.annotate_llmobs_span(
                    span=self.llmobs_span_handle.span,
                    input_data=self.llmobs_input_data,
                    output_data=llmobs.build_output_data(
                        content=None,
                        reasoning_summary=self.reasoning_summary or self.response_metadata.get("reasoning_summary"),
                        tool_calls=None,
                    ),
                    metadata={
                        "model_name": self.target_model,
                        "model_provider": self.llmobs_model_provider,
                        "operation": "responses_api",
                        **self.reasoning_fields,
                    },
                    metrics=llmobs.build_metrics(
                        input_tokens=self.input_tokens,
                        output_tokens=self.output_tokens,
                        reasoning_tokens=self.reasoning_tokens,
                        total_cost=self.total_cost,
                        input_cost=self.input_cost,
                        output_cost=self.output_cost,
                    ),
                    tags=self.llmobs_tags,
                )
            finally:
                llmobs.finish_llm_span(self.llmobs_span_handle)
                self.llmobs_span_handle = None

    async def _complete(self):
        from agentflow_core.llm.providers.litellm_transport import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only when a Responses request is sent
            send_response,
            shared_request_client,
        )

        with _redacted_provider_span(
            "llm.response", resource=self.target_model, tags=self.llmobs_tags
        ) as self._resp_span:
            usage_committed = False
            provider_started = False
            provider_dispatch_attempt: ProviderDispatchAttempt | None = None
            result: Any | None = None
            try:
                await self.admit(
                    self.tenant_id,
                    response_metadata=self.response_metadata,
                )
                with llmobs.annotation_context(prompt=self.llmobs_prompt):
                    self.llmobs_span_handle = self.start_request_observation()
                    async with self.service._provider_capacity.slot(self.tenant_id):
                        responses_http_client = shared_request_client(
                            path="responses_api",
                        )
                        request_params, provider_dispatch_attempt = await self.prepare_response_attempt(
                            self.usage_event_key
                        )
                        root_turn_authority.check_current_root_turn()
                        provider_started = True
                        result = await send_response(
                            request_params, client=responses_http_client, **({"compact": True} if self.compact else {})
                        )

                self.request_duration = llm_clock().perf_counter() - self.request_start
                if self.compact:
                    self.response_metadata["compaction_output"] = _compaction_output(result)
                else:
                    expected_tool_names = _tool_names_from_response_tools(self.params.get("tools"))
                    _assert_responses_nonstream_output_contract(
                        result,
                        enabled_tool_names=expected_tool_names,
                        model=self.target_model,
                    )
                response_id = usage_field(result, "id")
                if response_id:
                    self.response_metadata["response_id"] = response_id
                self.service._extract_reasoning_from_output(usage_field(result, "output") or [], self.response_metadata)

                usage_committed = True
                usage = await self.ledger.settle_receipt(
                    result,
                    duration_ms=int(self.request_duration * 1000),
                    usage_event_key=self.usage_event_key,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                )
                self.input_tokens, self.output_tokens = usage.input_tokens, usage.output_tokens
                self.cache_read_tokens, self.cache_creation_tokens = (
                    usage.cache_read_tokens,
                    usage.cache_creation_tokens,
                )
                self.reasoning_tokens = usage.reasoning_tokens
                self.input_cost = usage.input_cost
                self.output_cost = usage.output_cost
                self.total_cost = usage.total_cost
                if usage.actual_service_tier is not None:
                    self.response_metadata["service_tier"] = usage.actual_service_tier

                self.service._record_nonstream_context_metrics(
                    self.context,
                    model=self.target_model,
                    requested_model=self.model,
                    usage=usage,
                    cost=self.total_cost or 0.0,
                    total_cost_usd=_decimal_cost(self.total_cost or 0),
                    reasoning_effort=self.sent_reasoning_effort,
                    label="non-stream-responses",
                )

                self._report_completion()

                return result
            except LLMUsageAccountingError as e:
                await _record_dispatched_charge_unknown(provider_dispatch_attempt, e)
                redacted_exc_info = _redacted_provider_exc_info(e)
                if self.llmobs_span_handle is not None:
                    llmobs.finish_llm_span(self.llmobs_span_handle, exc_info=redacted_exc_info)
                raise
            except (asyncio.CancelledError, Exception) as e:
                redacted_exc_info = _redacted_provider_exc_info(e)
                if self.llmobs_span_handle is not None:
                    llmobs.finish_llm_span(self.llmobs_span_handle, exc_info=redacted_exc_info)
                await self.ledger.record_failed_request(
                    e,
                    result=result,
                    usage_committed=usage_committed,
                    provider_started=provider_started,
                    usage_event_key=self.usage_event_key,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                    reasoning_effort=self.sent_reasoning_effort,
                )
                e.add_note(f"Responses API non-stream request failed for '{self.target_model}'")
                raise

    async def _stream(self):
        self.provider_attempt_number = 0
        self.provider_failure_recorded = False
        self.provider_dispatch_attempt_for_failure: ProviderDispatchAttempt | None = None
        try:
            await self.admit(
                self.tenant_id,
                response_metadata=self.response_metadata,
            )
            self._resp_span_cm = tracing.start_span(
                "llm.response",
                resource=self.target_model,
                tags=self.llmobs_tags,
            )
            self._resp_span = self._resp_span_cm.__enter__()
            with llmobs.annotation_context(prompt=self.llmobs_prompt):
                self.llmobs_span_handle = self.start_request_observation()

                return await self.service._open_stream_with_retry(
                    self._open_responses_stream,
                    response_metadata=self.diagnostics,
                    retry=self._retry_stream_open,
                )
        except LLMUsageAccountingError as e:
            redacted_exc_info = _redacted_provider_exc_info(e)
            if self.llmobs_span_handle is not None:
                llmobs.finish_llm_span(self.llmobs_span_handle, exc_info=redacted_exc_info)
            raise
        except (asyncio.CancelledError, Exception) as e:
            redacted_exc_info = _redacted_provider_exc_info(e)
            if self._resp_span_cm is not None:
                with contextlib.suppress(Exception):
                    self._resp_span_cm.__exit__(*redacted_exc_info)
            if self.llmobs_span_handle is not None:
                llmobs.finish_llm_span(self.llmobs_span_handle, exc_info=redacted_exc_info)
            if not self.provider_failure_recorded:
                self.provider_failure_recorded = True
                await self.ledger.record_attempt_failure(
                    usage_event_key=self.usage_event_key,
                    error_type=type(e).__name__,
                    stream=True,
                    reasoning_effort=self.sent_reasoning_effort,
                    provider_started=self.provider_dispatch_attempt_for_failure is not None,
                    no_spend_proven=provider_rejection_proves_no_spend(e),
                    provider_dispatch_attempt=self.provider_dispatch_attempt_for_failure,
                )
            e.add_note(f"Responses API request failed for '{self.target_model}'")
            raise

    async def prepare_response_attempt(self, event_key: str) -> tuple[dict[str, Any], ProviderDispatchAttempt]:
        request_params = dict(self.params)
        request_id = attach_provider_request_correlation(request_params, self.target_model)
        # Capture the provider request before provider output can advance the
        # conversation. The snapshot is durable for root and delegated calls.
        with _diagnostic_span(
            self.diagnostics,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "record_llm_request_snapshot",
            "Record LLM request snapshot",
        ):
            await request_capture.record_llm_request_snapshot(
                tenant_id=self.tenant_id,
                context=self.context,
                usage_event_key=event_key,
                messages=self.messages,
                tools=self.tools,
                params={
                    "api": "responses",
                    **self.retained_parameters,
                    "stream": self.stream,
                    "reasoning": self.reasoning_param,
                    "reasoning_effort": self.sent_reasoning_effort,
                    "tool_choice": self.params.get("tool_choice"),
                    "service_tier": self.effective_service_tier,
                    "response_format": self.response_format,
                    "history_windowed": self.history_windowed,
                },
                provider_request=request_params,
            )

        attempt = await dispatch_admission.arm_provider_dispatch_accounting(
            context=self.context,
            tenant_id=self.tenant_id,
            model=self.target_model,
            usage_event_key=event_key,
            operation="responses_compact" if self.compact else "responses_api",
            provider_request_id=request_id,
            charge_plan=self.provider_charge_plan,
            # Charge the full history, while keeping admission-only fields off the provider wire.
            request_params={
                **request_params,
                "messages": self.normalized_messages,
                "tools": self.tools or [],
                **({"max_output_tokens": self.max_tokens} if self.compact else {}),
            },
            requested_model_name=self.model,
            resolved_model_name=self.target_model,
        )
        return request_params, attempt

    def start_request_observation(self) -> LLMObsSpanHandle:
        return llmobs.start_llm_span(
            name="llm",
            ml_app=llmobs.resolve_ml_app(use_service_fallback=False),
            model_name=self.target_model,
            model_provider=self.llmobs_model_provider,
            input_data=self.llmobs_input_data,
            metadata={
                "model_name": self.target_model,
                "model_provider": self.llmobs_model_provider,
                "stream": self.stream,
                "operation": "responses_api",
            },
            tags=self.llmobs_tags,
        )
