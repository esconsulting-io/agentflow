"""
Centralized batch processing service for LLM operations.
"""

import asyncio
from collections.abc import Callable
import contextlib
import json
from typing import Any

from framework.cancellation import OperationCancelled
from framework.llm.model_registry import ReasoningConfig
from framework.logging.enhanced_logger import get_logger
from framework.utils.serialization import cleanup_json_response

logger = get_logger()


def _record_batch_result_count_mismatch(
    *,
    expected: int,
    actual: int,
    model: str,
) -> None:
    logger.error(
        "LLM batch returned mismatched provider result count",
        event="llm.batch.result_count_mismatch",
        data={
            "expected": expected,
            "actual": actual,
            "model": model,
        },
    )
    with contextlib.suppress(Exception):
        from framework.observability.metrics import safe_increment

        safe_increment(
            "llm_batch_result_count_mismatch",
            tags=[
                f"model:{model}",
            ],
        )


class BatchLLMService:
    """
    General-purpose batch processing service for LLM operations.

    Simple interface: provide items and prompts, get results.
    """

    def __init__(self, llm_service):
        """
        Initialize with LLM service.

        Args:
            llm_service: The LiteLLM service instance
        """
        self.llm_service = llm_service

    async def process_batch(
        self,
        items: list[Any],
        build_messages: Callable[[Any], list[dict]],
        model: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_format: dict | None = None,
        reasoning: ReasoningConfig | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        max_concurrent: int = 10,
        tenant_id: str | None = None,
        cancellation_token: asyncio.Event | None = None,
        usage_event_keys: list[str | None] | None = None,
        context: Any | None = None,
        allow_model_policy_fallback: bool = True,
    ) -> list[dict]:
        """
        Process a batch of items through the LLM.

        Args:
            items: List of items to process
            build_messages: Function that takes an item and returns messages list
            model: Model to use
            temperature: Temperature setting
            max_tokens: Max tokens for response
            response_format: Optional response format (e.g., JSON schema)
            max_concurrent: Max concurrent LLM calls
            tenant_id: Tenant ID for multi-tenant support

        Returns:
            List of results with structure:
            [
                {"success": True, "result": <parsed_result>, "error": None},
                {"success": False, "result": None, "error": "error message"},
                ...
            ]
        """
        if not items:
            return []
        if cancellation_token and cancellation_token.is_set():
            raise OperationCancelled("batch")

        # Build message sets for all valid items. Record per-index build errors
        # so we can return {success: False, ...} for them later without
        # round-tripping placeholder prompts through the LLM.
        message_sets: list[list[dict]] = []
        message_index_map: list[int] = []
        message_usage_event_keys: list[str | None] = []
        build_errors: dict[int, str] = {}
        if usage_event_keys is not None and len(usage_event_keys) != len(items):
            raise ValueError("usage_event_keys length must match items length")
        for index, item in enumerate(items):
            if cancellation_token and cancellation_token.is_set():
                raise OperationCancelled("batch")
            try:
                messages = build_messages(item)
                message_sets.append(messages)
                message_index_map.append(index)
                message_usage_event_keys.append(usage_event_keys[index] if usage_event_keys is not None else None)
            except Exception as e:  # noqa: BLE001 — caller-supplied callback; per-item failure must not abort the batch
                logger.error(f"Failed to build messages for item {index}: {e}")
                build_errors[index] = f"build_messages failed: {e}"

        # Process valid items only; failed builders already have result slots.
        llm_results: list[dict] = []
        if message_sets:
            llm_results = await self.llm_service.create_batch_completion(
                message_sets=message_sets,
                model=model,
                temperature=temperature,
                max_concurrent=max_concurrent,
                stream=False,
                response_format=response_format,
                max_tokens=max_tokens,
                reasoning=reasoning,
                top_p=top_p,
                frequency_penalty=frequency_penalty,
                presence_penalty=presence_penalty,
                tenant_id=tenant_id,
                cancellation_token=cancellation_token,
                usage_event_keys=message_usage_event_keys,
                context=context,
                allow_model_policy_fallback=allow_model_policy_fallback,
            )
        if len(llm_results) != len(message_index_map):
            _record_batch_result_count_mismatch(
                expected=len(message_index_map),
                actual=len(llm_results),
                model=model,
            )
            raise RuntimeError(
                f"LLM batch returned {len(llm_results)} result(s) for {len(message_index_map)} submitted item(s)"
            )
        llm_results_by_index = dict(zip(message_index_map, llm_results, strict=True))

        # Format results
        results = []
        for index, _item in enumerate(items):
            if index in build_errors:
                results.append({"success": False, "result": None, "error": build_errors[index]})
                continue

            llm_result = llm_results_by_index[index]
            if not llm_result.get("success"):
                results.append({"success": False, "result": None, "error": llm_result.get("error", "Unknown error")})
                continue

            content = llm_result.get("content")

            # Parse JSON if response_format was used
            if response_format and content:
                try:
                    if isinstance(content, str):
                        content = cleanup_json_response(content)
                        if content.startswith("```json"):
                            start = content.find("{")
                            end = content.rfind("}") + 1
                            if end > start:
                                content = content[start:end]
                        elif content.startswith("```"):
                            lines = content.split("\n")
                            content = "\n".join([line for line in lines if not line.strip().startswith("```")])

                        # Parse JSON
                        content = json.loads(content)
                except json.JSONDecodeError as e:
                    logger.warning(f"Failed to parse JSON response: {e}")
                    results.append({"success": False, "result": None, "error": f"Invalid JSON response: {e}"})
                    continue

            result = {"success": True, "result": content, "error": None}
            if "model" in llm_result:
                result["model"] = llm_result["model"]
            results.append(result)

        return results


__all__ = ["BatchLLMService"]
