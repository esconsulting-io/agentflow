"""
LiteLLM Service Implementation with Advanced Caching

Drop-in replacement for OpenAICompletionService that supports 100+ LLM providers
while maintaining the exact same interface and features. Includes:
- Prompt caching for system prompts and tool definitions
- Response caching for frequently repeated queries
- Performance monitoring with overhead tracking
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

import litellm

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams

logger = get_logger()


# ============================================================================
# CACHING INFRASTRUCTURE
# ============================================================================


class ResponseCache:
    """Thread-safe in-memory cache for LLM responses with TTL support."""

    def __init__(self, max_size: int = 1000, default_ttl: int = 3600):
        """
        Initialize response cache.

        Args:
            max_size: Maximum number of cached responses
            default_ttl: Default time-to-live in seconds (1 hour default)
        """
        self.max_size = max_size
        self.default_ttl = default_ttl
        self._cache: dict[str, dict[str, Any]] = {}
        self._access_times: dict[str, float] = {}
        self._lock = threading.RLock()  # Reentrant lock for thread safety

    def _generate_cache_key(
        self,
        messages: list,
        model: str,
        temperature: float,
        tools: list | None = None,
        **kwargs,
    ) -> str:
        """Generate a deterministic cache key for the request."""
        # Create a stable representation of the request
        cache_data = {
            "messages": messages,
            "model": model,
            "temperature": temperature,
            "tools": tools,
            # Include other relevant parameters that affect the response
            "reasoning_effort": kwargs.get("reasoning_effort"),
            "max_tokens": kwargs.get("max_tokens"),
        }

        # Convert to JSON string and hash
        cache_str = json.dumps(cache_data, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(cache_str.encode()).hexdigest()[:16]  # 16 char hash

    def get(
        self,
        messages: list,
        model: str,
        temperature: float,
        tools: list | None = None,
        **kwargs,
    ) -> Any | None:
        """Get cached response if available and not expired."""
        cache_key = self._generate_cache_key(messages, model, temperature, tools, **kwargs)

        with self._lock:
            if cache_key not in self._cache:
                return None

            cached_entry = self._cache[cache_key]
            current_time = time.time()

            # Check if expired
            if current_time > cached_entry["expires_at"]:
                del self._cache[cache_key]
                self._access_times.pop(cache_key, None)
                return None

            # Update access time
            self._access_times[cache_key] = current_time
            logger.debug(f"Cache HIT for key {cache_key}")
            return cached_entry["response"]

    def set(
        self,
        messages: list,
        model: str,
        temperature: float,
        response: Any,
        tools: list | None = None,
        ttl: int | None = None,
        **kwargs,
    ):
        """Cache a response with TTL."""
        cache_key = self._generate_cache_key(messages, model, temperature, tools, **kwargs)
        current_time = time.time()
        ttl = ttl or self.default_ttl

        with self._lock:
            # Evict old entries if at max size
            if len(self._cache) >= self.max_size:
                self._evict_oldest()

            self._cache[cache_key] = {
                "response": response,
                "expires_at": current_time + ttl,
                "created_at": current_time,
            }
            self._access_times[cache_key] = current_time
            logger.debug(f"Cache SET for key {cache_key} (TTL: {ttl}s)")

    def _evict_oldest(self):
        """Evict the least recently accessed entry."""
        if not self._access_times:
            return

        oldest_key = min(self._access_times.keys(), key=lambda k: self._access_times[k])
        self._cache.pop(oldest_key, None)
        self._access_times.pop(oldest_key, None)
        logger.debug(f"Evicted oldest cache entry: {oldest_key}")

    def clear(self):
        """Clear all cached responses."""
        with self._lock:
            self._cache.clear()
            self._access_times.clear()
            logger.info("Response cache cleared")

    def stats(self) -> dict[str, Any]:
        """Get cache statistics."""
        with self._lock:
            current_time = time.time()
            expired_count = sum(1 for entry in self._cache.values() if current_time > entry["expires_at"])

            return {
                "total_entries": len(self._cache),
                "expired_entries": expired_count,
                "active_entries": len(self._cache) - expired_count,
                "max_size": self.max_size,
                "default_ttl": self.default_ttl,
            }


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

        # Mark system messages as cacheable (they rarely change)
        if message.get("role") == "system":
            enhanced_msg["cache_control"] = {"type": "ephemeral"}
            logger.debug("Marked system message as cacheable for prompt caching")

        # Mark tool definitions as cacheable (they're stable per agent)
        elif message.get("role") == "user" and i == 0 and "tools" in str(message.get("content", "")).lower():
            enhanced_msg["cache_control"] = {"type": "ephemeral"}
            logger.debug("Marked tool definition message as cacheable")

        enhanced_messages.append(enhanced_msg)

    return enhanced_messages


@dataclass
class ModelConfiguration:
    """Model-specific parameter configuration"""

    model_pattern: str  # Pattern to match model name (e.g., "gpt-5", "claude-*")
    default_temperature: float = 0.0
    supported_temperatures: list[float] = None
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
        import fnmatch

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
        retry_attempts: int = 3,  # LiteLLM handles retry logic internally
        # Existing features from OpenAICompletionService
        enable_token_counting: bool = True,
        enable_cost_tracking: bool = True,
        # LiteLLM specific features
        request_timeout: int = 60,
        # Advanced caching features for performance optimization
        enable_response_caching: bool = True,
        cache_ttl: int = 3600,  # 1 hour default TTL
        cache_max_size: int = 1000,
        enable_prompt_caching: bool = True,  # LiteLLM prompt caching
        # Performance monitoring
        enable_overhead_monitoring: bool = True,  # Monitor LiteLLM processing overhead
    ):
        """
        Initialize LiteLLM service with advanced caching capabilities.

        Args:
            default_model: Default model to use (e.g., "openai/gpt-4o")
            retry_attempts: Number of retry attempts (LiteLLM handles retry logic internally)
            request_timeout: Request timeout in seconds
            enable_response_caching: Enable in-memory response caching
            cache_ttl: Cache time-to-live in seconds (default: 1 hour)
            cache_max_size: Maximum number of cached responses (default: 1000)
            enable_prompt_caching: Enable LiteLLM prompt caching for system prompts
            enable_overhead_monitoring: Enable monitoring of LiteLLM processing overhead
            Other args: Same as OpenAICompletionService for compatibility
        """
        self.default_model = default_model
        self.request_timeout = request_timeout

        # Configure LiteLLM settings
        litellm.num_retries = retry_attempts
        litellm.request_timeout = request_timeout
        # Only enable verbose logging if explicitly requested
        if os.getenv("LITELLM_DEBUG", "0") == "1":
            litellm.set_verbose = True

        # Token counting and cost tracking (via LiteLLM)
        self.enable_token_counting = enable_token_counting
        self.enable_cost_tracking = enable_cost_tracking
        self.enable_overhead_monitoring = enable_overhead_monitoring

        # Statistics tracking
        self.total_requests = 0
        self.total_tokens = 0
        self.total_cost = 0.0

        # Initialize dual caching system
        # 1. Response-level caching (custom): Caches entire LLM responses for identical requests
        # 2. Prompt-level caching (LiteLLM native): Caches system prompts/tools at provider level
        self.enable_response_caching = enable_response_caching
        self.enable_prompt_caching = enable_prompt_caching
        
        # Initialize custom response cache (for full response caching)
        if enable_response_caching:
            self.response_cache = ResponseCache(max_size=cache_max_size, default_ttl=cache_ttl)
            logger.info(f"✅ Response-level caching ENABLED (TTL: {cache_ttl}s, max size: {cache_max_size})")
            logger.info("   └─ Caches entire LLM responses for identical non-streaming requests")
        else:
            self.response_cache = None
            logger.info("Response caching DISABLED")

        # Configure LiteLLM for prompt caching
        if enable_prompt_caching:
            litellm.cache = litellm.Cache()  # Uses LiteLLM's built-in caching
            logger.info("✅ Prompt-level caching ENABLED via LiteLLM native caching")
            logger.info("   └─ Caches system prompts and tool definitions at provider level")
        else:
            logger.info("❌ Prompt-level caching DISABLED")

        logger.info(f"LiteLLMService initialized with model: {default_model}")

    def _prepare_llm_params(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
    ) -> LLMParams:
        """Prepare parameters for LLM request (same interface as OpenAI service)."""
        return LLMParams(
            model=model,
            temperature=temperature,
            messages=messages,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
        )

    def _calculate_usage_metrics_from_response(self, response, messages: list, model: str) -> dict[str, Any]:
        """Calculate usage metrics using LiteLLM's built-in functions."""

        # Use LiteLLM's accurate token counting and cost calculation
        if hasattr(response, "usage") and response.usage:
            input_tokens = response.usage.prompt_tokens or 0
            output_tokens = response.usage.completion_tokens or 0
            total_tokens = response.usage.total_tokens or (input_tokens + output_tokens)
        else:
            # Fallback to LiteLLM's token counter only if response lacks usage
            input_tokens = litellm.token_counter(model=model, messages=messages) if messages else 0
            output_tokens = 0  # Can't determine without response
            total_tokens = input_tokens

        # Use LiteLLM's cost calculation - fail fast if this doesn't work
        cost = 0.0
        if self.enable_cost_tracking and response:
            # Ensure response has model field for cost calculation
            if not hasattr(response, "model") or not response.model:
                response.model = model

            try:
                cost = litellm.completion_cost(completion_response=response)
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
        litellm_params,
        request_start=None,
    ):
        import time

        first_token_time = None
        stream_start = request_start or time.perf_counter()
        """Wrap streaming response to calculate metrics and provide midstream fallback."""
        output_tokens = 0
        input_tokens_added = False

        # Use LiteLLM's token counter for input tokens - much faster than our custom counting
        if self.enable_token_counting and messages:
            input_tokens = litellm.token_counter(model=model, messages=messages)

            # Still need our logic for context window calculation
            from .model_registry import get_model_context_window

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
                    logger.info(f"⚡ First token received in {ttft:.3f}s (TTFT: {ttft:.3f}s)")

                # DEBUG: Log tool calls in chunks
                if chunk and hasattr(chunk, "choices") and chunk.choices:
                    choice = chunk.choices[0]
                    delta = getattr(choice, "delta", None)
                    if delta and hasattr(delta, "tool_calls") and delta.tool_calls:
                        logger.info(f"🔧 Tool call chunk detected: {delta.tool_calls}")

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

                    if self.enable_cost_tracking:
                        # Use LiteLLM's cost calculation for input tokens
                        try:
                            # Create a temporary response object for input cost calculation
                            temp_response = type(
                                "obj",
                                (object,),
                                {
                                    "usage": type(
                                        "usage",
                                        (object,),
                                        {
                                            "prompt_tokens": input_tokens,
                                            "completion_tokens": 0,
                                            "total_tokens": input_tokens,
                                        },
                                    )(),
                                    "model": model,
                                },
                            )()
                            input_cost = litellm.completion_cost(completion_response=temp_response)
                        except Exception:
                            # Fallback to our cost calculator if LiteLLM fails
                            input_cost = 0.0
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

                # Count tokens in the chunk and update context immediately (Object-style chunks only)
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
                        and                         hasattr(choice.delta, "content")
                        and choice.delta.content
                    ):
                        # Use LiteLLM token counting for accurate streaming metrics
                        try:
                            token_count = litellm.token_counter(model=model, text=choice.delta.content)
                        except Exception:
                            # If token counting fails for this chunk, estimate as 1 token
                            # (better to undercount than fail the stream)
                            token_count = 1
                        
                        output_tokens += token_count

                        # Add incremental output metrics to context immediately
                        if self.enable_cost_tracking:
                            # Calculate actual cost for this chunk using LiteLLM
                            try:
                                # Create minimal response object for cost calculation
                                temp_chunk_response = type(
                                    "obj",
                                    (object,),
                                    {
                                        "usage": type(
                                            "usage",
                                            (object,),
                                            {
                                                "prompt_tokens": 0,
                                                "completion_tokens": token_count,
                                                "total_tokens": token_count,
                                            },
                                        )(),
                                        "model": model,
                                    },
                                )()
                                incremental_cost = litellm.completion_cost(completion_response=temp_chunk_response)
                            except Exception:
                                # Fallback to zero cost if calculation fails for this chunk
                                incremental_cost = 0.0
                            
                            context.add_llm_metrics(0, token_count, incremental_cost, model, None, None)
                        else:
                            context.add_llm_metrics(0, token_count, 0.0, model, None, None)
        except Exception as stream_error:
            # Streaming failed - don't mask the issue with complex fallback chains
            logger.error(f"Streaming failed for model '{model}': {stream_error}")

            # Re-raise the error to surface the real issue instead of masking it
            # This helps identify actual problems like network issues, API failures, etc.
            raise RuntimeError(f"Streaming failed for model '{model}': {stream_error}") from stream_error

        # After streaming completes, finalize context window usage and add primary metrics
        # This ensures END events have complete metrics for frontend consumption
        if (
            self.enable_token_counting
            and context_window is not None
            and context is not None
            and hasattr(context, "add_custom_metric")
        ):
            try:
                total_tokens_used = input_tokens + output_tokens
                final_usage_percentage = (total_tokens_used / context_window) * 100.0

                # Update final context window metrics
                context.add_llm_metrics(0, 0, 0.0, model, context_window, final_usage_percentage)

                # Add primary metrics for frontend consumption (same as OpenAI service)
                context.add_custom_metric("primary_input_tokens", input_tokens)
                context.add_custom_metric("primary_output_tokens", output_tokens)
                context.add_custom_metric("primary_total_tokens", total_tokens_used)
                context.add_custom_metric("primary_model", model)
                context.add_custom_metric("primary_context_window_size", context_window)
                context.add_custom_metric("primary_context_usage_percentage", final_usage_percentage)
            except Exception:
                # Don't fail the stream on metric finalization issues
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
        # Reasoning-related (optional, safely ignored by unsupported providers)
        reasoning_effort: str | None = None,
    ) -> Any:
        """
        Create chat completions using LiteLLM with advanced caching (supports 100+ providers).

        Features:
        - Response caching for frequently repeated queries
        - Prompt caching for system prompts and tool definitions
        - Performance monitoring with overhead tracking

        Maintains exact same interface as OpenAICompletionService for drop-in replacement.
        """
        # Use provided model or fall back to default
        target_model = model or self.default_model

        # Check response cache for non-streaming requests (streaming responses are harder to cache)
        cache_kwargs = {
            "tools": tools,
            "tool_choice": tool_choice,
            "reasoning_effort": reasoning_effort,
            "max_tokens": max_tokens,
            "response_format": response_format,
        }

        if (
            not stream and self.enable_response_caching and self.response_cache and temperature <= 0.1
        ):  # Only cache deterministic requests
            cached_response = self.response_cache.get(messages, target_model, temperature, **cache_kwargs)
            if cached_response is not None:
                logger.info(f"🎯 Cache HIT for model '{target_model}' (skipping LLM call)")
                return cached_response

        # Apply prompt caching to messages (mark system prompts as cacheable)
        if self.enable_prompt_caching:
            messages = _mark_cacheable_messages(messages)

        # Prepare parameters (same interface as OpenAI service)
        params = self._prepare_llm_params(
            messages=messages,
            model=target_model,
            temperature=temperature,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
        )

        # Provider detection
        is_xai = isinstance(target_model, str) and (target_model.startswith("xai/") or ("grok" in target_model.lower()))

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
            "timeout": self.request_timeout,  # Use LiteLLM's native timeout handling
            "stream_timeout": 60 if stream else None,  # Timeout for first chunk in streaming
        }

        # Add optional parameters
        if tools:
            if is_xai:
                # For X.ai: include tools but omit tool_choice entirely
                litellm_params["tools"] = tools
                logger.debug(f"🔧 X.ai model - added {len(tools)} tools WITHOUT tool_choice")
            else:
                litellm_params["tools"] = tools
                # ALWAYS send tool_choice when tools are present
                # Even "auto" needs to be explicit for some providers
                litellm_params["tool_choice"] = tool_choice if tool_choice else "auto"
                logger.debug(f"🔧 Non-X.ai model - added {len(tools)} tools WITH tool_choice={litellm_params['tool_choice']}")
        # If no tools, do not send tool_choice at all for any provider

        if response_format:
            litellm_params["response_format"] = response_format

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

        # Handle GPT-5 specific requirements
        if isinstance(target_model, str):
            model_base = target_model.split("/")[-1]
            if model_base.startswith("gpt-5"):
                # GPT-5 requires specific parameter handling
                mt = litellm_params.pop("max_tokens", None)
                if mt is not None:
                    litellm_params["max_completion_tokens"] = mt
                # Always set to 1.0 for provider compatibility
                litellm_params["temperature"] = 1.0
                logger.debug(f"Applied GPT-5 parameter adjustments for model '{target_model}'")

        # Add reasoning parameters with provider-specific mapping
        # Handle reasoning effort with fallback to default (like other override parameters)
        if reasoning_effort is not None:
            effective_reasoning_effort = reasoning_effort
        else:
            # Import default here to avoid circular imports
            from config.settings import DEFAULT_CHAT_REASONING_EFFORT

            effective_reasoning_effort = DEFAULT_CHAT_REASONING_EFFORT

        if effective_reasoning_effort is not None:
            # Map reasoning effort for LiteLLM compatibility
            provider_prefix = target_model.split("/")[0] if "/" in target_model else "unknown"

            if provider_prefix == "openai":
                # OpenAI supports minimal, low, medium, high directly
                litellm_params["reasoning_effort"] = effective_reasoning_effort
            else:
                # Other providers via LiteLLM only support: low, medium, high
                effort_mapping = {
                    "minimal": "low",  # Map minimal to low for non-OpenAI model providers
                    "low": "low",
                    "medium": "medium",
                    "high": "high",
                }
                mapped_effort = effort_mapping.get(effective_reasoning_effort, "medium")
                litellm_params["reasoning_effort"] = mapped_effort

                logger.debug(
                    f"Mapped reasoning_effort '{effective_reasoning_effort}' → '{mapped_effort}' for provider '{provider_prefix}'"
                )

        # The parameter only exists for o1/o3 reasoning models and is handled differently
        
        # Configure LiteLLM to drop unsupported parameters instead of failing
        litellm_params["drop_params"] = True

        operation_type = "stream" if stream else "completion"
        import time

        request_start = time.perf_counter()

        # Enhanced timing log with reasoning effort for performance debugging
        reasoning_info = (
            f", reasoning_effort={effective_reasoning_effort or 'default'}" if effective_reasoning_effort else ""
        )
        tools_info = f", tools={len(litellm_params.get('tools', []))}" if litellm_params.get('tools') else ", tools=0"
        tool_choice_info = f", tool_choice={litellm_params.get('tool_choice', 'none')}"
        logger.info(
            f"🚀 Starting {operation_type} request to LiteLLM model '{target_model}' at {request_start:.3f}s with temperature {litellm_params.get('temperature', 'default')}{reasoning_info}{tools_info}{tool_choice_info}"
        )
        
        # DEBUG: Log the exact parameters being sent to LiteLLM
        debug_params = {k: v for k, v in litellm_params.items() if k != "messages"}
        if "tools" in debug_params and debug_params["tools"]:
            # Log tool count and first tool as sample
            debug_params["tools"] = f"[{len(debug_params['tools'])} tools, first: {debug_params['tools'][0].get('function', {}).get('name', 'unknown')}]"
        logger.debug(f"🔍 LiteLLM params: {debug_params}")

        try:
            if stream:
                # For streaming, use litellm.acompletion
                result = await litellm.acompletion(**litellm_params)
            else:
                # For non-streaming, use litellm.completion (sync) via thread to avoid partial responses
                # Some providers return different structures with acompletion in non-streaming mode
                result = await litellm.acompletion(**litellm_params)

            request_end = time.time()
            request_duration = request_end - request_start
            logger.info(
                f"✅ Successfully created {operation_type} with LiteLLM in {request_duration:.3f}s (TTFT: {request_duration:.3f}s)"
            )

            # Add metrics to context if available (same as OpenAI service)
            if stream:
                # Always wrap streaming to support metrics and midstream fallback
                return self._wrap_stream_with_metrics(
                    result,
                    messages,
                    target_model,
                    context,
                    litellm_params,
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
                        from .model_registry import get_model_context_window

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

            # Cache successful non-streaming responses
            if (
                not stream and self.enable_response_caching and self.response_cache and temperature <= 0.1
            ):  # Only cache deterministic requests
                try:
                    self.response_cache.set(messages, target_model, temperature, result, **cache_kwargs)
                    logger.debug(f"🎯 Cached response for model '{target_model}'")
                except Exception as cache_error:
                    # Don't fail the request if caching fails
                    logger.warning(f"Failed to cache response: {cache_error}")

            return result

        except Exception as e:
            logger.error(f"LiteLLM {operation_type} failed with model '{target_model}': {e}")

            # Don't mask the failure with fallback models - surface the real issue
            # If a model fails, we need to know why and fix it, not hide behind fallbacks
            raise RuntimeError(f"LLM request failed for model '{target_model}': {e}") from e

    def _monitor_overhead_header(self, result: Any):
        """
        Monitor and log LiteLLM overhead duration from response headers.

        Args:
            result: LiteLLM response object with potential headers
        """
        try:
            # LiteLLM may attach headers to the response object
            overhead_ms = None

            # Try different ways to access the overhead header
            if hasattr(result, "_response"):
                # Access underlying HTTP response headers
                response_obj = result._response
                if hasattr(response_obj, "headers"):
                    overhead_ms = response_obj.headers.get("x-litellm-overhead-duration-ms")
            elif hasattr(result, "headers"):
                # Direct headers access
                overhead_ms = result.headers.get("x-litellm-overhead-duration-ms")
            elif hasattr(result, "response_metadata") and isinstance(result.response_metadata, dict):
                # Metadata-based header access
                headers = result.response_metadata.get("headers", {})
                overhead_ms = headers.get("x-litellm-overhead-duration-ms")

            # Log overhead if found
            if overhead_ms is not None:
                try:
                    overhead_float = float(overhead_ms)
                    logger.info(f"📊 LiteLLM overhead: {overhead_float:.1f}ms")

                    # Add to statistics if we track overhead
                    if not hasattr(self, "total_overhead_ms"):
                        self.total_overhead_ms = 0.0
                        self.overhead_measurements = 0

                    self.total_overhead_ms += overhead_float
                    self.overhead_measurements += 1

                    avg_overhead = self.total_overhead_ms / self.overhead_measurements
                    logger.debug(f"📊 Average LiteLLM overhead: {avg_overhead:.1f}ms (n={self.overhead_measurements})")

                except (ValueError, TypeError) as parse_error:
                    logger.warning(f"Failed to parse overhead header '{overhead_ms}': {parse_error}")

        except Exception as monitor_error:
            # Don't fail the request if monitoring fails
            logger.debug(f"Failed to monitor overhead header: {monitor_error}")
    
    def get_cache_stats(self) -> Dict[str, Any]:
        """Get comprehensive cache statistics for dual caching system."""
        # Response-level cache statistics  
        response_cache_stats = {}
        if self.response_cache:
            response_cache_stats = {
                "status": "enabled",
                "stats": self.response_cache.stats(),
                "description": "Caches entire LLM responses for identical requests"
            }
        else:
            response_cache_stats = {
                "status": "disabled",
                "description": "Full response caching is disabled"
            }
        
        # Prompt-level cache statistics (LiteLLM native)
        prompt_cache_stats = {
            "status": "enabled" if self.enable_prompt_caching else "disabled",
            "description": "LiteLLM native caching for system prompts and tool definitions"
        }
        
        # Overhead monitoring statistics
        overhead_stats = {}
        if hasattr(self, "total_overhead_ms") and hasattr(self, "overhead_measurements"):
            overhead_stats = {
                "total_overhead_ms": self.total_overhead_ms,
                "overhead_measurements": self.overhead_measurements,
                "average_overhead_ms": self.total_overhead_ms / max(self.overhead_measurements, 1),
            }

        return {
            "response_level_caching": response_cache_stats,
            "prompt_level_caching": prompt_cache_stats,
            "overhead_monitoring": overhead_stats,
            "cache_architecture": "dual_layer"
        }
