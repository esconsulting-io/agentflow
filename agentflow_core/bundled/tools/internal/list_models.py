"""The models a model argument accepts for the current principal: sub-agent delegation, image and council tools."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from agentflow_core import tool
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import accepted_reasoning_efforts
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.tools.argument_locks import chat_model_choices
from agentflow_core.tools.image_generation_service import available_image_generation_models


def _blended_rate(model: str) -> Decimal | None:
    spec = get_model_spec(model)
    rates = spec.cost_per_1k_tokens if spec is not None else None
    if not rates:
        return None
    input_rate, output_rate = rates.get("input"), rates.get("output")
    if input_rate is None or output_rate is None:
        return None
    return input_rate + output_rate


def _relative_cost(rate: Decimal | None, cheapest: Decimal | None) -> float | None:
    if rate is None:
        return None
    if rate == 0:
        return 0.0
    assert cheapest is not None
    return float(round(rate / cheapest, 1))


def _entries(models: tuple[str, ...] | list[str], default: str | None) -> list[dict[str, Any]]:
    rates = {model: _blended_rate(model) for model in models}
    priced = [rate for rate in rates.values() if rate is not None and rate > 0]
    cheapest = min(priced) if priced else None
    entries = []
    for model in models:
        spec = get_model_spec(model)
        if spec is None:
            raise LookupError(f"Model '{model}' has no catalog entry")
        rate = rates[model]
        entries.append(
            {
                "id": model,
                "name": spec.name,
                "description": spec.description,
                "is_default": model == default,
                "context_window": spec.context_window,
                "supports_vision": spec.supports_vision,
                "supports_tools": spec.supports_tools,
                "reasoning_efforts": accepted_reasoning_efforts(spec),
                "default_reasoning_effort": spec.reasoning.default_effort,
                "relative_cost": _relative_cost(rate, cheapest),
            }
        )
    return entries


@tool(
    name="list_models",
    label="List Models",
    side_effects="none",
    group="Agent Capabilities",
    icon="cpu_chip",
    auth="service",
    supports_async=False,
    cache="never",
)
async def list_models(kind: Literal["chat", "image_generation"]) -> dict[str, Any]:
    """List the models you can pass as a model argument, before choosing one.

    Chat models are what a sub-agent's or model_council's model argument accepts; image_generation models are what
    generate_image's model argument accepts. Choose another model only when the task clearly calls for it; omit the
    model argument to use the default. Returns {kind, models}, each model with: id, name, description, is_default
    (what an omitted model argument uses), context_window (tokens), supports_vision, supports_tools,
    reasoning_efforts (the reasoning_effort values that model accepts; "none" turns reasoning off),
    default_reasoning_effort, and relative_cost: the model's per-token input plus output price divided by that of
    the cheapest priced model listed, so 1.0 is the cheapest and 4.0 costs four times as much per token (0.0 for a
    free model, null when the model publishes no per-token price). is_default marks the workspace default chat or
    image model; a sub-agent call that omits model runs on that sub-agent's own configured model.

    Args:
        kind: "chat" for sub-agent and council models, "image_generation" for image models.
    """
    if kind == "chat":
        choices = await chat_model_choices()
        return {"kind": kind, "models": _entries(choices.models, choices.default)}
    tenant_id = get_tenant_id()
    if tenant_id is None:
        raise LookupError("Listing image models requires a tenant context")
    configurations, policy, _ = await get_tenant_llm_service().get_model_configuration_snapshot(tenant_id)
    models = await available_image_generation_models(tenant_id, policy=policy, configurations=configurations)
    return {"kind": kind, "models": _entries(models, policy.default_image_generation_model)}
