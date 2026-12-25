"""
Task executor for LLM batch operations.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agentflow_core.llm.batch_service import BatchLLMService
from agentflow_core.llm.labeling_templates import LABELING_TEMPLATES
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.service_registry import ServiceRegistry

logger = get_logger()


@dataclass
class OperationItem:
    """Single item to process."""

    id: str | None
    payload: dict[str, Any]
    messages: list[dict[str, Any]] | None = None


@dataclass
class OperationConfig:
    """Normalized configuration for batch execution."""

    operation: str | None
    system_prompt: str | None
    user_prompt_template: str | None
    template_name: str | None
    response_format: dict[str, Any] | None
    model: str | None
    temperature: float | None
    max_tokens: int | None
    items: list[OperationItem]
    reasoning: ReasoningConfig | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    allow_model_policy_fallback: bool = True

    def resolved_response_format(self) -> dict[str, Any] | None:
        """Use the explicit format or the named template's default for both batch modes."""
        if self.response_format is not None:
            return self.response_format
        template = LABELING_TEMPLATES.get(self.template_name) if self.template_name else None
        return template.get("response_format") if template else None


def build_message_builder(config: OperationConfig) -> Callable[[OperationItem], list[dict]]:
    """
    Produce a message builder function based on the supplied configuration.

    Priority order:
        1. Per-item explicit messages
        2. Template name (from LABELING_TEMPLATES)
        3. System + user template
        4. Default fallback using the raw payload
    """

    template = LABELING_TEMPLATES.get(config.template_name) if config.template_name else None

    def build(item: OperationItem) -> list[dict]:
        if item.messages:
            return item.messages

        system_prompt = config.system_prompt
        user_template = config.user_prompt_template

        if template:
            system_prompt = template["system"]
            user_template = template["user_template"]

        if not user_template:
            # fallback to raw content
            content = item.payload.get("content") or item.payload
            user_template_local = "{content}"
            format_payload = {"content": content}
        else:
            user_template_local = user_template
            format_payload = item.payload

        try:
            user_prompt = user_template_local.format(**format_payload)
        except KeyError as exc:
            raise ValueError(f"Missing key '{exc.args[0]}' in item payload for user_prompt_template") from exc

        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        return messages

    return build


async def execute_operation(
    config: OperationConfig,
    tenant_id: str | None,
    max_concurrent: int = 10,
    cancellation_token: asyncio.Event | None = None,
    usage_event_keys: list[str | None] | None = None,
    context: Any | None = None,
) -> list[dict[str, Any]]:
    """Run the supplied operation synchronously and return normalized results."""

    if not config.items:
        return []

    batch_service = ServiceRegistry.get("batch_service", BatchLLMService)

    message_builder = build_message_builder(config)

    resolved_response_format = config.resolved_response_format()
    model = config.model
    if model is None:
        response_format_type = resolved_response_format.get("type") if resolved_response_format else None
        model = (
            await resolve_tenant_model(
                tenant_id,
                None,
                task=f"the {config.operation or 'batch'} operation",
                require_json_object=response_format_type == "json_object",
                require_json_schema=response_format_type == "json_schema",
            )
        ).model

    results = await batch_service.process_batch(
        items=config.items,
        build_messages=message_builder,
        model=model,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
        response_format=resolved_response_format,
        reasoning=config.reasoning,
        top_p=config.top_p,
        frequency_penalty=config.frequency_penalty,
        presence_penalty=config.presence_penalty,
        allow_model_policy_fallback=config.allow_model_policy_fallback,
        max_concurrent=max_concurrent,
        tenant_id=tenant_id,
        cancellation_token=cancellation_token,
        usage_event_keys=usage_event_keys,
        context=context,
    )

    normalized: list[dict[str, Any]] = []
    for idx, (item, result) in enumerate(zip(config.items, results, strict=True)):
        normalized_result = {
            "index": idx,
            "id": item.id or idx,
            "success": result["success"],
            "result": result["result"],
            "error": result["error"],
        }
        if "model" in result:
            normalized_result["model"] = result["model"]
        normalized.append(normalized_result)

    return normalized
