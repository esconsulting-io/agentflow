"""Typed shapes the tenant LLM service hands to LiteLLM and to the agent endpoints."""

from __future__ import annotations

from typing import TypedDict

from framework.utils.json_types import JsonObject


class OpenRouterLiteLLMParams(TypedDict, total=False):
    """The LiteLLM keyword arguments an OpenRouter request carries; each is omitted when unset."""

    api_key: str
    base_url: str
    extra_headers: dict[str, str]


class ResolvedAgentLlmConfig(TypedDict):
    """The model and generation values an agent turn runs with; ``None`` where the model takes no such value."""

    model: str | None
    temperature: float | None
    top_p: float | None
    frequency_penalty: float | None
    presence_penalty: float | None
    max_tokens: int | None
    reasoning: JsonObject | None
