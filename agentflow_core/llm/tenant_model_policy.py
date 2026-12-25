"""Tenant model selection rules shared by execution, guardrails and model services."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.llm.model_registry import (
    get_default_enabled_model_ids,
    get_model_category,
    get_model_provider,
    is_agentflow_model_catalog_id,
)


@dataclass(frozen=True)
class TenantModelPolicy:
    mode: Literal["platform", "byo"]
    # Providers with a usable credential in this mode: platform keys (or the AWS
    # credential chain for Bedrock) in platform mode, saved tenant keys in BYO mode.
    # A model whose provider is not listed is not available.
    configured_providers: frozenset[str]
    allowed_models: frozenset[str]
    enabled_models: frozenset[str] = field(default_factory=lambda: frozenset(get_default_enabled_model_ids()))
    disabled_providers: frozenset[str] = field(default_factory=frozenset)
    disabled_models: frozenset[str] = field(default_factory=frozenset)
    enabled_embedding_models: frozenset[str] = field(default_factory=lambda: frozenset({DEFAULT_EMBEDDING_MODEL}))
    # Tenant Default model: the second step of the model waterfall, used by every
    # call without an explicit model choice. ``None`` means "not set".
    default_model: str | None = None
    default_image_generation_model: str | None = None
    default_decision_model: str | None = None
    # Workspace default council models, in seat order: the members a council or election call without ``models``
    # seats. Policies built only to check model availability leave it empty.
    default_council_models: tuple[str, ...] = ()
    runtime_allowed_models: frozenset[str] | None = None

    @property
    def uses_byo(self) -> bool:
        return self.mode == "byo"

    def is_provider_enabled(self, provider: str | None) -> bool:
        return bool(provider) and provider not in self.disabled_providers

    def is_model_enabled(self, model: str) -> bool:
        if self.runtime_allowed_models is not None and model not in self.runtime_allowed_models:
            return False
        provider = get_model_provider(model, default="")
        if provider not in self.configured_providers:
            return False
        category = get_model_category(model)
        if category == "embedding":
            return model in self.enabled_embedding_models
        if not self.is_provider_enabled(provider) or model in self.disabled_models:
            return False
        if category == "chat" and (model not in self.enabled_models or not is_agentflow_model_catalog_id(model)):
            return False
        if category in {"image_generation", "decision"} and not self.uses_byo and model not in self.enabled_models:
            return False
        return not self.uses_byo or model in self.allowed_models

    def is_guardrail_model_enabled(self, model: str) -> bool:
        """Return whether a chat model is enabled for guardrail evaluation."""
        if get_model_category(model) != "chat":
            return False
        if self.runtime_allowed_models is not None and model not in self.runtime_allowed_models:
            return False
        provider = get_model_provider(model, default="")
        if provider not in self.configured_providers:
            return False
        if not self.is_provider_enabled(provider) or model in self.disabled_models:
            return False
        return model in (self.allowed_models if self.uses_byo else self.enabled_models)


class TenantModelPolicyError(RuntimeError):
    """Raised when a tenant BYO model policy blocks an LLM call."""


class NoChatModelError(TenantModelPolicyError):
    """Raised when a tenant has no chat model for a request: none is enabled, or none has a needed capability."""
