"""
LiteLLM Service Implementation

Drop-in replacement for OpenAICompletionService that supports 100+ LLM providers
while maintaining the exact same interface and features.
"""

from __future__ import annotations
import asyncio
import os
from typing import Optional, Dict, Any, List

import litellm

from framework.models.core_models import LLMParams
from framework.logging.enhanced_logger import get_logger
from .llm_service import LLMService
from .token_counter import TokenCounter, default_token_counter
from .cost_calculator import CostCalculator, default_cost_calculator

logger = get_logger()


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
        token_counter: Optional[TokenCounter] = None,
        cost_calculator: Optional[CostCalculator] = None,
        # LiteLLM specific features
        fallback_models: Optional[List[str]] = None,
        request_timeout: int = 60,
        enable_fallbacks: bool = True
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
        # Provider capability matrix (minimal; extend as needed)
        # supports_tools_in_stream: whether provider reliably emits tool_call ids in stream
        # allow_response_format: whether response_format/json schema is accepted in stream
        # first_token_timeout: seconds to wait for first streamed chunk before surfacing error
        self.provider_caps: Dict[str, Dict[str, Any]] = {
            "openai": {"supports_tools_in_stream": True, "allow_response_format": True, "first_token_timeout": 20},
            "anthropic": {"supports_tools_in_stream": True, "allow_response_format": True, "first_token_timeout": 30},
            "xai": {"supports_tools_in_stream": False, "allow_response_format": False, "first_token_timeout": 45},
        }
    
    def _prepare_llm_params(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool,
        tools: Optional[list[dict]] = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        frequency_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        stop: Optional[List[str]] = None,
        seed: Optional[int] = None,
    ) -> LLMParams:
        """Prepare parameters for LLM request (same interface as OpenAI service)."""
        # GPT-5 models only support default temperature=1
        adjusted_temperature = 1.0 if ("gpt-5" in model) else temperature

        return LLMParams(
            model=model,
            temperature=adjusted_temperature,
            messages=messages,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            **({"max_tokens": max_tokens} if max_tokens is not None else {}),
            **({"top_p": top_p} if top_p is not None else {}),
            **({"frequency_penalty": frequency_penalty} if frequency_penalty is not None else {}),
            **({"presence_penalty": presence_penalty} if presence_penalty is not None else {}),
            **({"stop": stop} if stop is not None else {}),
            **({"seed": seed} if seed is not None else {}),
        )
    
    def _calculate_usage_metrics(
        self, 
        messages: list, 
        response_tokens: int, 
        model: str
    ) -> Dict[str, Any]:
        """Calculate token usage and cost metrics (same as OpenAI service)."""
        metrics = {
            "input_tokens": 0,
            "output_tokens": response_tokens,
            "total_tokens": response_tokens,
            "cost": 0.0,
            "model": model
        }
        
        if self.enable_token_counting:
            input_tokens = self.token_counter.count_message_tokens(messages, model)
            metrics["input_tokens"] = input_tokens
            metrics["total_tokens"] = input_tokens + response_tokens
            
            if self.enable_cost_tracking:
                cost = self.cost_calculator.calculate_cost(input_tokens, response_tokens, model)
                metrics["cost"] = cost
                
                # Update running totals
                self.total_tokens += metrics["total_tokens"]
                self.total_cost += cost
        
        self.total_requests += 1
        return metrics
    
    def get_usage_stats(self) -> Dict[str, Any]:
        """Get usage statistics for this service instance."""
        return {
            "total_requests": self.total_requests,
            "total_tokens": self.total_tokens,
            "total_cost": self.total_cost,
            "avg_tokens_per_request": self.total_tokens / self.total_requests if self.total_requests > 0 else 0,
            "avg_cost_per_request": self.total_cost / self.total_requests if self.total_requests > 0 else 0.0,
            "token_counting_enabled": self.enable_token_counting,
            "cost_tracking_enabled": self.enable_cost_tracking,
            "default_model": self.default_model,
            "fallback_models": self.fallback_models
        }
    
    def reset_usage_stats(self):
        """Reset usage statistics."""
        self.total_requests = 0
        self.total_tokens = 0
        self.total_cost = 0.0
        logger.info("LiteLLM usage statistics reset")
    
    async def _wrap_stream_with_metrics(self, stream_generator, messages, model, context, litellm_params: Optional[Dict[str, Any]] = None):
        """Wrap streaming response to calculate metrics (same as OpenAI service),
        with graceful fallback to non-stream on provider mid-stream errors."""
        output_tokens = 0
        input_tokens_added = False
        provider = (model.split("/", 1)[0] if "/" in model else "openai").lower()
        caps = self.provider_caps.get(provider, self.provider_caps["openai"])  # default to openai caps
        
        # Get context window usage and token count in one call
        if self.enable_token_counting:
            input_tokens, context_window, base_usage_percentage = self.token_counter.get_context_window_usage(messages, model)
        else:
            input_tokens = 0
            context_window = None
            base_usage_percentage = None

        # Tool call id synthesis counter
        tool_call_seq = 0
        content_seen = False
        tool_calls_seen = False
        
        def _extract_delta_content(stream_chunk: Any) -> Optional[str]:
            """Robustly extract delta.content from various provider chunk shapes."""
            try:
                # Dict-like chunks
                if isinstance(stream_chunk, dict):
                    choices = stream_chunk.get("choices") or []
                    if choices:
                        choice0 = choices[0]
                        if isinstance(choice0, dict):
                            delta = choice0.get("delta")
                            if isinstance(delta, dict):
                                return delta.get("content")
                        else:
                            delta = getattr(choice0, "delta", None)
                            if delta is not None:
                                return getattr(delta, "content", None)
                    return None
                # Object-like chunks
                if hasattr(stream_chunk, "choices") and stream_chunk.choices:
                    choice0 = stream_chunk.choices[0]
                    delta = getattr(choice0, "delta", None)
                    if delta is not None:
                        return getattr(delta, "content", None)
                return None
            except Exception:
                return None

        def _extract_tool_calls(stream_chunk: Any) -> Optional[List[Dict[str, Any]]]:
            """Extract tool_calls from chunk if present, normalizing shape to OpenAI-like.
            If ids are missing, synthesize deterministic ids for this stream.
            """
            try:
                nonlocal tool_call_seq
                # Dict-like
                choice0 = None
                if isinstance(stream_chunk, dict):
                    choices = stream_chunk.get("choices") or []
                    if choices:
                        c0 = choices[0]
                        if isinstance(c0, dict):
                            delta = c0.get("delta") or {}
                            tcs = delta.get("tool_calls")
                            if not tcs:
                                return None
                            from types import SimpleNamespace
                            norm = []
                            for tc in tcs:
                                if isinstance(tc, dict):
                                    tc_id = tc.get("id")
                                    if not tc_id:
                                        tool_call_seq += 1
                                        tc_id = f"tc_{tool_call_seq:04d}"
                                    fn = tc.get("function") or {}
                                    norm.append(SimpleNamespace(
                                        id=tc_id,
                                        type=tc.get("type", "function"),
                                        function=SimpleNamespace(
                                            name=(fn.get("name") if isinstance(fn, dict) else None),
                                            arguments=(fn.get("arguments") if isinstance(fn, dict) else None)
                                        )
                                    ))
                            return norm
                        else:
                            # Object-like
                            choice0 = c0
                elif hasattr(stream_chunk, "choices") and stream_chunk.choices:
                    choice0 = stream_chunk.choices[0]
                if choice0 is not None:
                    delta = getattr(choice0, "delta", None)
                    tcs = getattr(delta, "tool_calls", None) if delta is not None else None
                    if not tcs:
                        return None
                    from types import SimpleNamespace
                    norm = []
                    for tc in tcs:
                        # tc may be SimpleNamespace
                        tc_id = getattr(tc, "id", None)
                        if not tc_id:
                            tool_call_seq += 1
                            tc_id = f"tc_{tool_call_seq:04d}"
                        fn = getattr(tc, "function", None)
                        fn_name = getattr(fn, "name", None) if fn is not None else None
                        fn_args = getattr(fn, "arguments", None) if fn is not None else None
                        norm.append(SimpleNamespace(
                            id=tc_id,
                            type=getattr(tc, "type", "function"),
                            function=SimpleNamespace(name=fn_name, arguments=fn_args)
                        ))
                    return norm
                return None
            except Exception:
                return None

        # Wrap the generator to count tokens and add metrics incrementally
        try:
            # First-token guard
            first_token_timeout = caps.get("first_token_timeout", 20)
            try:
                first_chunk = await asyncio.wait_for(stream_generator.__anext__(), timeout=first_token_timeout)
            except Exception as ft_err:
                raise ft_err

            # Process first chunk
            from types import SimpleNamespace
            content_text = _extract_delta_content(first_chunk)
            tool_calls = _extract_tool_calls(first_chunk)
            finish_reason = None
            try:
                if isinstance(first_chunk, dict):
                    choices = first_chunk.get("choices") or []
                    if choices:
                        finish_reason = choices[0].get("finish_reason")
                elif hasattr(first_chunk, "choices") and first_chunk.choices:
                    finish_reason = getattr(first_chunk.choices[0], "finish_reason", None)
            except Exception:
                finish_reason = None

            emit_first = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=content_text, tool_calls=tool_calls),
                        finish_reason=finish_reason,
                    )
                ]
            )
            yield emit_first
            if content_text:
                content_seen = True
            if tool_calls:
                tool_calls_seen = True

            # Continue with remaining chunks
            async for chunk in stream_generator:
                # Normalize chunk to OpenAI-like shape for downstream consumer (Agent.chat)
                from types import SimpleNamespace
                emit_chunk = None

                # Attempt to extract content and finish_reason from various shapes
                content_text = _extract_delta_content(chunk)
                tool_calls = _extract_tool_calls(chunk)
                finish_reason = None
                try:
                    if isinstance(chunk, dict):
                        choices = chunk.get("choices") or []
                        if choices:
                            fr = choices[0].get("finish_reason")
                            finish_reason = fr
                    elif hasattr(chunk, "choices") and chunk.choices:
                        finish_reason = getattr(chunk.choices[0], "finish_reason", None)
                except Exception:
                    finish_reason = None

                if content_text is not None or tool_calls is not None or finish_reason is not None:
                    emit_chunk = SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(content=content_text, tool_calls=tool_calls),
                                finish_reason=finish_reason,
                            )
                        ]
                    )
                else:
                    # Fallback to original if already object-like with choices
                    if hasattr(chunk, "choices"):
                        emit_chunk = chunk
                    else:
                        # Last-resort: synthesize empty delta to keep stream progressing
                        emit_chunk = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason=None)])

                # Forward normalized chunk downstream
                yield emit_chunk
                if content_text:
                    content_seen = True
                if tool_calls:
                    tool_calls_seen = True

                # Add input tokens on first chunk (only once)
                if not input_tokens_added and self.enable_token_counting and input_tokens > 0:
                    context_window_size = context_window
                    context_usage_percentage = base_usage_percentage

                    if self.enable_cost_tracking:
                        input_cost = self.cost_calculator.calculate_cost(input_tokens, 0, model)
                        context.add_llm_metrics(input_tokens, 0, input_cost, model,
                                                context_window_size, context_usage_percentage)
                    else:
                        context.add_llm_metrics(input_tokens, 0, 0.0, model,
                                                context_window_size, context_usage_percentage)
                    input_tokens_added = True

                # Count tokens in the chunk and update context immediately
                if self.enable_token_counting:
                    ct = content_text if content_text is not None else _extract_delta_content(chunk)
                    if ct:
                        token_count = self.token_counter.count_tokens(ct, model)
                        output_tokens += token_count
                        if self.enable_cost_tracking:
                            incremental_cost = self.cost_calculator.calculate_cost(0, token_count, model)
                            context.add_llm_metrics(0, token_count, incremental_cost, model, None, None)
                        else:
                            context.add_llm_metrics(0, token_count, 0.0, model, None, None)
        except Exception as stream_error:
            # Surface streaming error to caller; do not silently degrade to non-stream
            logger.warning(f"Stream error encountered: {stream_error}")
            raise

        # If no content and no tool calls were produced during streaming, fallback to non-streaming once
        if not content_seen and not tool_calls_seen:
            try:
                non_stream_params = (litellm_params or {}).copy()
                non_stream_params["stream"] = False
                from types import SimpleNamespace
                non_stream_result = await litellm.acompletion(**non_stream_params)
                # Extract content from non-stream result
                content = None
                try:
                    if hasattr(non_stream_result, "choices") and non_stream_result.choices:
                        choice0 = non_stream_result.choices[0]
                        if hasattr(choice0, "message") and getattr(choice0.message, "content", None):
                            content = choice0.message.content
                        elif hasattr(choice0, "delta") and getattr(choice0.delta, "content", None):
                            content = choice0.delta.content
                    elif isinstance(non_stream_result, dict):
                        choices = non_stream_result.get("choices") or []
                        if choices:
                            c0 = choices[0]
                            if isinstance(c0, dict):
                                msg = c0.get("message", {})
                                content = msg.get("content") or c0.get("text")
                except Exception:
                    content = None
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content), finish_reason=None)])
                if content:
                    content_seen = True
            except Exception as e:
                logger.warning(f"Non-stream fallback after empty stream failed: {e}")

        # After streaming completes, finalize context window usage to include output tokens
        if self.enable_token_counting and context_window is not None:
            try:
                total_tokens_used = input_tokens + output_tokens
                final_usage_percentage = (total_tokens_used / context_window) * 100.0
                # Update latest context metrics
                context.add_llm_metrics(0, 0, 0.0, model, context_window, final_usage_percentage)
                # Capture per-request metrics for UI consumption
                try:
                    context.add_custom_metric("primary_input_tokens", input_tokens)
                    context.add_custom_metric("primary_output_tokens", output_tokens)
                    context.add_custom_metric("primary_total_tokens", total_tokens_used)
                    context.add_custom_metric("primary_model", model)
                    context.add_custom_metric("primary_context_window_size", context_window)
                    context.add_custom_metric("primary_context_usage_percentage", final_usage_percentage)
                except Exception:
                    pass
            except Exception:
                pass
    
    async def create_chat_completion(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: Optional[list[dict]] = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
        max_tokens: Optional[int] = None,
        top_p: Optional[float] = None,
        frequency_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        stop: Optional[List[str]] = None,
        seed: Optional[int] = None,
        context: Optional[Any] = None,
    ) -> Any:
        """
        Create chat completions using LiteLLM (supports 100+ providers).
        
        Maintains exact same interface as OpenAICompletionService for drop-in replacement.
        """
        # Use provided model or fall back to default
        target_model = model or self.default_model
        
        # Adjust temperature for GPT-5 family
        adjusted_temperature = 1.0 if ("gpt-5" in target_model) else temperature
        # Force non-stream for GPT-5 family to avoid org verification requirement
        adjusted_stream = False if (stream and ("gpt-5" in target_model)) else stream

        # Prepare parameters (same interface as OpenAI service)
        params = self._prepare_llm_params(
            messages=messages,
            model=target_model,
            temperature=adjusted_temperature,
            stream=adjusted_stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            max_tokens=max_tokens,
            top_p=top_p,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            stop=stop,
            seed=seed,
        )
        
        # Convert to LiteLLM parameters
        litellm_params = {
            "model": target_model,
            "messages": messages,
            "temperature": adjusted_temperature,
            "stream": adjusted_stream,
        }
        
        # Add optional parameters (provider-aware)
        if tools:
            # X.ai Grok streaming can error on tool-call deltas lacking ids; avoid tool schemas for xai/*
            provider = target_model.split("/", 1)[0] if "/" in target_model else "openai"
            caps = self.provider_caps.get(provider, self.provider_caps["openai"])  # default caps
            if caps.get("supports_tools_in_stream", True):
                litellm_params["tools"] = tools
                if tool_choice and tool_choice != "auto":
                    litellm_params["tool_choice"] = tool_choice
        
        if response_format:
            provider = target_model.split("/", 1)[0] if "/" in target_model else "openai"
            caps = self.provider_caps.get(provider, self.provider_caps["openai"])  # default caps
            if caps.get("allow_response_format", True):
                litellm_params["response_format"] = response_format

        # Optional sampling and limits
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
        
        operation_type = "stream" if stream else "completion"
        logger.debug(f"Creating {operation_type} with LiteLLM model '{target_model}' and temperature {temperature}")
        
        try:
            # Create models list for fallbacks
            models = [target_model] + self.fallback_models if self.enable_fallbacks else [target_model]
            
            if adjusted_stream and ("gpt-5" in target_model):
                # Degrade to non-stream for GPT-5 if streaming unsupported in org
                non_stream_params = litellm_params.copy()
                non_stream_params["stream"] = False
                result = await litellm.acompletion(**non_stream_params)
            else:
                # For streaming or non-streaming
                result = await litellm.acompletion(**litellm_params)
            
            logger.debug(f"Successfully created {operation_type} with LiteLLM")
            
            # Add metrics to context if available (same as OpenAI service)
            if context and hasattr(context, 'add_llm_metrics'):
                if stream:
                    # For streaming, we need to wrap the result to count tokens
                    return self._wrap_stream_with_metrics(result, messages, target_model, context, litellm_params)
                else:
                    # For non-streaming, calculate metrics immediately
                    if hasattr(result, 'usage') and result.usage:
                        input_tokens = result.usage.prompt_tokens
                        output_tokens = result.usage.completion_tokens
                        cost = self.cost_calculator.calculate_cost(input_tokens, output_tokens, target_model)
                        
                        # Calculate context window usage
                        context_window_size = None
                        context_usage_percentage = None
                        if self.enable_token_counting:
                            tokens_used, window_size, base_usage_pct = self.token_counter.get_context_window_usage(messages, target_model)
                            if window_size is not None:
                                total_tokens_used = tokens_used + output_tokens
                                context_window_size = window_size
                                context_usage_percentage = (total_tokens_used / window_size) * 100.0
                        
                        context.add_llm_metrics(input_tokens, output_tokens, cost, target_model,
                                              context_window_size, context_usage_percentage)
                        # Expose per-request metrics
                        try:
                            context.add_custom_metric("primary_input_tokens", input_tokens)
                            context.add_custom_metric("primary_output_tokens", output_tokens)
                            context.add_custom_metric("primary_total_tokens", (input_tokens + output_tokens))
                            context.add_custom_metric("primary_model", target_model)
                            if context_window_size is not None and context_usage_percentage is not None:
                                context.add_custom_metric("primary_context_window_size", context_window_size)
                                context.add_custom_metric("primary_context_usage_percentage", context_usage_percentage)
                        except Exception:
                            pass
            
            return result
            
        except Exception as e:
            logger.error(f"LiteLLM {operation_type} failed with model '{target_model}': {e}")
            
            # Provider-aware immediate fallback: if streaming failed before first token, try non-stream
            if stream:
                try:
                    logger.info(f"Attempting non-stream fallback with same model due to streaming error")
                    non_stream_params = litellm_params.copy()
                    non_stream_params["stream"] = False
                    non_stream_result = await litellm.acompletion(**non_stream_params)

                    # If caller requested stream, wrap non-stream result into a single-chunk async generator
                    if context and hasattr(context, 'add_llm_metrics'):
                        from types import SimpleNamespace
                        async def single_chunk_generator_from_result():
                            content = None
                            try:
                                if hasattr(non_stream_result, "choices") and non_stream_result.choices:
                                    choice0 = non_stream_result.choices[0]
                                    if hasattr(choice0, "message") and getattr(choice0.message, "content", None):
                                        content = choice0.message.content
                                    elif hasattr(choice0, "delta") and getattr(choice0.delta, "content", None):
                                        content = choice0.delta.content
                                elif isinstance(non_stream_result, dict):
                                    choices = non_stream_result.get("choices") or []
                                    if choices:
                                        choice0 = choices[0]
                                        if isinstance(choice0, dict):
                                            msg = choice0.get("message", {})
                                            content = msg.get("content") or choice0.get("text")
                            except Exception:
                                content = None
                            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])

                        return self._wrap_stream_with_metrics(single_chunk_generator_from_result(), messages, target_model, context, non_stream_params)
                    else:
                        # Return raw non-stream result (caller not tracking metrics)
                        return non_stream_result
                except Exception as non_stream_fallback_error:
                    logger.warning(f"Non-stream fallback with same model also failed: {non_stream_fallback_error}")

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
                        if context and hasattr(context, 'add_llm_metrics'):
                            if stream:
                                return self._wrap_stream_with_metrics(result, messages, fallback_model, context, fallback_params)
                            else:
                                if hasattr(result, 'usage') and result.usage:
                                    input_tokens = result.usage.prompt_tokens
                                    output_tokens = result.usage.completion_tokens
                                    cost = self.cost_calculator.calculate_cost(input_tokens, output_tokens, fallback_model)
                                    
                                    # Calculate context window usage
                                    context_window_size = None
                                    context_usage_percentage = None
                                    if self.enable_token_counting:
                                        tokens_used, window_size, usage_pct = self.token_counter.get_context_window_usage(messages, fallback_model)
                                        if window_size is not None:
                                            total_tokens_used = tokens_used + output_tokens
                                            context_window_size = window_size
                                            context_usage_percentage = (total_tokens_used / window_size) * 100.0
                                    
                                    context.add_llm_metrics(input_tokens, output_tokens, cost, fallback_model,
                                                          context_window_size, context_usage_percentage)
                                    try:
                                        context.add_custom_metric("primary_input_tokens", input_tokens)
                                        context.add_custom_metric("primary_output_tokens", output_tokens)
                                        context.add_custom_metric("primary_total_tokens", (input_tokens + output_tokens))
                                        context.add_custom_metric("primary_model", fallback_model)
                                        if context_window_size is not None and context_usage_percentage is not None:
                                            context.add_custom_metric("primary_context_window_size", context_window_size)
                                            context.add_custom_metric("primary_context_usage_percentage", context_usage_percentage)
                                    except Exception:
                                        pass
                        
                        return result
                        
                    except Exception as fallback_error:
                        logger.warning(f"Fallback model '{fallback_model}' also failed: {fallback_error}")
                        continue
            
            # If all models failed, raise the original error
            raise e 