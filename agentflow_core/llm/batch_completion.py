# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""Run multiple chat completions with bounded concurrency and per-request accounting."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from agentflow_core.cancellation import OperationCancelled
from agentflow_core.llm.billing.errors import LLMUsageAccountingError
from agentflow_core.llm.billing.provider_usage_pricing import response_model_name
from agentflow_core.llm.billing.usage_recording import resolve_usage_event_key
from agentflow_core.llm.capacity import bulk_provider_work
from agentflow_core.llm.model_dispatch import _LAST_EXECUTION_COST_USD
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.llm.stream_protocol import _redact_provider_diagnostic
from agentflow_core.llm.usage_helpers import usage_field
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger

if TYPE_CHECKING:
    from agentflow_core.llm.litellm_service import LiteLLMService

logger = get_logger()


async def create_batch_completion(
    self: LiteLLMService,
    message_sets: list[list[dict]],
    model: str,
    temperature: float | None = None,
    max_concurrent: int = 10,
    tools: list[dict] | None = None,
    tool_choice: str | dict[str, Any] | None = "auto",
    response_format: dict[str, Any] | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    verbosity: str | None = None,
    stop: list[str] | None = None,
    seed: int | None = None,
    reasoning: ReasoningConfig | None = None,
    tenant_id: str | None = None,
    cancellation_token: asyncio.Event | None = None,
    usage_event_keys: list[str | None] | None = None,
    context: Any | None = None,
    allow_model_policy_fallback: bool = True,
) -> list[dict[str, Any]]:
    """
    Create multiple chat completions in parallel with concurrency control.

    Args:
        message_sets: List of message lists (one per item to process)
        model: Model to use for all completions
        temperature: Temperature for all completions
        max_concurrent: Maximum concurrent LLM calls (default: 10)
        ... (all other params same as create_chat_completion)

    Returns:
        List of dicts
    """
    if not message_sets:
        return []
    if usage_event_keys is not None and len(usage_event_keys) != len(message_sets):
        raise ValueError("usage_event_keys length must match message_sets length")
    if cancellation_token and cancellation_token.is_set():
        raise OperationCancelled("batch")

    if type(max_concurrent) is not int or max_concurrent < 1:
        raise ValueError("max_concurrent must be a positive integer")

    semaphore = asyncio.Semaphore(max_concurrent)

    async def process_single(messages: list[dict], usage_event_key: str | None) -> dict[str, Any]:
        """Process a single completion with error handling"""
        async with semaphore:
            try:
                if cancellation_token and cancellation_token.is_set():
                    raise OperationCancelled("batch")
                cost_token = _LAST_EXECUTION_COST_USD.set(None)
                try:
                    result: Any = await self.create_chat_completion(
                        messages=messages,
                        model=model,
                        temperature=temperature,
                        stream=False,
                        tools=tools,
                        tool_choice=tool_choice,
                        response_format=response_format,
                        max_tokens=max_tokens,
                        top_p=top_p,
                        frequency_penalty=frequency_penalty,
                        presence_penalty=presence_penalty,
                        verbosity=verbosity,
                        stop=stop,
                        seed=seed,
                        reasoning=reasoning,
                        tenant_id=tenant_id,
                        usage_event_key=usage_event_key,
                        context=context,
                        allow_model_policy_fallback=allow_model_policy_fallback,
                    )
                    exact_execution_cost = _LAST_EXECUTION_COST_USD.get()
                finally:
                    _LAST_EXECUTION_COST_USD.reset(cost_token)

                if exact_execution_cost is None:
                    raise LLMUsageAccountingError("Successful batch item omitted its exact execution charge")

                choices = usage_field(result, "choices")
                message = usage_field(choices[0], "message") if choices else None
                usage = usage_field(result, "usage")
                if usage is not None and not isinstance(result, dict):
                    usage = {
                        key: usage_field(usage, key) for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                    }

                return {
                    "success": True,
                    "content": usage_field(message, "content"),
                    "usage": usage,
                    "cost": exact_execution_cost,
                    "model": response_model_name(result, model),
                    "error": None,
                }

            except OperationCancelled:
                return {
                    "success": False,
                    "content": None,
                    "usage": None,
                    "cost": None,
                    "model": model,
                    "error": "Operation cancelled by user request",
                }
            except (ConnectionError, TimeoutError, ValueError, RuntimeError) as e:
                redacted_error = _redact_provider_diagnostic(e)
                runtime_events.log_llm_batch_item_failed(logger, redacted_error)
                return {
                    "success": False,
                    "content": None,
                    "usage": None,
                    "cost": None,
                    "model": model,
                    "error": redacted_error,
                }

    # Process all items in parallel with concurrency control
    usage_keys = (
        [resolve_usage_event_key(key) for key in usage_event_keys]
        if usage_event_keys is not None
        else [None] * len(message_sets)
    )
    if usage_event_keys is not None and len(set(usage_keys)) != len(usage_keys):
        raise ValueError("Each batch item requires a distinct usage_event_key")
    tasks = [process_single(messages, usage_key) for messages, usage_key in zip(message_sets, usage_keys, strict=True)]
    with bulk_provider_work():
        results = await asyncio.gather(*tasks, return_exceptions=True)

    # Convert any unexpected exceptions to error results
    final_results = []
    for result in results:
        if isinstance(result, BaseException):
            # gather(return_exceptions=True) returns cancellation as a value too.
            if not isinstance(result, Exception):
                raise result
            redacted_error = _redact_provider_diagnostic(result)
            runtime_events.log_llm_batch_failed(logger, redacted_error)
            final_results.append(
                {
                    "success": False,
                    "content": None,
                    "usage": None,
                    "cost": None,
                    "model": model,
                    "error": f"Unexpected error: {redacted_error}",
                }
            )
        else:
            final_results.append(result)
    if cancellation_token and cancellation_token.is_set():
        raise OperationCancelled("batch")

    # Calculate aggregate stats
    total_succeeded = sum(1 for r in final_results if r["success"])
    total_failed = len(final_results) - total_succeeded
    total_cost = sum(r.get("cost", 0) or 0 for r in final_results)

    logger.info(
        f"Batch completion finished: {total_succeeded}/{len(message_sets)} succeeded, "
        f"{total_failed} failed, total_cost=${total_cost:.4f}"
    )

    return final_results
