"""
LiteLLM Service Implementation

Drop-in replacement for OpenAICompletionService that supports 100+ LLM providers
while maintaining the exact same interface and features.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import litellm

from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams

from .cost_calculator import CostCalculator, default_cost_calculator
from .token_counter import TokenCounter, default_token_counter

logger = get_logger()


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
                logger.info(
                    f"Model {model_name} requires temperature=1.0, overriding from {temp}"
                )
                normalized["temperature"] = 1.0
        else:
            # Clamp temperature to valid range (unless bypassing)
            if not bypass_override:
                normalized["temperature"] = max(
                    config.min_temperature, min(config.max_temperature, temp)
                )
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
        retry_multiplier: int = 1,
        retry_min: int = 1,
        retry_max: int = 10,
        # Existing features from OpenAICompletionService
        enable_token_counting: bool = True,
        enable_cost_tracking: bool = True,
        token_counter: TokenCounter | None = None,
        cost_calculator: CostCalculator | None = None,
        # LiteLLM specific features
        request_timeout: int = 60,
    ):
        """
        Initialize LiteLLM service.

        Args:
            default_model: Default model to use (e.g., "openai/gpt-4o")
            request_timeout: Request timeout in seconds
            Other args: Same as OpenAICompletionService for compatibility
        """
        self.default_model = default_model
        self.request_timeout = request_timeout

        # Configure LiteLLM settings
        litellm.num_retries = retry_attempts
        litellm.request_timeout = request_timeout
        litellm.set_verbose = True  # Enable verbose logging for debugging timing issues

        # Token counting and cost tracking (same as OpenAI service)
        self.enable_token_counting = enable_token_counting
        self.enable_cost_tracking = enable_cost_tracking
        self.token_counter = token_counter or default_token_counter
        self.cost_calculator = cost_calculator or default_cost_calculator

        # Statistics tracking
        self.total_requests = 0
        self.total_tokens = 0
        self.total_cost = 0.0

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

    def _calculate_usage_metrics_from_response(
        self, response, messages: list, model: str
    ) -> dict[str, Any]:
        """Calculate usage metrics using LiteLLM's built-in functions."""
        
        # Use LiteLLM's accurate token counting and cost calculation
        if hasattr(response, 'usage') and response.usage:
            input_tokens = response.usage.prompt_tokens or 0
            output_tokens = response.usage.completion_tokens or 0
            total_tokens = (response.usage.total_tokens or 
                          (input_tokens + output_tokens))
        else:
            # Fallback to LiteLLM's token counter only if response lacks usage
            input_tokens = litellm.token_counter(model=model, messages=messages) if messages else 0
            output_tokens = 0  # Can't determine without response
            total_tokens = input_tokens

        # Use LiteLLM's cost calculation - fail fast if this doesn't work
        cost = 0.0
        if self.enable_cost_tracking and response:
            # Ensure response has model field for cost calculation
            if not hasattr(response, 'model') or not response.model:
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
            "avg_tokens_per_request": (
                self.total_tokens / self.total_requests
                if self.total_requests > 0
                else 0
            ),
            "avg_cost_per_request": (
                self.total_cost / self.total_requests
                if self.total_requests > 0
                else 0.0
            ),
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
        self, stream_generator, messages, model, context, litellm_params
    ):
        import time
        first_token_time = None
        stream_start = time.time()
        """Wrap streaming response to calculate metrics and provide midstream fallback."""
        output_tokens = 0
        input_tokens_added = False

        # Use LiteLLM's token counter for input tokens - much faster than our custom counting
        if self.enable_token_counting and messages:
            input_tokens = litellm.token_counter(model=model, messages=messages)
            
            # Still need our logic for context window calculation
            from .model_registry import get_model_context_window
            context_window = get_model_context_window(model)
            base_usage_percentage = (
                (input_tokens / context_window * 100.0) if context_window else None
            )
        else:
            input_tokens = 0
            context_window = None
            base_usage_percentage = None

        # Wrap the generator to count tokens and add metrics incrementally
        try:
            async for chunk in stream_generator:
                # Track first token timing
                if first_token_time is None and chunk and hasattr(chunk, 'choices') and chunk.choices:
                    first_token_time = time.time()
                    ttft = first_token_time - stream_start
                    logger.info(f"⚡ First token received in {ttft:.3f}s (TTFT: {ttft:.3f}s)")
                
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
                            temp_response = type('obj', (object,), {
                                'usage': type('usage', (object,), {
                                    'prompt_tokens': input_tokens,
                                    'completion_tokens': 0,
                                    'total_tokens': input_tokens
                                })(),
                                'model': model
                            })()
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
                        and hasattr(choice.delta, "content")
                        and choice.delta.content
                    ):
                        # Quick estimation for streaming chunks (~4 chars per token)
                        # This is much faster than tiktoken for small chunks
                        token_count = max(1, len(choice.delta.content) // 4)
                        output_tokens += token_count

                        # Add incremental output metrics to context immediately
                        if self.enable_cost_tracking:
                            # Quick cost estimation for streaming chunks
                            # This avoids expensive per-chunk cost lookups
                            incremental_cost = token_count * 0.000002  # Rough estimate ~$2/1M output tokens
                            context.add_llm_metrics(
                                0, token_count, incremental_cost, model, None, None
                            )
                        else:
                            context.add_llm_metrics(
                                0, token_count, 0.0, model, None, None
                            )
        except Exception as stream_error:
            # Streaming failed - don't mask the issue with complex fallback chains
            logger.error(f"Streaming failed for model '{model}': {stream_error}")
            
            # Re-raise the error to surface the real issue instead of masking it
            # This helps identify actual problems like network issues, API failures, etc.
            raise RuntimeError(f"Streaming failed for model '{model}': {stream_error}") from stream_error
        
        # After streaming completes, finalize context window usage and add primary metrics
        # This ensures END events have complete metrics for frontend consumption
        if (self.enable_token_counting and context_window is not None and 
            context is not None and hasattr(context, "add_custom_metric")):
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
        include_reasoning: bool | None = None,
    ) -> Any:
        """
        Create chat completions using LiteLLM (supports 100+ providers).

        Maintains exact same interface as OpenAICompletionService for drop-in replacement.
        """
        # Use provided model or fall back to default
        target_model = model or self.default_model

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
        is_xai = isinstance(target_model, str) and (
            target_model.startswith("xai/") or ("grok" in target_model.lower())
        )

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
        }

        # Add optional parameters
        if tools:
            if is_xai:
                # For X.ai: include tools but omit tool_choice entirely
                litellm_params["tools"] = tools
            else:
                litellm_params["tools"] = tools
                if tool_choice and tool_choice != "auto":
                    litellm_params["tool_choice"] = tool_choice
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
        if reasoning_effort is not None:
            # Map reasoning effort for LiteLLM compatibility
            provider_prefix = target_model.split("/")[0] if "/" in target_model else "unknown"
            
            if provider_prefix == "openai":
                # OpenAI supports minimal, low, medium, high directly
                litellm_params["reasoning_effort"] = reasoning_effort
            else:
                # Other providers via LiteLLM only support: low, medium, high
                effort_mapping = {
                    "minimal": "low",     # Map minimal to low for non-OpenAI model providers
                    "low": "low", 
                    "medium": "medium",
                    "high": "high",
                }
                mapped_effort = effort_mapping.get(reasoning_effort, "medium")
                litellm_params["reasoning_effort"] = mapped_effort
                
                logger.debug(f"Mapped reasoning_effort '{reasoning_effort}' → '{mapped_effort}' for provider '{provider_prefix}'")
            
        if include_reasoning is not None:
            litellm_params["include_reasoning"] = include_reasoning
            
        # Configure LiteLLM to drop unsupported parameters instead of failing
        litellm_params["drop_params"] = True

        operation_type = "stream" if stream else "completion"
        import time
        request_start = time.time()
        logger.info(
            f"🚀 Starting {operation_type} request to LiteLLM model '{target_model}' at {request_start:.3f}s with temperature {litellm_params.get('temperature', 'default')}"
        )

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
            logger.info(f"✅ Successfully created {operation_type} with LiteLLM in {request_duration:.3f}s (TTFT: {request_duration:.3f}s)")

            # Add metrics to context if available (same as OpenAI service)
            if stream:
                # Always wrap streaming to support metrics and midstream fallback
                return self._wrap_stream_with_metrics(
                    result, messages, target_model, context, litellm_params
                )
            else:
                if context and hasattr(context, "add_llm_metrics"):
                    # Use LiteLLM's built-in metrics calculation
                    metrics = self._calculate_usage_metrics_from_response(
                        result, messages, target_model
                    )
                    
                    # Calculate context window usage (still need our logic for this)
                    context_window_size = None
                    context_usage_percentage = None
                    if self.enable_token_counting and metrics["input_tokens"] > 0:
                        from .model_registry import get_model_context_window
                        context_window = get_model_context_window(target_model)
                        if context_window is not None:
                            total_tokens_used = metrics["total_tokens"]
                            context_window_size = context_window
                            context_usage_percentage = (
                                total_tokens_used / context_window
                            ) * 100.0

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
                            context.add_custom_metric("primary_context_usage_percentage", context_usage_percentage)
                    except Exception:
                        pass

            return result

        except Exception as e:
            logger.error(
                f"LiteLLM {operation_type} failed with model '{target_model}': {e}"
            )
            
            # Don't mask the failure with fallback models - surface the real issue
            # If a model fails, we need to know why and fix it, not hide behind fallbacks
            raise RuntimeError(f"LLM request failed for model '{target_model}': {e}") from e
