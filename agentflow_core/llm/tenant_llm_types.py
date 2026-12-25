"""Typed shapes the tenant LLM service hands to LiteLLM and to the agent endpoints."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from agentflow_core.llm.billing.provider_rate_cards import ProviderPricingAuthorization
from agentflow_core.utils.json_types import JsonObject


@dataclass(frozen=True)
class ResolvedLiteLLMCredentials:
    params: dict[str, Any] = field(default_factory=dict)
    billing_scope_id: str | None = None
    credential_version_id: str | None = None
    billing_scope_kind: Literal["platform", "byo"] | None = None
    pricing_authorization: ProviderPricingAuthorization | None = None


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
