"""
This module provides the core LLM service interface and implementation.

It uses a Protocol-based design to allow for different LLM implementations
while maintaining a consistent interface. The OpenAICompletionService provides
the default implementation with error handling and retry mechanisms.
"""

from __future__ import annotations

from abc import abstractmethod
from typing import (
    Any,
    Protocol,
    runtime_checkable,
)

from openai import APIConnectionError, APITimeoutError, AsyncOpenAI
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams

from .cost_calculator import CostCalculator, default_cost_calculator
from .token_counter import TokenCounter, default_token_counter

logger = get_logger()

# Define the retry decorator configuration
# Retries 3 times with exponential backoff (1s, 2s, 4s) on connection/timeout errors
retry_decorator = retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type((APIConnectionError, APITimeoutError)),
    reraise=True,  # Re-raise the exception if all retries fail
)


@runtime_checkable
class LLMService(Protocol):
    """Protocol defining the interface for interacting with an LLM."""

    @abstractmethod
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
        # OpenAI reasoning parameters for o1 models
        reasoning_effort: str | None = None,
        include_reasoning: bool | None = None,
    ) -> Any:
        """Create a chat completion (streaming or non-streaming based on stream parameter)."""
        pass


class OpenAICompletionService:
    """Implementation of LLMService using the OpenAI API with token counting and cost tracking."""

    # Class-level constants
    DEFAULT_RETRY_ATTEMPTS = 3
    DEFAULT_RETRY_MULTIPLIER = 1
    DEFAULT_RETRY_MIN = 1
    DEFAULT_RETRY_MAX = 10

    def __init__(
        self,
        client: AsyncOpenAI,
        retry_attempts: int = DEFAULT_RETRY_ATTEMPTS,
        retry_multiplier: int = DEFAULT_RETRY_MULTIPLIER,
        retry_min: int = DEFAULT_RETRY_MIN,
        retry_max: int = DEFAULT_RETRY_MAX,
        # New parameters for token counting and cost tracking
        enable_token_counting: bool = True,
        enable_cost_tracking: bool = True,
        token_counter: TokenCounter | None = None,
        cost_calculator: CostCalculator | None = None,
    ):
        if not isinstance(client, AsyncOpenAI):
            raise TypeError(
                "OpenAICompletionService requires an instance of openai.AsyncOpenAI"
            )

        self.client = client
        # Retry on connection/timeout, rate limits (429), and transient 5xx errors
        from openai import APIStatusError, RateLimitError

        self.retry_decorator = retry(
            stop=stop_after_attempt(retry_attempts),
            wait=wait_exponential(
                multiplier=retry_multiplier, min=retry_min, max=retry_max
            ),
            retry=retry_if_exception_type(
                (APIConnectionError, APITimeoutError, RateLimitError, APIStatusError)
            ),
            reraise=True,
        )

        # Token counting and cost tracking
        self.enable_token_counting = enable_token_counting
        self.enable_cost_tracking = enable_cost_tracking
        self.token_counter = token_counter or default_token_counter
        self.cost_calculator = cost_calculator or default_cost_calculator

        # Statistics tracking
        self.total_requests = 0
        self.total_tokens = 0
        self.total_cost = 0.0

        logger.info(
            f"OpenAICompletionService initialized with token counting: {enable_token_counting}, cost tracking: {enable_cost_tracking}"
        )

    def _prepare_llm_params(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
        max_tokens: int | None = None,
        max_completion_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        # OpenAI reasoning parameters
        reasoning_effort: str | None = None,
        include_reasoning: bool | None = None,
    ) -> LLMParams:
        """Prepare parameters for LLM request."""
        # Normalize model name: strip provider prefix (e.g., "openai/gpt-4o" -> "gpt-4o")
        # OpenAI SDK expects just the model name, not the LiteLLM format
        normalized_model = model.split("/", 1)[1] if "/" in model else model

        # GPT-5 models have special requirements
        if "gpt-5" in normalized_model:
            temperature = 1.0  # Required for GPT-5
            # GPT-5 uses reasoning tokens internally, allocate much higher limits
            if max_completion_tokens or max_tokens:
                current_limit = max_completion_tokens or max_tokens
                # GPT-5 needs very high limits for complex reasoning questions
                if current_limit <= 200:
                    max_completion_tokens = 2000  # High limit for complex questions
                elif current_limit <= 500:
                    max_completion_tokens = 3000  # Very high for evaluation tasks
                else:
                    max_completion_tokens = min(
                        current_limit * 3, 8000
                    )  # Scale up significantly
                max_tokens = None  # Use max_completion_tokens for GPT-5
            else:
                # Default to very high limit for GPT-5
                max_completion_tokens = 2000

        # Add OpenAI reasoning parameters for supported models
        openai_reasoning_params = {}
        if reasoning_effort is not None and normalized_model.startswith(("gpt-5", "o1", "o3")):
            # OpenAI supports minimal, low, medium, high directly
            openai_reasoning_params["reasoning_effort"] = reasoning_effort
        if include_reasoning is not None and normalized_model.startswith(("gpt-5", "o1", "o3")):
            openai_reasoning_params["include_reasoning"] = include_reasoning
        # Note: reasoning_budget_tokens is for Anthropic via LiteLLM, not direct OpenAI

        return LLMParams(
            model=normalized_model,
            temperature=temperature,
            messages=messages,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            **(
                {"max_completion_tokens": max_completion_tokens or max_tokens}
                if max_completion_tokens or max_tokens
                else {}
            ),
            **({"top_p": top_p} if top_p is not None else {}),
            **(
                {"frequency_penalty": frequency_penalty}
                if frequency_penalty is not None
                else {}
            ),
            **(
                {"presence_penalty": presence_penalty}
                if presence_penalty is not None
                else {}
            ),
            **({"stop": stop} if stop is not None else {}),
            **({"seed": seed} if seed is not None else {}),
            # OpenAI reasoning parameters (only for supported models)
            **openai_reasoning_params,
        )

    def _handle_llm_error(self, operation: str, error: Exception) -> None:
        """Handle LLM operation errors consistently."""
        logger.warning(
            f"Attempt failed for {operation} due to: {error}",
            extra={"operation": operation, "error_type": type(error).__name__},
        )
        raise

    def _calculate_usage_metrics(
        self, messages: list, response_tokens: int, model: str
    ) -> dict[str, Any]:
        """Calculate token usage and cost metrics."""
        metrics = {
            "input_tokens": 0,
            "output_tokens": response_tokens,
            "total_tokens": response_tokens,
            "cost": 0.0,
            "model": model,
            "context_window_size": None,
            "context_usage_percentage": None,
        }

        if self.enable_token_counting:
            # Get context window usage and token count in one call
            tokens_used, context_window, base_usage_percentage = (
                self.token_counter.get_context_window_usage(messages, model)
            )

            # Use the tokens_used from context calculation for consistency
            metrics["input_tokens"] = tokens_used
            metrics["total_tokens"] = tokens_used + response_tokens

            # Calculate final context usage including output tokens
            if context_window is not None:
                total_tokens_used = tokens_used + response_tokens
                metrics["context_window_size"] = context_window
                metrics["context_usage_percentage"] = (
                    total_tokens_used / context_window
                ) * 100.0

            if self.enable_cost_tracking:
                cost = self.cost_calculator.calculate_cost(
                    tokens_used, response_tokens, model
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
        }

    def reset_usage_stats(self):
        """Reset usage statistics."""
        self.total_requests = 0
        self.total_tokens = 0
        self.total_cost = 0.0
        logger.info("Usage statistics reset")

    async def _wrap_stream_with_metrics(
        self, stream_generator, messages, model, context
    ):
        """Wrap streaming response to calculate metrics and add to context."""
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
        async for chunk in stream_generator:
            yield chunk

            # Add input tokens on first chunk (only once)
            if (
                not input_tokens_added
                and self.enable_token_counting
                and input_tokens > 0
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

            # Count tokens in the chunk and update context immediately
            if chunk.choices and self.enable_token_counting:
                choice = chunk.choices[0]
                if choice.delta and choice.delta.content:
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
                        context.add_llm_metrics(0, token_count, 0.0, model, None, None)

        # After streaming completes, finalize context window usage to include output tokens
        if self.enable_token_counting and context_window is not None:
            try:
                total_tokens_used = input_tokens + output_tokens
                final_usage_percentage = (total_tokens_used / context_window) * 100.0
                # Update latest context window metrics so END event reflects full usage
                context.add_llm_metrics(
                    0, 0, 0.0, model, context_window, final_usage_percentage
                )
                # Expose per-request primary call metrics for UI consumption
                try:
                    context.add_custom_metric("primary_input_tokens", input_tokens)
                    context.add_custom_metric("primary_output_tokens", output_tokens)
                    context.add_custom_metric("primary_total_tokens", total_tokens_used)
                    context.add_custom_metric("primary_model", model)
                    context.add_custom_metric(
                        "primary_context_window_size", context_window
                    )
                    context.add_custom_metric(
                        "primary_context_usage_percentage", final_usage_percentage
                    )
                except Exception:
                    pass
            except Exception:
                # Do not fail the stream on metric finalization issues
                pass

    @retry_decorator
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
        # OpenAI reasoning parameters for o1 models
        reasoning_effort: str | None = None,
        include_reasoning: bool | None = None,
        **kwargs,
    ) -> Any:
        """
        Create a chat completion using the OpenAI API with retry logic.
        """
        params = self._prepare_llm_params(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            max_completion_tokens=max_tokens,
            top_p=top_p,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            stop=stop,
            seed=seed,
            reasoning_effort=reasoning_effort,
            include_reasoning=include_reasoning,
        )

        api_call_params = params.model_dump(exclude_none=True)

        if "tools" not in api_call_params or api_call_params["tools"] is None:
            api_call_params.pop("tool_choice", None)
            api_call_params.pop("tools", None)

        operation_type = "stream" if stream else "completion"
        logger.debug(
            f"Creating {operation_type} with model '{model}' and temperature {temperature}"
        )
        logger.debug(
            f"Creating {operation_type} with API call params: {api_call_params}"
        )

        try:
            # GPT-5 models may not support streaming in some orgs; gracefully degrade
            if stream and ("gpt-5" in api_call_params.get("model", "")):
                non_stream_params = api_call_params.copy()
                non_stream_params["stream"] = False
                non_stream_result = await self.client.chat.completions.create(
                    **non_stream_params
                )
                logger.debug(
                    "Successfully created completion (non-stream) - wrapping as stream"
                )

                # Build a minimal async generator that yields one chunk with delta.content
                from types import SimpleNamespace

                async def single_chunk_generator():
                    content = None
                    try:
                        if non_stream_result.choices:
                            choice0 = non_stream_result.choices[0]
                            # Handle different SDK response structures
                            if hasattr(choice0, "message") and getattr(
                                choice0.message, "content", None
                            ):
                                content = choice0.message.content
                            elif hasattr(choice0, "delta") and getattr(
                                choice0.delta, "content", None
                            ):
                                content = choice0.delta.content
                    except Exception:
                        content = None
                    chunk = SimpleNamespace(
                        choices=[
                            SimpleNamespace(delta=SimpleNamespace(content=content))
                        ]
                    )
                    yield chunk

                if context and hasattr(context, "add_llm_metrics"):
                    return self._wrap_stream_with_metrics(
                        single_chunk_generator(), messages, model, context
                    )
                return single_chunk_generator()

            # Normal path
            result = await self.client.chat.completions.create(**api_call_params)
            logger.debug(f"Successfully created {operation_type}")

            # Add metrics to context if available
            if context and hasattr(context, "add_llm_metrics"):
                # For streaming, we need to wrap the result to count tokens
                if stream:
                    return self._wrap_stream_with_metrics(
                        result, messages, model, context
                    )
                else:
                    # For non-streaming, calculate metrics immediately
                    if result.usage:
                        input_tokens = result.usage.prompt_tokens
                        output_tokens = result.usage.completion_tokens
                        cost = self.cost_calculator.calculate_cost(
                            input_tokens, output_tokens, model
                        )

                        # Calculate context window usage
                        context_window_size = None
                        context_usage_percentage = None
                        if self.enable_token_counting:
                            tokens_used, window_size, usage_pct = (
                                self.token_counter.get_context_window_usage(
                                    messages, model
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
                            model,
                            context_window_size,
                            context_usage_percentage,
                        )
                        # Also add per-request primary-call metrics for UI display
                        try:
                            context.add_custom_metric(
                                "primary_input_tokens", input_tokens
                            )
                            context.add_custom_metric(
                                "primary_output_tokens", output_tokens
                            )
                            context.add_custom_metric(
                                "primary_total_tokens", (input_tokens + output_tokens)
                            )
                            context.add_custom_metric("primary_model", model)
                            if (
                                context_window_size is not None
                                and context_usage_percentage is not None
                            ):
                                context.add_custom_metric(
                                    "primary_context_window_size", context_window_size
                                )
                                context.add_custom_metric(
                                    "primary_context_usage_percentage",
                                    context_usage_percentage,
                                )
                        except Exception:
                            pass

            return result
        except (APIConnectionError, APITimeoutError) as e:
            self._handle_llm_error(f"create_{operation_type}", e)
