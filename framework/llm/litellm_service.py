"""
LiteLLM Service Implementation

Drop-in replacement for OpenAICompletionService that supports 100+ LLM providers
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, cast

import litellm

from config.settings import (
    DEFAULT_CHAT_REASONING_EFFORT,
    DEFAULT_ENABLE_SEMANTIC_CACHE,
    LITELLM_BUDGET_DURATION,
    LITELLM_MAX_BUDGET,
)
from framework.logging.enhanced_logger import get_logger
from framework.llm.model_registry import get_model_context_window, map_reasoning_effort_for_model
from framework.services.tenant_llm_service import TenantLLMService
from types import SimpleNamespace

logger = get_logger()

# ============================================================================
# LITELLM SHIM
# ============================================================================
#
# LiteLLM's runtime surface is broader than its type stubs. Use a thin shim so
# type-checkers don't block valid runtime usage.

_litellm_any = cast(Any, litellm)


def _litellm_token_counter(
    *, model: str, messages: list[dict] | None = None, text: str | None = None
) -> int:
    fn = getattr(_litellm_any, "token_counter", None)
    if not callable(fn):
        raise RuntimeError("LiteLLM token_counter is unavailable")
    if messages is not None:
        return int(cast(Any, fn(model=model, messages=messages)))
    return int(cast(Any, fn(model=model, text=text or "")))


def _litellm_completion_cost(*, completion_response: Any, model: str) -> float:
    fn = getattr(_litellm_any, "completion_cost", None)
    if not callable(fn):
        raise RuntimeError("LiteLLM completion_cost is unavailable")
    return float(cast(Any, fn(completion_response=completion_response, model=model)))


# ============================================================================
# PROMPT CACHING UTILITIES
# ============================================================================

def _create_usage_object(input_tokens: int, output_tokens: int, model: str) -> Any:
    """
    Create a minimal response object for LiteLLM cost calculation.
    """
    usage = SimpleNamespace(
        prompt_tokens=input_tokens,
        completion_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens
    )
    
    return SimpleNamespace(usage=usage)


def _mark_cacheable_messages(messages: list[dict]) -> list[dict]:
    """
    Mark system prompts and tool definitions as cacheable for LiteLLM prompt caching.
    This helps reduce latency for repeated requests with the same system context.
    """
    if not messages:
        return messages

    enhanced_messages = []
    for i, message in enumerate(messages):
        enhanced_msg = message.copy()
        role = message.get("role")
        if hasattr(role, "value"):
            role = role.value  # type: ignore

        # Mark ONLY the first system message as cacheable.
        if i == 0 and role == "system":
            enhanced_msg["cache_control"] = {"type": "ephemeral"}

        # Mark tool definitions as cacheable
        elif role == "user" and i == 0 and "tools" in str(message.get("content", "")).lower():
            enhanced_msg["cache_control"] = {"type": "ephemeral"}

        enhanced_messages.append(enhanced_msg)

    return enhanced_messages


@dataclass
class ModelConfiguration:
    """Model-specific parameter configuration"""

    model_pattern: str  # Pattern to match model name (e.g., "gpt-5", "claude-*")
    default_temperature: float = 0.0
    supported_temperatures: list[float] | None = None
    min_temperature: float = 0.0
    max_temperature: float = 2.0
    requires_temperature_1: bool = False
    notes: str = ""

    def __post_init__(self):
        if self.supported_temperatures is None:
            self.supported_temperatures = [self.default_temperature]


# Model-specific configurations
MODEL_CONFIGURATIONS = [
    # GPT-5 models require temperature=1.0
    ModelConfiguration(
        model_pattern="gpt-5*",
        default_temperature=1.0,
        supported_temperatures=[1.0],
        requires_temperature_1=True,
        notes="GPT-5 models only support temperature=1.0",
    ),
    # GPT-o3 models
    ModelConfiguration(
        model_pattern="o3*",
        default_temperature=1.0,
        supported_temperatures=[1.0],
        requires_temperature_1=True,
        notes="GPT-o3 models require temperature=1.0",
    ),
    # Claude models prefer higher temperatures for better performance
    ModelConfiguration(
        model_pattern="claude-*",
        default_temperature=0.7,
        min_temperature=0.0,
        max_temperature=1.0,
        notes="Claude models work best with temperature 0.7-1.0",
    ),
    # Grok models
    ModelConfiguration(
        model_pattern="grok*",
        default_temperature=0.7,
        min_temperature=0.0,
        max_temperature=1.0,
        notes="Grok models work well with moderate temperature",
    ),
    # Gemini models
    ModelConfiguration(
        model_pattern="gemini*",
        default_temperature=0.7,
        min_temperature=0.0,
        max_temperature=2.0,
        notes="Gemini models support full temperature range",
    ),
    # Default configuration for all other models
    ModelConfiguration(
        model_pattern="*",
        default_temperature=0.0,
        min_temperature=0.0,
        max_temperature=2.0,
        notes="Default configuration for unspecified models",
    ),
]


def get_model_configuration(model_name: str) -> ModelConfiguration:
    """Get the appropriate configuration for a given model"""
    # Remove provider prefix if present (e.g., "openai/gpt-5" -> "gpt-5")
    model_base = model_name.split("/")[-1] if "/" in model_name else model_name

    for config in MODEL_CONFIGURATIONS:
        if fnmatch.fnmatch(model_base, config.model_pattern):
            return config

    # Return default configuration if no match
    return MODEL_CONFIGURATIONS[-1]


def normalize_llm_parameters(model_name: str, **params) -> dict[str, Any]:
    """Normalize LLM parameters based on model-specific requirements"""
    config = get_model_configuration(model_name)
    normalized = dict(params)

    # Handle temperature
    if "temperature" in normalized:
        temp = normalized["temperature"]

        # Check if temperature override should be bypassed
        bypass_override = params.get("_bypass_temperature_override", False)

        # If model requires temperature=1.0 and not bypassing override, enforce it
        if config.requires_temperature_1 and not bypass_override:
            if temp != 1.0:
                logger.info(f"Model {model_name} requires temperature=1.0, overriding from {temp}")
                normalized["temperature"] = 1.0
        else:
            # Clamp temperature to valid range (unless bypassing)
            if not bypass_override:
                normalized["temperature"] = max(config.min_temperature, min(config.max_temperature, temp))
            # If bypassing, keep the original temperature
    else:
        # Set default temperature if not specified
        normalized["temperature"] = config.default_temperature

    # Remove the bypass flag from final parameters
    normalized.pop("_bypass_temperature_override", None)

    return normalized


class LiteLLMService:
    """
    LiteLLM service implementation supporting 100+ LLM providers.

    Drop-in replacement for OpenAICompletionService with multi-provider support:
    - OpenAI: openai/gpt-4o, openai/gpt-3.5-turbo
    - Anthropic: anthropic/claude-3-5-sonnet-20241022
    - Google: vertex_ai/gemini-pro, gemini/gemini-pro
    - Azure: azure/gpt-4
    - AWS Bedrock: bedrock/anthropic.claude-v2
    - Ollama: ollama/llama2, ollama/codellama
    - And many more...
    """

    def __init__(
        self,
        default_model: str = "openai/gpt-4o",
        retry_attempts: int = 3,
        enable_token_counting: bool = True,
        enable_cost_tracking: bool = True,
        request_timeout: int = 60,
        enable_prompt_caching: bool = True,
        enable_overhead_monitoring: bool = True,
    ):
        """
        Initialize LiteLLM service.

        Args:
            default_model: Default model to use (e.g., "openai/gpt-4o")
            retry_attempts: Number of retry attempts (LiteLLM handles retry logic internally)
            enable_token_counting: Enable token counting
            enable_cost_tracking: Enable cost tracking
            request_timeout: Request timeout in seconds
            enable_prompt_caching: Enable LiteLLM prompt caching for system prompts
            enable_overhead_monitoring: Enable monitoring of LiteLLM processing overhead
        """
        self.default_model = default_model
        self.request_timeout = request_timeout

        # Configure LiteLLM settings
        _litellm_any.num_retries = retry_attempts
        _litellm_any.request_timeout = request_timeout
        
        # Set budget limits to prevent runaway costs
        _litellm_any.max_budget = LITELLM_MAX_BUDGET
        _litellm_any.budget_duration = LITELLM_BUDGET_DURATION
        logger.info(f"Budget limit: ${_litellm_any.max_budget} per {_litellm_any.budget_duration}")
        
        # Only enable verbose logging if explicitly requested
        if os.getenv("LITELLM_DEBUG", "0") == "1":
            _litellm_any.set_verbose = True

        # Token counting and cost tracking (via LiteLLM)
        self.enable_token_counting = enable_token_counting
        self.enable_cost_tracking = enable_cost_tracking
        self.enable_overhead_monitoring = enable_overhead_monitoring

        # Statistics tracking
        self.total_requests = 0
        self.total_tokens = 0
        self.total_cost = 0.0

        # Prompt caching configuration
        self.enable_prompt_caching = enable_prompt_caching
        
        # Tenant LLM service for multi-tenant API key management
        # Lazy initialization (only created when tenant_id is provided)
        self._tenant_llm_service = None
        
        if enable_prompt_caching:
            cache_cls = getattr(_litellm_any, "Cache", None)
            if callable(cache_cls):
                _litellm_any.cache = cache_cls()
            logger.info("Prompt caching enabled via LiteLLM")
        else:
            logger.info("Prompt caching disabled")
        
        # Semantic caching configuration (for completions, embeddings, rerank)
        enable_semantic_cache = os.getenv("LITELLM_SEMANTIC_CACHE", str(DEFAULT_ENABLE_SEMANTIC_CACHE)).lower() == "true"
        
        if enable_semantic_cache:
            try:
                # Use in-memory cache for simplicity (can upgrade to Redis/S3 later)
                enable_cache = getattr(_litellm_any, "enable_cache", None)
                if callable(enable_cache):
                    enable_cache(
                        type="local",  # In-memory cache (no Redis needed)
                        supported_call_types=[
                            "completion",
                            "acompletion",
                            "embedding",
                            "aembedding",
                            "rerank",
                            "arerank",
                        ],
                    )
            except Exception as e:
                logger.warning(f"Failed to enable semantic cache: {e}")

        logger.info(f"LiteLLMService initialized with model: {default_model}")

    def _calculate_usage_metrics_from_response(self, response, messages: list, model: str) -> dict[str, Any]:
        """Calculate usage metrics using LiteLLM's built-in functions."""

        # Use LiteLLM's accurate token counting and cost calculation
        if hasattr(response, "usage") and response.usage:
            input_tokens = response.usage.prompt_tokens or 0
            output_tokens = response.usage.completion_tokens or 0
            total_tokens = response.usage.total_tokens or (input_tokens + output_tokens)
        else:
            # Fallback to LiteLLM's token counter only if response lacks usage
            input_tokens = _litellm_token_counter(model=model, messages=messages) if messages else 0
            output_tokens = 0  # Can't determine without response
            total_tokens = input_tokens

        # Use LiteLLM's cost calculation - fail fast if this doesn't work
        cost = 0.0
        if self.enable_cost_tracking and response and model:
            try:
                cost = _litellm_completion_cost(completion_response=response, model=model)
            except Exception as e:
                logger.error(f"LiteLLM cost calculation failed for model '{model}': {e}")
                # Don't mask the issue - if cost calculation fails, we need to know why
                raise RuntimeError(f"Cost calculation failed for model '{model}': {e}") from e

        # Update running totals
        self.total_requests += 1
        if self.enable_token_counting:
            self.total_tokens += total_tokens
        if self.enable_cost_tracking:
            self.total_cost += cost

        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cost": cost,
            "model": model,
        }

    def get_usage_stats(self) -> dict[str, Any]:
        """Get usage statistics for this service instance."""
        return {
            "total_requests": self.total_requests,
            "total_tokens": self.total_tokens,
            "total_cost": self.total_cost,
            "avg_tokens_per_request": (self.total_tokens / self.total_requests if self.total_requests > 0 else 0),
            "avg_cost_per_request": (self.total_cost / self.total_requests if self.total_requests > 0 else 0.0),
            "token_counting_enabled": self.enable_token_counting,
            "cost_tracking_enabled": self.enable_cost_tracking,
            "default_model": self.default_model,
        }

    def reset_usage_stats(self):
        """Reset usage statistics."""
        self.total_requests = 0
        self.total_tokens = 0
        self.total_cost = 0.0
        logger.info("LiteLLM usage statistics reset")

    async def _wrap_stream_with_metrics(
        self,
        stream_generator,
        messages,
        model,
        context,
        request_start=None,
    ):
        """Wrap streaming response to calculate metrics and provide midstream fallback."""
        first_token_time = None
        stream_start = request_start or time.perf_counter()
        output_tokens = 0
        input_tokens_added = False
        input_cost_added = 0.0

        # Use LiteLLM's token counter for input tokens - much faster than our custom counting
        if self.enable_token_counting and messages:
            input_tokens = _litellm_token_counter(model=model, messages=messages)

            # Still need our logic for context window calculation
            context_window = get_model_context_window(model)
            base_usage_percentage = (input_tokens / context_window * 100.0) if context_window else None
        else:
            input_tokens = 0
            context_window = None
            base_usage_percentage = None

        # Wrap the generator to count tokens and add metrics incrementally
        try:
            async for chunk in stream_generator:
                # Track first token timing
                if first_token_time is None and chunk and hasattr(chunk, "choices") and chunk.choices:
                    first_token_time = time.perf_counter()
                    ttft = first_token_time - stream_start
                    logger.info(f"First token received in {ttft:.3f}s (TTFT: {ttft:.3f}s)")

                # Always yield the raw chunk through
                yield chunk

                # Add input tokens on first chunk (only once)
                if (
                    not input_tokens_added
                    and self.enable_token_counting
                    and input_tokens > 0
                    and context is not None
                    and hasattr(context, "add_llm_metrics")
                ):
                    # Use pre-calculated context window values
                    context_window_size = context_window
                    context_usage_percentage = base_usage_percentage

                    if self.enable_cost_tracking and model:
                        # Use LiteLLM's cost calculation for input tokens
                        # Create a temporary response object for input cost calculation
                        temp_response = _create_usage_object(input_tokens, 0, model)
                        input_cost = _litellm_completion_cost(
                            completion_response=temp_response, model=model
                        )
                        input_cost_added = input_cost
                        context.add_llm_metrics(
                            input_tokens,
                            0,
                            input_cost,
                            model,
                            context_window_size,
                            context_usage_percentage,
                        )
                    else:
                        context.add_llm_metrics(
                            input_tokens,
                            0,
                            0.0,
                            model,
                            context_window_size,
                            context_usage_percentage,
                        )
                    input_tokens_added = True

                # Count tokens in the chunk and update context immediately
                if (
                    hasattr(chunk, "choices")
                    and chunk.choices
                    and self.enable_token_counting
                    and context is not None
                    and hasattr(context, "add_llm_metrics")
                ):
                    choice = chunk.choices[0]
                    if (
                        hasattr(choice, "delta")
                        and choice.delta
                        and hasattr(choice.delta, "content")
                        and choice.delta.content
                    ):
                        # Use LiteLLM token counting for accurate streaming metrics
                        try:
                            token_count = _litellm_token_counter(
                                model=model, text=choice.delta.content
                            )
                        except Exception:
                            # If token counting fails for this chunk, estimate as 1 token
                            token_count = 1
                        
                        output_tokens += token_count
        except Exception as stream_error:
            # Streaming failed
            logger.error(f"Streaming failed for model '{model}': {stream_error}")
            raise RuntimeError(f"Streaming failed for model '{model}': {stream_error}") from stream_error

        # After streaming completes, calculate total cost and finalize metrics
        if context is not None and hasattr(context, "add_llm_metrics"):
            total_tokens_used = input_tokens + output_tokens
            
            # Calculate total cost using LiteLLM
            total_cost = 0.0
            if self.enable_cost_tracking and total_tokens_used > 0 and model:
                try:
                    response_obj = _create_usage_object(input_tokens, output_tokens, model)
                    total_cost = _litellm_completion_cost(
                        completion_response=response_obj, model=model
                    )
                except Exception as e:
                    logger.warning(f"Failed to calculate cost for streaming request: {e}")
            
            # Calculate context window usage
            context_window_size = None
            context_usage_percentage = None
            if self.enable_token_counting and context_window is not None:
                context_window_size = context_window
                context_usage_percentage = (total_tokens_used / context_window) * 100.0
            
            # Add final metrics to context WITHOUT double-counting input tokens/cost
            incremental_cost = total_cost - input_cost_added if self.enable_cost_tracking else 0.0
            context.add_llm_metrics(
                0,
                output_tokens,
                incremental_cost,
                model,
                context_window_size,
                context_usage_percentage,
            )
            
            # Add primary metrics for frontend
            try:
                context.add_custom_metric("primary_input_tokens", input_tokens)
                context.add_custom_metric("primary_output_tokens", output_tokens)
                context.add_custom_metric("primary_total_tokens", total_tokens_used)
                context.add_custom_metric("primary_model", model)
                if context_window_size:
                    context.add_custom_metric("primary_context_window_size", context_window_size)
                if context_usage_percentage:
                    context.add_custom_metric("primary_context_usage_percentage", context_usage_percentage)
            except Exception:
                pass

    async def create_chat_completion(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        context: Any | None = None,
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
    ) -> Any:
        """
        Create chat completions using LiteLLM with tenant-aware API key injection.

        Features:
        - Multi-tenant API key management
        - Prompt caching for system prompts and tool definitions
        - Token counting and cost tracking
        - Performance monitoring with overhead tracking

        Args:
            tenant_id: Optional tenant identifier for API key lookup

        Maintains exact same interface as OpenAICompletionService for drop-in replacement.
        """
        # Use provided model or fall back to default
        target_model = model or self.default_model
        
        # Validate model is provided
        if not target_model:
            raise ValueError("Model must be specified either as parameter or as default_model in LiteLLMCompletionService")

        # Apply prompt caching to messages (mark system prompts as cacheable)
        if self.enable_prompt_caching:
            messages = _mark_cacheable_messages(messages)

        # Normalize messages for provider compatibility (ensure roles are strings, drop unsupported fields)
        normalized_messages: list[dict[str, Any]] = []
        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                raise ValueError(f"Message {i} must be a dictionary, got {type(msg)}: {msg}")

            role = msg.get("role")
            if not role:
                raise ValueError(f"Message {i} missing required 'role' field: {msg}")

            # Convert Enum roles to plain strings
            if hasattr(role, "value"):
                role = role.value  # type: ignore

            if not isinstance(role, str):
                raise ValueError(f"Message {i} role must be string, got {type(role)}: {role}")

            # Shallow copy & set normalized role
            nm = dict(msg)
            nm["role"] = role

            # Universally avoid 'name' on non-user roles for provider compatibility
            if role != "user" and "name" in nm:
                nm.pop("name", None)

            normalized_messages.append(nm)

        # Convert to LiteLLM parameters
        litellm_params = {
            "model": target_model,
            "messages": normalized_messages,
            "temperature": temperature,
            "stream": stream,
            "timeout": self.request_timeout,
            "stream_timeout": 60 if stream else None,  # Timeout for first chunk in streaming
        }

        # Add optional parameters
        if tools:
            litellm_params["tools"] = tools
            litellm_params["tool_choice"] = tool_choice if tool_choice else "auto"

        if response_format:
            litellm_params["response_format"] = response_format
            # When requesting a JSON object, always add a deterministic system hint (no scanning).
            if response_format.get("type") == "json_object":
                litellm_params["messages"].insert(
                    0, {"role": "system", "content": "Return ONLY valid JSON."}
                )

        # Generation controls (only include if provided)
        if max_tokens is not None:
            litellm_params["max_tokens"] = max_tokens
        if top_p is not None:
            litellm_params["top_p"] = top_p
        if frequency_penalty is not None:
            litellm_params["frequency_penalty"] = frequency_penalty
        if presence_penalty is not None:
            litellm_params["presence_penalty"] = presence_penalty
        if stop is not None:
            litellm_params["stop"] = stop
        if seed is not None:
            litellm_params["seed"] = seed

        # Normalize parameters based on model-specific requirements
        litellm_params = normalize_llm_parameters(target_model, **litellm_params)

        # Add reasoning parameters with model-specific mapping
        if reasoning_effort is not None:
            effective_reasoning_effort = reasoning_effort
        else:
            effective_reasoning_effort = DEFAULT_CHAT_REASONING_EFFORT

        if effective_reasoning_effort is not None:
            # Map reasoning effort based on model capabilities via model registry
            mapped_effort = map_reasoning_effort_for_model(effective_reasoning_effort, target_model)
            
            if mapped_effort is not None:
                litellm_params["reasoning_effort"] = mapped_effort
        
        # Inject tenant-aware API key if tenant_id is provided
        if tenant_id:
            # Lazy init tenant service instance (import is at top of file)
            if self._tenant_llm_service is None:
                self._tenant_llm_service = TenantLLMService()
            
            # Extract provider from model (e.g., "openai/gpt-4o" -> "openai")
            provider = target_model.split('/')[0] if '/' in target_model else 'openai'
            
            # Get API key for this tenant/provider
            api_key = await self._tenant_llm_service.get_api_key(tenant_id, provider)
            if api_key:
                litellm_params["api_key"] = api_key
                logger.debug(f"Injected API key for tenant {tenant_id}, provider {provider}")
        
        # Configure LiteLLM to drop unsupported parameters instead of failing
        litellm_params["drop_params"] = True

        operation_type = "stream" if stream else "completion"
        request_start = time.perf_counter()

        reasoning_info = (
            f", reasoning_effort={effective_reasoning_effort or 'default'}" if effective_reasoning_effort else ""
        )
        tools_info = f", tools={len(litellm_params.get('tools', []))}" if litellm_params.get('tools') else ", tools=0"
        tool_choice_info = f", tool_choice={litellm_params.get('tool_choice', 'none')}"
        logger.info(
            f"Starting {operation_type} request to LiteLLM model '{target_model}' at {request_start:.3f}s with temperature {litellm_params.get('temperature', 'default')}{reasoning_info}{tools_info}{tool_choice_info}"
        )

        try:
            if stream:
                # For streaming, use litellm.acompletion
                result = await litellm.acompletion(**litellm_params)
            else:
                # For non-streaming, use litellm.acompletion (async)
                result = await litellm.acompletion(**litellm_params)

            request_end = time.perf_counter()
            request_duration = request_end - request_start
            logger.info(
                f"Successfully created {operation_type} with LiteLLM in {request_duration:.3f}s (TTFT: {request_duration:.3f}s)"
            )

            # Add metrics to context if available (same as OpenAI service)
            if stream:
                # Always wrap streaming to support metrics and midstream fallback
                return self._wrap_stream_with_metrics(
                    result,
                    messages,
                    target_model,
                    context,
                    request_start,
                )
            else:
                if context and hasattr(context, "add_llm_metrics"):
                    # Use LiteLLM's built-in metrics calculation
                    metrics = self._calculate_usage_metrics_from_response(result, messages, target_model)

                    # Calculate context window usage (still need our logic for this)
                    context_window_size = None
                    context_usage_percentage = None
                    if self.enable_token_counting and metrics["input_tokens"] > 0:
                        context_window = get_model_context_window(target_model)
                        if context_window is not None:
                            total_tokens_used = metrics["total_tokens"]
                            context_window_size = context_window
                            context_usage_percentage = (total_tokens_used / context_window) * 100.0

                    context.add_llm_metrics(
                        metrics["input_tokens"],
                        metrics["output_tokens"],
                        metrics["cost"],
                        target_model,
                        context_window_size,
                        context_usage_percentage,
                    )

                    # Add primary metrics for frontend consumption (same as OpenAI service)
                    try:
                        context.add_custom_metric("primary_input_tokens", metrics["input_tokens"])
                        context.add_custom_metric("primary_output_tokens", metrics["output_tokens"])
                        context.add_custom_metric("primary_total_tokens", metrics["total_tokens"])
                        context.add_custom_metric("primary_model", target_model)
                        if context_window_size is not None:
                            context.add_custom_metric("primary_context_window_size", context_window_size)
                        if context_usage_percentage is not None:
                            context.add_custom_metric(
                                "primary_context_usage_percentage",
                                context_usage_percentage,
                            )
                    except Exception:
                        pass

            # Monitor LiteLLM overhead from headers (conditionally)
            if self.enable_overhead_monitoring:
                self._monitor_overhead_header(result)

            return result

        except Exception as e:
            logger.error(f"LiteLLM {operation_type} failed with model '{target_model}': {e}")
            raise RuntimeError(f"LLM request failed for model '{target_model}': {e}") from e

    def _monitor_overhead_header(self, result: Any):
        """Monitor and log LiteLLM overhead duration from response headers."""
        try:
            overhead_ms = None
            
            # Try to access overhead header from response
            if hasattr(result, "headers"):
                overhead_ms = result.headers.get("x-litellm-overhead-duration-ms")
            elif hasattr(result, "_response") and hasattr(result._response, "headers"):
                overhead_ms = result._response.headers.get("x-litellm-overhead-duration-ms")
            
            if overhead_ms is not None:
                logger.debug(f"LiteLLM overhead: {float(overhead_ms):.1f}ms")
        except Exception:
            pass  # Don't fail the request if monitoring fails
    
    def get_cache_stats(self) -> Dict[str, Any]:
        """Get cache statistics."""
        return {
            "prompt_caching": {
                "status": "enabled" if self.enable_prompt_caching else "disabled",
                "description": "LiteLLM native caching for system prompts and tool definitions"
            },
            "overhead_monitoring": {
                "status": "enabled" if self.enable_overhead_monitoring else "disabled",
                "description": "Basic overhead tracking via response headers"
            }
        }
    
    async def create_batch_completion(
        self,
        message_sets: list[list[dict]],
        model: str,
        temperature: float,
        max_concurrent: int = 10,
        stream: bool = False,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Create multiple chat completions in parallel with concurrency control.
        
        Args:
            message_sets: List of message lists (one per item to process)
            model: Model to use for all completions
            temperature: Temperature for all completions
            max_concurrent: Maximum concurrent LLM calls (default: 10)
            stream: Whether to stream responses (default: False for batch)
            ... (all other params same as create_chat_completion)
            
        Returns:
            List of dicts
        """
        if not message_sets:
            return []
        
        if stream:
            logger.warning("Streaming not recommended for batch operations - using non-streaming mode")
            stream = False
        
        semaphore = asyncio.Semaphore(max_concurrent)
        
        async def process_single(messages: list[dict]) -> dict[str, Any]:
            """Process a single completion with error handling"""
            async with semaphore:
                try:
                    result: Any = await self.create_chat_completion(
                        messages=messages,
                        model=model,
                        temperature=temperature,
                        stream=stream,
                        tools=tools,
                        tool_choice=tool_choice,
                        response_format=response_format,
                        max_tokens=max_tokens,
                        top_p=top_p,
                        frequency_penalty=frequency_penalty,
                        presence_penalty=presence_penalty,
                        stop=stop,
                        seed=seed,
                        reasoning_effort=reasoning_effort,
                        tenant_id=tenant_id,
                    )
                    
                    # Extract content and usage
                    content: str | None = None
                    usage: dict | None = None
                    cost: float | None = None
                    
                    try:
                        if hasattr(result, "choices") and result.choices:
                            choice0 = result.choices[0]
                            if hasattr(choice0, "message") and hasattr(choice0.message, "content"):
                                content = choice0.message.content
                        elif isinstance(result, dict):
                            choices = result.get("choices", [])
                            if choices:
                                msg = choices[0].get("message", {})
                                content = msg.get("content", "")
                    except Exception:
                        content = None
                    
                    try:
                        usage_obj = getattr(result, "usage", None)
                        if usage_obj:
                            usage = {
                                "prompt_tokens": getattr(usage_obj, "prompt_tokens", None),
                                "completion_tokens": getattr(usage_obj, "completion_tokens", None),
                                "total_tokens": getattr(usage_obj, "total_tokens", None),
                            }
                            
                            # Calculate cost
                            if self.enable_cost_tracking:
                                try:
                                    cost = _litellm_completion_cost(
                                        completion_response=result, model=model
                                    )
                                except Exception:
                                    cost = None
                        elif isinstance(result, dict) and result.get("usage"):
                            usage = result.get("usage")
                    except Exception:
                        usage = None
                    
                    return {
                        "success": True,
                        "content": content,
                        "usage": usage,
                        "cost": cost,
                        "model": model,
                        "error": None
                    }
                
                except Exception as e:
                    logger.error(f"Batch completion item failed: {e}")
                    return {
                        "success": False,
                        "content": None,
                        "usage": None,
                        "cost": None,
                        "model": model,
                        "error": str(e)
                    }
        
        # Process all items in parallel with concurrency control
        tasks = [process_single(messages) for messages in message_sets]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # Convert any unexpected exceptions to error results
        final_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(f"Unexpected error in batch completion: {result}")
                final_results.append({
                    "success": False,
                    "content": None,
                    "usage": None,
                    "cost": None,
                    "model": model,
                    "error": f"Unexpected error: {str(result)}"
                })
            else:
                final_results.append(result)
        
        # Calculate aggregate stats
        total_succeeded = sum(1 for r in final_results if r["success"])
        total_failed = len(final_results) - total_succeeded
        total_cost = sum(r.get("cost", 0) or 0 for r in final_results)
        
        logger.info(
            f"Batch completion finished: {total_succeeded}/{len(message_sets)} succeeded, "
            f"{total_failed} failed, total_cost=${total_cost:.4f}"
        )
        
        return final_results
