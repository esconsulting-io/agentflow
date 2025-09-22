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
        fallback_models: list[str] | None = None,
        request_timeout: int = 60,
        enable_fallbacks: bool = True,
    ):
        """
        Initialize LiteLLM service.

        Args:
            default_model: Default model to use (e.g., "openai/gpt-4o")
            fallback_models: List of fallback models if primary fails
            enable_fallbacks: Whether to enable automatic fallbacks
            Other args: Same as OpenAICompletionService for compatibility
        """
        self.default_model = default_model
        self.fallback_models = fallback_models or []
        self.enable_fallbacks = enable_fallbacks
        self.request_timeout = request_timeout

        # Configure LiteLLM settings
        litellm.num_retries = retry_attempts
        litellm.request_timeout = request_timeout

        # Configure fallbacks if enabled
        if self.enable_fallbacks and self.fallback_models:
            litellm.set_verbose = False  # Reduce noise in logs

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
        if self.fallback_models:
            logger.info(f"Fallback models configured: {self.fallback_models}")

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

    def _calculate_usage_metrics(
        self, messages: list, response_tokens: int, model: str
    ) -> dict[str, Any]:
        """Calculate token usage and cost metrics (same as OpenAI service)."""
        metrics = {
            "input_tokens": 0,
            "output_tokens": response_tokens,
            "total_tokens": response_tokens,
            "cost": 0.0,
            "model": model,
        }

        if self.enable_token_counting:
            input_tokens = self.token_counter.count_message_tokens(messages, model)
            metrics["input_tokens"] = input_tokens
            metrics["total_tokens"] = input_tokens + response_tokens

            if self.enable_cost_tracking:
                cost = self.cost_calculator.calculate_cost(
                    input_tokens, response_tokens, model
                )
                metrics["cost"] = cost

                # Update running totals
                self.total_tokens += metrics["total_tokens"]
                self.total_cost += cost

        self.total_requests += 1
        return metrics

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
            "fallback_models": self.fallback_models,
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
        """Wrap streaming response to calculate metrics and provide midstream fallback."""
        output_tokens = 0
        input_tokens_added = False

        # Get context window usage and token count in one call
        if self.enable_token_counting:
            input_tokens, context_window, base_usage_percentage = (
                self.token_counter.get_context_window_usage(messages, model)
            )
        else:
            input_tokens = 0
            context_window = None
            base_usage_percentage = None

        # Wrap the generator to count tokens and add metrics incrementally
        try:
            async for chunk in stream_generator:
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
                        input_cost = self.cost_calculator.calculate_cost(
                            input_tokens, 0, model
                        )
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
                        # Estimate tokens from content (for streaming we can't get exact count)
                        token_count = self.token_counter.count_tokens(
                            choice.delta.content, model
                        )
                        output_tokens += token_count

                        # Add incremental output metrics to context immediately
                        if self.enable_cost_tracking:
                            # Calculate incremental cost for this chunk
                            incremental_cost = self.cost_calculator.calculate_cost(
                                0, token_count, model
                            )
                            context.add_llm_metrics(
                                0, token_count, incremental_cost, model, None, None
                            )
                        else:
                            context.add_llm_metrics(
                                0, token_count, 0.0, model, None, None
                            )
        except Exception as stream_error:
            # Midstream error: provider-aware graceful handling
            # Only short-circuit for known problematic X.ai error shape (missing 'id' / service timeout)
            try:
                err_text = f"{type(stream_error).__name__}: {stream_error}"
                if (
                    isinstance(model, str)
                    and (model.startswith("xai/") or ("grok" in model.lower()))
                    and (
                        "XaiException" in err_text
                        or "'id'" in err_text
                        or "Timed out waiting for first token" in err_text
                    )
                ):
                    fast_msg = "X.ai service is temporarily unavailable. Please retry."
                    # Emit object-shaped chunk to match Agent.chat() expectations
                    delta = SimpleNamespace(content=fast_msg)
                    choice = SimpleNamespace(delta=delta, finish_reason=None)
                    chunk = SimpleNamespace(choices=[choice])
                    yield chunk
                    return
            except Exception:
                pass

            # General path: try non-stream same model, then configured fallbacks, then graceful degrade
            recovered_content = None
            last_error: Exception | None = None

            # 1) Attempt non-stream with same model
            try:
                non_stream_params = dict(litellm_params)
                non_stream_params["stream"] = False
                non_stream_result = await litellm.acompletion(**non_stream_params)
                # Extract content from non-stream result
                try:
                    if (
                        hasattr(non_stream_result, "choices")
                        and non_stream_result.choices
                    ):
                        choice0 = non_stream_result.choices[0]
                        if hasattr(choice0, "message") and getattr(
                            choice0.message, "content", None
                        ):
                            recovered_content = choice0.message.content
                        elif hasattr(choice0, "delta") and getattr(
                            choice0.delta, "content", None
                        ):
                            recovered_content = choice0.delta.content
                    elif isinstance(non_stream_result, dict):
                        choices = non_stream_result.get("choices") or []
                        if choices:
                            choice0 = choices[0]
                            message = (
                                choice0.get("message")
                                if isinstance(choice0, dict)
                                else None
                            )
                            delta = (
                                choice0.get("delta")
                                if isinstance(choice0, dict)
                                else None
                            )
                            if message and isinstance(message, dict):
                                recovered_content = message.get("content")
                            if (
                                recovered_content is None
                                and delta
                                and isinstance(delta, dict)
                            ):
                                recovered_content = delta.get("content")
                except Exception:
                    recovered_content = None
            except Exception as e1:
                last_error = e1

            # 2) If still no content, try configured fallback models as non-stream
            if recovered_content is None and getattr(self, "fallback_models", None):
                for fb_model in self.fallback_models:
                    try:
                        fb_params = dict(litellm_params)
                        fb_params["model"] = fb_model
                        fb_params["stream"] = False
                        fb_result = await litellm.acompletion(**fb_params)
                        # Extract content
                        if hasattr(fb_result, "choices") and fb_result.choices:
                            choice0 = fb_result.choices[0]
                            if hasattr(choice0, "message") and getattr(
                                choice0.message, "content", None
                            ):
                                recovered_content = choice0.message.content
                            elif hasattr(choice0, "delta") and getattr(
                                choice0.delta, "content", None
                            ):
                                recovered_content = choice0.delta.content
                        elif isinstance(fb_result, dict):
                            choices = fb_result.get("choices") or []
                            if choices:
                                choice0 = choices[0]
                                message = (
                                    choice0.get("message")
                                    if isinstance(choice0, dict)
                                    else None
                                )
                                delta = (
                                    choice0.get("delta")
                                    if isinstance(choice0, dict)
                                    else None
                                )
                                if message and isinstance(message, dict):
                                    recovered_content = message.get("content")
                                if (
                                    recovered_content is None
                                    and delta
                                    and isinstance(delta, dict)
                                ):
                                    recovered_content = delta.get("content")
                        if recovered_content:
                            # Also update model for metric context if needed
                            model = fb_model
                            break
                    except Exception as e2:
                        last_error = e2

            # 3) If we have recovered content, yield a synthesized chunk and return
            if recovered_content is not None:
                delta = SimpleNamespace(content=recovered_content)
                choice = SimpleNamespace(delta=delta, finish_reason=None)
                chunk = SimpleNamespace(choices=[choice])
                yield chunk
                return

            # 4) As a last resort, emit a minimal error chunk instead of raising
            error_msg = "Service temporarily unavailable. Please try again."
            try:
                # Prefer exposing the provider error succinctly if available
                if last_error is not None:
                    error_msg = str(last_error)[:500]
            except Exception:
                pass
            yield {"choices": [{"delta": {"content": error_msg}}]}
            return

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
        reasoning_budget_tokens: int | None = None,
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
        for msg in messages:
            try:
                role = msg.get("role")
                # Convert Enum roles to plain strings
                if hasattr(role, "value"):
                    role = role.value  # type: ignore
                # Shallow copy & set normalized role
                nm = dict(msg)
                nm["role"] = role
                # Universally avoid 'name' on non-user roles for provider compatibility
                if role != "user" and "name" in nm:
                    nm.pop("name", None)
                normalized_messages.append(nm)
            except Exception:
                # Fallback to original if anything odd
                normalized_messages.append(msg)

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
        try:
            model_base = (
                target_model.split("/")[-1] if isinstance(target_model, str) else ""
            )
            if model_base.startswith("gpt-5"):
                mt = litellm_params.pop("max_tokens", None)
                if mt is not None:
                    litellm_params["max_completion_tokens"] = mt
                # Always set to 1.0 for provider compatibility
                litellm_params["temperature"] = 1.0
        except Exception:
            pass

        # Apply standardized reasoning effort mapping
        if reasoning_effort:
            self._apply_reasoning_effort(
                target_model, litellm_params, reasoning_effort, reasoning_budget_tokens
            )

        operation_type = "stream" if stream else "completion"
        logger.debug(
            f"Creating {operation_type} with LiteLLM model '{target_model}' and temperature {litellm_params.get('temperature', 'default')}"
        )

        try:
            if stream:
                # For streaming, use litellm.acompletion
                result = await litellm.acompletion(**litellm_params)
            else:
                # For non-streaming, use litellm.completion (sync) via thread to avoid partial responses
                # Some providers return different structures with acompletion in non-streaming mode
                result = await litellm.acompletion(**litellm_params)

            logger.debug(f"Successfully created {operation_type} with LiteLLM")

            # Add metrics to context if available (same as OpenAI service)
            if stream:
                # Always wrap streaming to support metrics and midstream fallback
                return self._wrap_stream_with_metrics(
                    result, messages, target_model, context, litellm_params
                )
            else:
                if (
                    context
                    and hasattr(context, "add_llm_metrics")
                    and hasattr(result, "usage")
                ):
                    # For non-streaming, calculate metrics immediately
                    if hasattr(result, "usage") and result.usage:
                        input_tokens = result.usage.prompt_tokens
                        output_tokens = result.usage.completion_tokens
                        cost = self.cost_calculator.calculate_cost(
                            input_tokens, output_tokens, target_model
                        )

                        # Calculate context window usage
                        context_window_size = None
                        context_usage_percentage = None
                        if self.enable_token_counting:
                            tokens_used, window_size, base_usage_pct = (
                                self.token_counter.get_context_window_usage(
                                    messages, target_model
                                )
                            )
                            if window_size is not None:
                                total_tokens_used = tokens_used + output_tokens
                                context_window_size = window_size
                                context_usage_percentage = (
                                    total_tokens_used / window_size
                                ) * 100.0

                        context.add_llm_metrics(
                            input_tokens,
                            output_tokens,
                            cost,
                            target_model,
                            context_window_size,
                            context_usage_percentage,
                        )

            return result

        except Exception as e:
            logger.error(
                f"LiteLLM {operation_type} failed with model '{target_model}': {e}"
            )

            # Try fallback models if enabled
            if self.enable_fallbacks and self.fallback_models:
                for fallback_model in self.fallback_models:
                    try:
                        logger.info(f"Trying fallback model: {fallback_model}")
                        fallback_params = litellm_params.copy()
                        fallback_params["model"] = fallback_model

                        if stream:
                            result = await litellm.acompletion(**fallback_params)
                        else:
                            result = await litellm.acompletion(**fallback_params)

                        logger.info(f"Fallback successful with model: {fallback_model}")

                        # Add metrics with fallback model
                        if stream:
                            return self._wrap_stream_with_metrics(
                                result,
                                messages,
                                fallback_model,
                                context,
                                fallback_params,
                            )
                        else:
                            if (
                                context
                                and hasattr(context, "add_llm_metrics")
                                and hasattr(result, "usage")
                                and result.usage
                            ):
                                input_tokens = result.usage.prompt_tokens
                                output_tokens = result.usage.completion_tokens
                                cost = self.cost_calculator.calculate_cost(
                                    input_tokens, output_tokens, fallback_model
                                )

                                # Calculate context window usage
                                context_window_size = None
                                context_usage_percentage = None
                                if self.enable_token_counting:
                                    tokens_used, window_size, usage_pct = (
                                        self.token_counter.get_context_window_usage(
                                            messages, fallback_model
                                        )
                                    )
                                    if window_size is not None:
                                        total_tokens_used = tokens_used + output_tokens
                                        context_window_size = window_size
                                        context_usage_percentage = (
                                            total_tokens_used / window_size
                                        ) * 100.0

                                context.add_llm_metrics(
                                    input_tokens,
                                    output_tokens,
                                    cost,
                                    fallback_model,
                                    context_window_size,
                                    context_usage_percentage,
                                )

                        return result

                    except Exception as fallback_error:
                        logger.warning(
                            f"Fallback model '{fallback_model}' also failed: {fallback_error}"
                        )
                        continue

            # If all models failed, raise the original error
            raise e

    def _apply_reasoning_effort(
        self,
        target_model: str,
        litellm_params: dict[str, Any],
        reasoning_effort: str,
        reasoning_budget_tokens: int | None,
    ) -> None:
        """
        Apply standardized reasoning effort mapping across different providers.

        Maps our internal effort levels ("low", "medium", "high") to
        provider-specific parameters:

        - OpenAI: Direct reasoning_effort mapping for GPT-5 and o3-series
        - Anthropic: Thinking budget tokens for Claude models
        - XAI: Direct reasoning_effort for non-Grok-4 models
        - Google: Thinking budget for Gemini 2.5 models only

        Args:
            target_model: Full model string (e.g., "openai/gpt-5", "anthropic/claude-3-5-sonnet")
            litellm_params: Parameters dict to modify in-place
            reasoning_effort: Standardized effort level
            reasoning_budget_tokens: Optional budget for thinking tokens (Anthropic)
        """
        try:
            provider_prefix = target_model.split("/")[0]
            model_base = target_model.split("/")[-1]

            # Standardize effort levels to provider-specific values
            if provider_prefix == "openai":
                # OpenAI reasoning_effort mapping
                effort_mapping = {
                    "minimal": "minimal",
                    "low": "low",
                    "medium": "medium",
                    "high": "high",
                }
                mapped_effort = effort_mapping.get(reasoning_effort, "medium")

                if model_base.startswith("o3"):
                    # o3-series supports reasoning_effort parameter
                    litellm_params["reasoning_effort"] = mapped_effort
                elif model_base.startswith("gpt-5"):
                    # GPT-5 supports reasoning_effort parameter
                    litellm_params["reasoning_effort"] = mapped_effort

            elif provider_prefix in ("anthropic", "bedrock"):
                # Anthropic thinking mapping - requires budget_tokens
                if reasoning_budget_tokens:
                    budget_mapping = {
                        "minimal": max(1024, reasoning_budget_tokens // 4),
                        "low": max(2048, reasoning_budget_tokens // 2),
                        "medium": reasoning_budget_tokens,
                        "high": max(
                            reasoning_budget_tokens, reasoning_budget_tokens * 2
                        ),
                    }
                    budget = budget_mapping.get(
                        reasoning_effort, reasoning_budget_tokens
                    )
                    litellm_params["thinking"] = {
                        "type": "enabled",
                        "budget_tokens": int(budget),
                    }
                else:
                    # Default budget if not specified
                    budget_mapping = {
                        "minimal": 1024,
                        "low": 2048,
                        "medium": 4096,
                        "high": 8192,
                    }
                    budget = budget_mapping.get(reasoning_effort, 4096)
                    litellm_params["thinking"] = {
                        "type": "enabled",
                        "budget_tokens": budget,
                    }

            elif provider_prefix == "xai":
                # XAI Grok - reasoning_effort available for non-grok-4 models
                if model_base.startswith("grok") and not model_base.startswith(
                    "grok-4"
                ):
                    # Map to XAI's reasoning_effort parameter for compatible models
                    xai_effort_mapping = {
                        "minimal": "minimal",
                        "low": "low",
                        "medium": "medium",
                        "high": "high",
                    }
                    mapped_effort = xai_effort_mapping.get(reasoning_effort, "medium")
                    litellm_params["reasoning_effort"] = mapped_effort
                    logger.debug(
                        f"XAI provider: applied reasoning_effort '{mapped_effort}' for model '{model_base}'"
                    )
                else:
                    logger.debug(
                        f"XAI provider: reasoning_effort not supported for model '{model_base}' (only available for non-grok-4 models)"
                    )

            elif provider_prefix == "google" or provider_prefix == "vertex_ai":
                # Google Gemini - use thinkingBudget for supported 2.5 models only
                if model_base.startswith("gemini-2.5"):
                    # Map reasoning effort to thinking budget for Gemini 2.5 models
                    # Higher reasoning effort = higher thinking budget = more detailed reasoning

                    # Base mapping - will be adjusted per model
                    base_budget_mapping = {
                        "minimal": 512,
                        "low": 1024,  # Minimal thinking budget
                        "medium": 4096,  # Balanced thinking budget
                        "high": 8192,  # High thinking budget for detailed reasoning
                    }
                    base_budget = base_budget_mapping.get(reasoning_effort, 4096)

                    # Adjust budget based on model-specific limits and defaults
                    if "pro" in model_base:
                        # Gemini 2.5 Pro: 128-32768 tokens, dynamic thinking by default
                        budget = max(128, min(32768, base_budget))
                        # Scale up for high effort on Pro models (supports higher budgets)
                        if reasoning_effort == "high":
                            budget = max(budget, 16384)
                    elif "flash-lite" in model_base:
                        # Gemini 2.5 Flash Lite: 512-24576 tokens, no thinking by default
                        budget = max(512, min(24576, base_budget))
                    else:
                        # Gemini 2.5 Flash and other variants: 0-24576 tokens, dynamic thinking by default
                        budget = max(0, min(24576, base_budget))

                    # Apply thinking budget via LiteLLM parameter
                    # Note: LiteLLM may need to translate this to the proper Gemini API format
                    litellm_params["thinking_config"] = {"thinking_budget": budget}
                    logger.debug(
                        f"Google provider: applied thinking_budget {budget} for reasoning_effort '{reasoning_effort}' on model '{model_base}'"
                    )
                else:
                    # Skip reasoning effort mapping for unsupported Gemini models
                    logger.debug(
                        f"Google provider: reasoning_effort '{reasoning_effort}' not supported for model '{model_base}' (only Gemini 2.5 models supported)"
                    )

            else:
                logger.debug(
                    f"Unknown provider '{provider_prefix}': reasoning_effort '{reasoning_effort}' not mapped"
                )

        except Exception as e:
            logger.warning(f"Failed to apply reasoning effort mapping: {e}")
            # Continue without failing the request
            pass
