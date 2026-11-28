"""Tenant-aware LLM configuration and API key management"""

import asyncio
from collections import OrderedDict
from collections.abc import Mapping, Sequence
import contextlib
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
import json
import os
import time
from typing import TYPE_CHECKING, Any, Literal, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings as config_settings
from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.billing.bedrock_billing_dimensions import (
    BedrockBillingDimensionError,
    bedrock_pricing_model_id,
)
from framework.billing.code_pricing import code_catalog_rate_card
from framework.billing.model_spec_pricing import published_catalog_rate_card
from framework.billing.provider_billing_identity import (
    ProviderBillingIdentity,
    byo_billing_identity,
    platform_billing_identity,
)
from framework.billing.provider_rate_cards import (
    ProviderPricingAuthorization,
    ProviderRateCard,
    ProviderRateCardPricingError,
    ProviderRateEntry,
    canonical_provider_rate_card_model_id,
)
from framework.billing.provider_receipts import requires_exact_provider_cost_receipt
from framework.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate
from framework.database.connection import get_current_tenant, get_database, tenant_context
from framework.database.migration_models import Agent, LLMConfigurationModel, TenantConfigModel
from framework.identity.principal import AuthenticatedPrincipal
from framework.llm.council_models import validate_council_models
from framework.llm.embedding_dimensions import EmbeddingDimensionError, storage_dimension_for_model
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.llm.model_registry import (
    get_decision_model_ids,
    get_default_enabled_model_ids,
    get_image_generation_model_ids,
    get_known_model_ids,
    get_model_catalog_ids,
    get_model_category,
    get_model_provider,
    get_model_spec,
    get_supported_embedding_model_ids,
    get_supported_model_ids,
    is_agentflow_model_catalog_id,
    is_model_catalog_candidate,
    normalize_supported_model_id,
    normalize_temperature_for_model,
    sort_model_ids_for_display,
    supports_json_object_response_format,
    supports_json_schema_response_format,
    supports_tools,
    supports_vision,
    validate_image_generation_model_id,
    validate_json_schema_model_id,
)
from framework.llm.operation_catalog import SUPPORTED_RERANK_MODEL_IDS
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.reasoning import agent_turn_reasoning
from framework.logging.enhanced_logger import get_logger
from framework.security.fingerprints import credential_fingerprint
from framework.services.bedrock_llm import (
    BEDROCK_AUTH_MODE_API_KEY,
    BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
    BEDROCK_AUTH_MODE_KEY,
    BEDROCK_DISCOVERED_MODEL_IDS_KEY,
    BEDROCK_MODEL_DISCOVERY_DEADLINE_SECONDS,
    BEDROCK_PROVIDER_ID,
    BEDROCK_REGION_KEY,
    BedrockCredentialPayload,
    BedrockDiscoveredModel,
    BedrockModelDiscovery,
    BedrockModelDiscoveryError,
    bedrock_auth_mode_from_preferences,
    bedrock_discovered_model_id_set,
    bedrock_discovered_model_ids_from_preferences,
    bedrock_litellm_params,
    bedrock_model_preferences,
    bedrock_region_from_preferences,
    decode_bedrock_payload,
    encode_bedrock_payload,
    validate_bedrock_auth_mode,
    validate_bedrock_region,
    validate_bedrock_secret_value,
)
from framework.services.secrets_manager import (
    SecretsManagerService,
    resolve_platform_provider_api_key,
)
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.db_session import session_scope
from framework.utils.encryption import get_encryption_service

if TYPE_CHECKING:
    # provider_model_access imports this module for credential resolution, so
    # the dependency only runs one way at import time.
    from framework.llm.provider_model_access import ProviderModelAccess

logger = get_logger()

_KEY_CACHE_TTL = 30  # seconds — short TTL for decrypted API keys (security-sensitive)
_KEY_CACHE_MAX = 1000
_LOCAL_DEVELOPMENT_BEDROCK_REGION = "us-west-2"
_BEDROCK_REGION_ENV_NAMES = ("AWS_REGION_NAME", "AWS_REGION", "AWS_DEFAULT_REGION")
_TENANT_CONFIG_SINGLETON_ID = "00000000-0000-0000-0000-000000000001"
_RATE_CARD_OPERATION_BY_MODEL_CATEGORY = {
    "chat": "chat_completion",
    "embedding": "embedding",
    "rerank": "rerank",
    "image_generation": "image_generation",
    "decision": "decision",
}
_REQUIRED_RATE_CARD_METERS_BY_OPERATION = {
    "chat_completion": frozenset({"input_tokens", "output_tokens"}),
    "embedding": frozenset({"input_tokens"}),
    "decision": frozenset({"input_tokens", "output_tokens"}),
    "image_generation": frozenset({"input_tokens", "output_tokens", "output_image_tokens"}),
}
LLM_KEY_MODES = {"platform", "byo"}
SUPPORTED_PROVIDER_IDS = frozenset(
    {"openai", "anthropic", "google", "xai", "cohere", BEDROCK_PROVIDER_ID, OPENROUTER_PROVIDER_ID}
)
SUPPORTED_EMBEDDING_MODEL_IDS = get_supported_embedding_model_ids()


def _platform_bedrock_default_chain_components(region: str) -> dict[str, str]:
    """Resolve the AWS principal and frozen credential material that will pay Bedrock."""
    try:
        from framework.services.bedrock_identity import resolve_platform_bedrock_identity

        return resolve_platform_bedrock_identity(region)
    except Exception as exc:  # noqa: BLE001 - credential providers expose heterogeneous failures
        raise RuntimeError("Could not resolve the AWS payer identity for Bedrock dispatch") from exc


EXTRA_BYO_MODELS_BY_PROVIDER: dict[str, frozenset[str]] = {
    "cohere": SUPPORTED_RERANK_MODEL_IDS,
    "openai": frozenset(model_id for model_id in SUPPORTED_EMBEDDING_MODEL_IDS if model_id.startswith("openai/")),
    "bedrock": frozenset(model_id for model_id in SUPPORTED_EMBEDDING_MODEL_IDS if model_id.startswith("bedrock/")),
    "openrouter": frozenset(
        model_id for model_id in SUPPORTED_EMBEDDING_MODEL_IDS if model_id.startswith("openrouter/")
    ),
}


def _get_platform_non_chat_model_ids() -> frozenset[str]:
    """Read code-owned non-chat models after extension registration."""
    return frozenset(
        model
        for model in [
            *get_supported_model_ids(),
            *get_image_generation_model_ids(),
            *get_decision_model_ids(),
            *SUPPORTED_RERANK_MODEL_IDS,
            *get_supported_embedding_model_ids(),
        ]
        if model and get_model_category(model) != "chat"
    )


__all__ = [
    "ModelAccessReferenced",
    "BEDROCK_AUTH_MODE_API_KEY",
    "BEDROCK_AUTH_MODE_AWS_CREDENTIALS",
    "BEDROCK_AUTH_MODE_KEY",
    "BEDROCK_DISCOVERED_MODEL_IDS_KEY",
    "BEDROCK_PROVIDER_ID",
    "BEDROCK_REGION_KEY",
    "BedrockCredentialPayload",
    "BedrockDiscoveredModel",
    "ModelAccessAvailability",
    "ModelPricingMode",
    "ResolvedLiteLLMCredentials",
    "ResolvedModelPricing",
    "ResolvedTenantModel",
    "SUPPORTED_EMBEDDING_MODEL_IDS",
    "TenantLLMService",
    "TenantModelPolicy",
    "TenantModelPolicyError",
    "get_available_guardrail_model_ids",
    "bedrock_litellm_params",
    "cached_tenant_litellm_credentials",
    "get_supported_byo_model_ids",
    "get_supported_embedding_model_ids",
    "get_supported_provider_ids",
    "get_tenant_llm_service",
    "invalidate_tenant_litellm_credentials",
    "is_supported_provider_id",
    "openrouter_litellm_params",
    "provider_entitlement_reason",
    "resolve_model_access_availability",
    "resolve_reflection_model",
    "resolve_reflection_model_from_policy",
    "resolve_chat_model_from_policy",
    "resolved_agent_llm_config",
    "validate_tenant_embedding_model",
    "resolve_tenant_litellm_credentials",
    "resolve_task_model",
    "resolve_tenant_model",
    "store_tenant_litellm_credentials",
]


class ModelAccessReferenced(ValueError):
    """Model access cannot be removed while active agents select it, the workspace default council models list it, or
    it is the workspace default image model.

    ``agents`` and ``agent_ids`` name the referring agents; ``model_ids`` holds every referenced model, including the
    ones only the workspace defaults name.
    """

    def __init__(
        self,
        references: list[tuple[str, str, str]],
        council_model_ids: list[str],
        image_generation_model: str | None,
        decision_model: str | None = None,
    ) -> None:
        self.agents = [{"id": agent_id, "name": name} for agent_id, name, _ in references]
        self.agent_ids = sorted({agent_id for agent_id, _, _ in references})
        dedicated_model_ids = {image_generation_model} if image_generation_model is not None else set()
        if decision_model is not None:
            dedicated_model_ids.add(decision_model)
        self.model_ids = sorted({model for _, _, model in references} | set(council_model_ids) | dedicated_model_ids)
        reasons = []
        if references:
            agents = ", ".join(f"{name} ({agent_id})" for agent_id, name, _ in references)
            reasons.append(
                f"Cannot remove model access selected by active agents: {agents}. "
                "Select a different model for these agents first."
            )
        if council_model_ids:
            reasons.append(
                "Cannot remove model access listed in the workspace default council models (default_council_models): "
                f"{', '.join(council_model_ids)}. Replace these models in the default council models first."
            )
        if image_generation_model is not None:
            reasons.append(
                "Cannot remove model access to the workspace default image model (default_image_generation_model): "
                f"{image_generation_model}. Choose a different default image model first."
            )
        if decision_model is not None:
            reasons.append(
                f"Cannot remove access to workspace default decision model {decision_model!r}; "
                "clear or replace it first."
            )
        super().__init__(" ".join(reasons))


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
    # Tenant-admin house default judge for reflection. ``None`` means "no tenant
    # default"; reflection then continues down the model waterfall.
    default_reflection_model: str | None = None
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


@dataclass(frozen=True)
class TenantProviderConfigurationSnapshot:
    """Already-read provider rows owned by one tenant catalog request."""

    tenant_id: str
    configurations: tuple[LLMConfigurationModel, ...]


@dataclass(frozen=True)
class ResolvedTenantModel:
    model: str
    policy: TenantModelPolicy
    was_remapped: bool = False


@dataclass(frozen=True)
class ResolvedLiteLLMCredentials:
    params: dict[str, Any] = field(default_factory=dict)
    billing_scope_id: str | None = None
    credential_version_id: str | None = None
    billing_scope_kind: Literal["platform", "byo"] | None = None
    pricing_authorization: ProviderPricingAuthorization | None = None


@dataclass(frozen=True)
class ResolvedModelPricing:
    priceable: bool
    # Why an unpriceable model cannot be dispatched; set whenever ``priceable``
    # is false so every surface can show the same exact reason.
    unavailable_reason: str | None = None
    rate_card_id: str | None = None
    rate_card_source: str | None = None
    rate_card_source_version: str | None = None
    rate_card_effective_from: datetime | None = None
    rate_card_entries: tuple[ProviderRateEntry, ...] = ()


ModelPricingMode = Literal["provider_receipt", "rate_card", "unavailable"]
_UNVERIFIED_TOOL_SUPPORT_REASON = "AgentFlow has not verified tool-calling support for this provider model."
_UNVERIFIED_PROVIDER_ACCESS_REASON = "Provider access could not be verified for this model."


def provider_entitlement_reason(model_id: str) -> str:
    """Name the credential the provider says does not carry this model."""
    provider = get_model_provider(model_id, default="unknown") or "unknown"
    return (
        f"Provider credentials for '{provider}' do not include '{model_id.split('/', 1)[-1]}'. "
        f"Grant the model to the {provider} project this tenant's credential belongs to, "
        "or choose a model that credential can reach."
    )


@dataclass(frozen=True, slots=True)
class ModelAccessAvailability:
    """Selection eligibility, independent of the billing control plane."""

    available: bool
    reason: str | None
    pricing_mode: ModelPricingMode


def resolve_model_access_availability(
    model_id: str,
    *,
    provider_access: "ProviderModelAccess | None" = None,
    require_provider_access: bool = False,
) -> ModelAccessAvailability:
    """Check capability, credential access, and reviewed non-chat rates without billing I/O."""
    if get_model_category(model_id) == "chat" and not supports_tools(model_id):
        return ModelAccessAvailability(False, _UNVERIFIED_TOOL_SUPPORT_REASON, "unavailable")
    category = get_model_category(model_id)
    if category in {"embedding", "rerank", "image_generation"} and not requires_exact_provider_cost_receipt(model_id):
        from framework.billing.code_pricing import code_catalog_rate_card
        from framework.billing.provider_rate_cards import ProviderRateCardPricingError

        try:
            code_catalog_rate_card(model=model_id, provider=get_model_provider(model_id), operation=category)
        except (KeyError, ProviderRateCardPricingError):
            return ModelAccessAvailability(
                False, f"No reviewed {category} price is available for this model.", "unavailable"
            )
    if provider_access is not None and provider_access.accessible is False:
        return ModelAccessAvailability(
            False, provider_access.reason or provider_entitlement_reason(model_id), "unavailable"
        )
    if require_provider_access:
        from framework.llm.provider_model_access import is_provider_model_access_probe_supported

        if is_provider_model_access_probe_supported(model_id) and (
            provider_access is None or provider_access.accessible is not True
        ):
            return ModelAccessAvailability(
                False,
                provider_access.reason
                if provider_access is not None and provider_access.reason
                else _UNVERIFIED_PROVIDER_ACCESS_REASON,
                "unavailable",
            )
    # Enabling, listing and dispatching a model must agree: a model dispatch
    # would refuse for want of a price is not available to select.
    pricing = resolve_model_pricing(model_id)
    if not pricing.priceable:
        return ModelAccessAvailability(False, pricing.unavailable_reason, "unavailable")
    # This wire field names the accounting method, not authorization to spend.
    return ModelAccessAvailability(
        True, None, "provider_receipt" if requires_exact_provider_cost_receipt(model_id) else "rate_card"
    )


_NO_REVIEWED_PRICE_REASON = "AgentFlow has no reviewed price for this model, so it cannot bill a request to it."
_NO_PUBLISHED_ESTIMATE_PRICE_REASON = (
    "The provider publishes no per-token price for this model, so AgentFlow cannot size the budget hold "
    "it places before sending a request."
)


def resolve_model_pricing(model_id: str) -> ResolvedModelPricing:
    """Return whether dispatch can price ``model_id``, using the schedule dispatch captures.

    Rate-card models settle from the reviewed code (or extension) schedule.
    Receipt-settled chat models (OpenRouter, xAI) settle from the provider's
    receipt, but admission sizes their budget hold from the catalog's published
    per-token prices before dispatch, so they need those prices too.
    """
    provider = get_model_provider(model_id, default="")
    operation = _RATE_CARD_OPERATION_BY_MODEL_CATEGORY[get_model_category(model_id)]
    receipt_settled = requires_exact_provider_cost_receipt(model_id)
    if receipt_settled and operation != "chat_completion":
        return ResolvedModelPricing(priceable=True)
    reason = _NO_PUBLISHED_ESTIMATE_PRICE_REASON if receipt_settled else _NO_REVIEWED_PRICE_REASON
    try:
        card = (
            published_catalog_rate_card(model=model_id, provider=provider, effective_at=datetime.now(UTC))
            if receipt_settled
            else code_catalog_rate_card(model=model_id, provider=provider, operation=operation)
        )
    except ProviderRateCardPricingError:
        return ResolvedModelPricing(priceable=False, unavailable_reason=reason)
    entries = TenantLLMService._rate_card_entries_for_model_operation(card, model_id)
    if not entries:
        return ResolvedModelPricing(priceable=False, unavailable_reason=reason)
    return ResolvedModelPricing(
        priceable=True,
        rate_card_id=card.rate_card_id,
        rate_card_source=card.source,
        rate_card_source_version=card.source_version,
        rate_card_effective_from=card.effective_from,
        rate_card_entries=entries,
    )


def resolve_effective_platform_bedrock_region() -> str:
    """Resolve one explicit AWS source region before Bedrock dispatch."""
    configured = {
        env_name: value for env_name in _BEDROCK_REGION_ENV_NAMES if (value := os.getenv(env_name, "").strip())
    }
    distinct_regions = set(configured.values())
    if len(distinct_regions) > 1:
        raise RuntimeError(
            "Bedrock source region environment variables disagree; configure exactly one effective AWS region."
        )
    if distinct_regions:
        return distinct_regions.pop()
    if config_settings.local_development_features_enabled():
        return _LOCAL_DEVELOPMENT_BEDROCK_REGION
    raise RuntimeError(
        "An explicit Bedrock source region is required outside local development; set AWS_REGION_NAME, "
        "AWS_REGION, or AWS_DEFAULT_REGION before dispatch."
    )


@dataclass(frozen=True)
class _TenantModelPolicyState:
    mode: Literal["platform", "byo"]
    disabled_providers: frozenset[str]
    enabled_models: frozenset[str]
    disabled_models: frozenset[str]
    enabled_embedding_models: frozenset[str] = field(default_factory=lambda: frozenset({DEFAULT_EMBEDDING_MODEL}))


class TenantModelPolicyError(RuntimeError):
    """Raised when a tenant BYO model policy blocks an LLM call."""


@dataclass(frozen=True)
class TenantModelAccessSettings:
    """Saved selections only; this does not describe credential or invocation readiness."""

    mode: Literal["platform", "byo"]
    enabled_models: tuple[str, ...]
    enabled_embedding_models: tuple[str, ...]
    disabled_providers: tuple[str, ...]


def get_available_chat_model_ids(policy: TenantModelPolicy) -> set[str]:
    """Return catalog chat models currently allowed by a tenant policy."""
    return {model_id for model_id in get_model_catalog_ids(agent_invocable=True) if policy.is_model_enabled(model_id)}


def get_available_guardrail_model_ids(policy: TenantModelPolicy) -> set[str]:
    """Return live tenant-enabled chat models that support strict JSON-schema responses."""
    return {
        model_id
        for model_id in get_known_model_ids()
        if is_model_catalog_candidate(model_id)
        and policy.is_guardrail_model_enabled(model_id)
        and supports_json_schema_response_format(model_id)
    }


def get_supported_byo_model_ids(provider: str | None = None) -> list[str]:
    """Return model IDs accepted in persisted BYO policy allowlists."""
    supported_embedding_model_ids = set(get_supported_embedding_model_ids())
    model_ids = set(get_known_model_ids())
    for extra_models in EXTRA_BYO_MODELS_BY_PROVIDER.values():
        model_ids.update(extra_models)
    if provider:
        normalized = provider.strip().lower()
        model_ids = {model for model in model_ids if TenantLLMService._model_matches_provider(model, normalized)}
    else:
        model_ids = {
            model
            for model in model_ids
            if get_model_provider(model, default="") != BEDROCK_PROVIDER_ID or model in supported_embedding_model_ids
        }
    model_ids = {
        model
        for model in model_ids
        if model in supported_embedding_model_ids
        or model in SUPPORTED_RERANK_MODEL_IDS
        or model in get_image_generation_model_ids()
        or is_model_catalog_candidate(model)
    }
    return sort_model_ids_for_display(model_ids)


def get_supported_provider_ids() -> frozenset[str]:
    return SUPPORTED_PROVIDER_IDS


def is_supported_provider_id(provider: str | None) -> bool:
    normalized = str(provider or "").strip().lower()
    return bool(normalized) and normalized in get_supported_provider_ids()


def openrouter_litellm_params(api_key: str | None = None) -> dict[str, Any]:
    """Return the narrow env-driven LiteLLM params for OpenRouter requests.

    Omit ``api_key`` entirely when absent so callers never hand LiteLLM a
    literal ``None`` key. Key resolution decides whether a missing key is
    allowed before runtime routing reaches this helper.
    """
    params: dict[str, Any] = {}
    if api_key:
        params["api_key"] = api_key

    base_url = os.getenv("OPENROUTER_API_BASE", "").strip()
    if base_url:
        params["base_url"] = base_url

    extra_headers: dict[str, str] = {}
    site_url = os.getenv("OR_SITE_URL", "").strip()
    if site_url:
        extra_headers["HTTP-Referer"] = site_url
    app_name = os.getenv("OR_APP_NAME", "").strip()
    if app_name:
        extra_headers["X-OpenRouter-Title"] = app_name
    if extra_headers:
        params["extra_headers"] = extra_headers

    return params


def _emit_cache_metric(cache_name: str, *, hit: bool) -> None:
    """Emit a hit/miss counter for a TenantLLMService internal cache layer.

    Fire-and-forget: any DataDog client failure is swallowed so tenant key
    resolution never fails due to observability plumbing. Used by the
    ``_key_cache`` read path to give us hit-rate data in production,
    confirming the short TTL is still earning its keep on agent chat traffic.
    """
    try:
        from framework.observability.metrics import MetricsClient

        outcome = "hit" if hit else "miss"
        MetricsClient.get().increment(
            "tenant_llm.cache",
            tags=[f"cache:{cache_name}", f"outcome:{outcome}"],
        )
    except Exception:  # noqa: BLE001 — fire-and-forget: a broken metrics client must never break tenant key resolution
        pass


# Process-wide cache of resolved LiteLLM credentials for the LLM hot path.
# Credential resolution runs on the critical path before every model call and
# costs up to two tenant-DB round trips. Those round trips queue on
# the tenant connection pool alongside the concurrent budget read, which is
# where the observed hundreds of milliseconds per agent turn come from — the
# SQL itself is single-digit milliseconds and the platform key already sits in
# the ``SecretsManagerService`` cache. Caching per process instead of per
# execution keeps that cost off every turn after the first.
#
# Keyed by ``(tenant_id, model)`` — exactly the arguments that determine the
# resolution. Tenant is part of the key, so a tenant can never be served another
# tenant's credentials, and the model string is strictly narrower than the
# provider it maps to.
#
# TTL is ``_KEY_CACHE_TTL`` rather than a longer window because a resolved
# credential embeds the same decrypted API key that ``_key_cache`` deliberately
# holds for only 30 seconds; it must not outlive the key it was built from.
# Every write that can change a resolved credential busts the tenant's entries
# through ``TenantLLMService._invalidate_tenant_caches``, so the TTL is a
# backstop for out-of-band rotation (a platform key rotated directly in AWS
# Secrets Manager), not the primary invalidation mechanism.
_credential_cache: OrderedDict[tuple[str, str], tuple[ResolvedLiteLLMCredentials, float]] = OrderedDict()


def cached_tenant_litellm_credentials(tenant_id: str | None, model: str) -> ResolvedLiteLLMCredentials | None:
    """Return cached credentials for ``(tenant_id, model)``, or ``None`` on miss/expiry."""
    if not tenant_id:
        return None
    cache_key = (tenant_id, model)
    entry = _credential_cache.get(cache_key)
    if entry is None:
        _emit_cache_metric("litellm_credentials", hit=False)
        return None
    credentials, expires_at = entry
    if time.monotonic() >= expires_at:
        del _credential_cache[cache_key]
        _emit_cache_metric("litellm_credentials", hit=False)
        return None
    _credential_cache.move_to_end(cache_key)
    _emit_cache_metric("litellm_credentials", hit=True)
    # Copy on the way out: consumers own the params mapping they receive, and a
    # mutation of a shared entry would put one tenant's key on another's request.
    return ResolvedLiteLLMCredentials(
        params=dict(credentials.params),
        billing_scope_id=credentials.billing_scope_id,
        credential_version_id=credentials.credential_version_id,
        billing_scope_kind=credentials.billing_scope_kind,
        pricing_authorization=credentials.pricing_authorization,
    )


def store_tenant_litellm_credentials(
    tenant_id: str | None,
    model: str,
    credentials: ResolvedLiteLLMCredentials,
) -> None:
    """Cache a successfully resolved credential set for ``(tenant_id, model)``.

    Only successful resolutions are stored. A failed resolution is either a
    durable misconfiguration — which raises again on the next call at the cost
    of one DB read, so caching it buys nothing — or a transient database or
    secrets-manager failure, and caching that would turn a blip into a
    TTL-long outage for the tenant.
    """
    if not tenant_id:
        return
    if len(_credential_cache) >= _KEY_CACHE_MAX:
        _credential_cache.popitem(last=False)
    _credential_cache[(tenant_id, model)] = (
        ResolvedLiteLLMCredentials(
            params=dict(credentials.params),
            billing_scope_id=credentials.billing_scope_id,
            credential_version_id=credentials.credential_version_id,
            billing_scope_kind=credentials.billing_scope_kind,
            pricing_authorization=credentials.pricing_authorization,
        ),
        time.monotonic() + _KEY_CACHE_TTL,
    )


def invalidate_tenant_litellm_credentials(tenant_id: str) -> None:
    """Drop every cached credential for ``tenant_id`` across all models.

    Called after any write that can change what the tenant resolves to, so a
    rotated key or a flipped key mode takes effect on the next call instead of
    lingering for the TTL.
    """
    for cache_key in [cache_key for cache_key in _credential_cache if cache_key[0] == tenant_id]:
        del _credential_cache[cache_key]


class TenantLLMService:
    """Manages tenant-specific LLM configurations and API keys"""

    def __init__(self):
        self.secrets_manager = SecretsManagerService()
        self._encryption = None
        self._key_cache: OrderedDict[tuple[str, str], tuple[str | None, float]] = OrderedDict()
        self._bedrock_discovery = BedrockModelDiscovery()

    def _get_encryption(self):
        """Lazy-load encryption service only when needed (for tenant keys)"""
        if self._encryption is None:
            try:
                self._encryption = get_encryption_service()
            except ValueError as e:
                logger.warning(f"Encryption service not available: {e}. Tenant-provided API keys will not work.")
                raise ValueError(
                    "ENCRYPTION_KEY environment variable must be set to use tenant-provided API keys. "
                    "Set ENCRYPTION_KEY to a 64-character hex string (32 bytes)."
                ) from e
        return self._encryption

    @contextlib.asynccontextmanager
    async def _database_for_tenant(self, tenant_id: str):
        """Resolve the tenant DB under the explicit tenant argument."""
        if get_current_tenant() not in (None, tenant_id):
            raise ValueError("Provider configuration tenant differs from the active tenant context")
        async with tenant_context(tenant_id):
            yield await get_database()

    @staticmethod
    def _normalize_provider(provider: str) -> str:
        normalized = provider.strip().lower()
        if not is_supported_provider_id(normalized):
            raise ValueError(f"Unsupported LLM provider: {provider!r}")
        return normalized

    @staticmethod
    def _model_matches_provider(model: str, provider: str) -> bool:
        return "/" in model and get_model_provider(model, default="") == provider

    @staticmethod
    def _validate_llm_key_mode(mode: object) -> Literal["platform", "byo"]:
        if mode not in LLM_KEY_MODES:
            raise ValueError(f"Invalid persisted LLM key mode: {mode!r}")
        return cast(Literal["platform", "byo"], mode)

    @classmethod
    def _model_policy_state_from_row(cls, row: Sequence[object]) -> _TenantModelPolicyState:
        return _TenantModelPolicyState(
            mode=cls._validate_llm_key_mode(row[0]),
            disabled_providers=frozenset(cls._validate_disabled_provider_ids(row[1])),
            enabled_models=frozenset(cls._validate_persisted_enabled_model_ids(row[2])),
            disabled_models=frozenset(cls._validate_persisted_non_chat_disabled_model_ids(row[3])),
            enabled_embedding_models=frozenset(cls._validate_persisted_enabled_embedding_model_ids(row[4])),
        )

    @staticmethod
    def _validate_model_list(
        models: list[str] | None,
        provider: str,
        *,
        additional_supported_model_ids: set[str] | frozenset[str] | None = None,
        retained_model_ids: set[str] | frozenset[str] = frozenset(),
    ) -> list[str]:
        if models is None:
            return []
        supported = set(get_supported_byo_model_ids(provider))
        if provider == BEDROCK_PROVIDER_ID:
            supported &= set(additional_supported_model_ids or ())
        supported.update(retained_model_ids)
        validated: list[str] = []
        for raw_model in models:
            if not isinstance(raw_model, str):
                raise ValueError("BYO model ids must be strings.")
            model = raw_model
            if not model:
                raise ValueError("BYO model id cannot be empty.")
            if model != model.strip():
                raise ValueError("BYO model id cannot include leading or trailing whitespace.")
            if model not in supported:
                raise ValueError(f"Unsupported model for BYO policy: {model!r}")
            if not TenantLLMService._model_matches_provider(model, provider):
                raise ValueError(f"Model {model!r} does not belong to provider {provider!r}")
            if model in validated:
                raise ValueError(f"Duplicate BYO model id: {model!r}")
            if get_model_category(model) == "embedding":
                raise ValueError("Provider model allowlists must not contain embedding models.")
            validated.append(model)
        return validated

    @staticmethod
    def _validate_persisted_model_list(models: object, provider: str) -> list[str]:
        """Validate stored model identities without requiring current availability."""
        validated = TenantLLMService._validate_exact_id_list(
            models,
            field_name="allowed_models",
            item_label="BYO model",
            supported_ids=None,
        )
        for model in validated:
            if not TenantLLMService._model_matches_provider(model, provider):
                raise ValueError(f"Model {model!r} does not belong to provider {provider!r}")
        return validated

    @staticmethod
    def _validate_exact_id_list(
        values: object,
        *,
        field_name: str,
        item_label: str,
        supported_ids: set[str] | frozenset[str] | None,
    ) -> list[str]:
        if not isinstance(values, list):
            raise ValueError(f"{field_name} must be a list.")
        validated: list[str] = []
        seen: set[str] = set()
        for raw_value in values:
            if not isinstance(raw_value, str):
                raise ValueError(f"{item_label} ids must be strings.")
            value = raw_value
            if not value:
                raise ValueError(f"{item_label} id cannot be empty.")
            if value != value.strip():
                raise ValueError(f"{item_label} id cannot include leading or trailing whitespace.")
            if supported_ids is not None and value not in supported_ids:
                raise ValueError(f"Unsupported {item_label} id: {value!r}")
            if value in seen:
                raise ValueError(f"Duplicate {item_label} id: {value!r}")
            seen.add(value)
            validated.append(value)
        return validated

    @staticmethod
    def _validate_disabled_provider_ids(providers: object) -> list[str]:
        return TenantLLMService._validate_exact_id_list(
            providers,
            field_name="disabled_providers",
            item_label="disabled provider",
            supported_ids=get_supported_provider_ids(),
        )

    @staticmethod
    def _validate_enabled_model_ids(
        models: object,
        *,
        retained_model_ids: set[str] | frozenset[str] = frozenset(),
    ) -> list[str]:
        return TenantLLMService._validate_exact_id_list(
            models,
            field_name="enabled_models",
            item_label="enabled model",
            supported_ids=set(get_model_catalog_ids(agent_invocable=True))
            | set(get_image_generation_model_ids())
            | set(get_decision_model_ids())
            | set(retained_model_ids),
        )

    @staticmethod
    def _validate_persisted_enabled_model_ids(models: object) -> list[str]:
        return TenantLLMService._validate_exact_id_list(
            models,
            field_name="enabled_models",
            item_label="enabled model",
            supported_ids=None,
        )

    @staticmethod
    def _validate_enabled_embedding_model_ids(models: object) -> list[str]:
        validated = TenantLLMService._validate_exact_id_list(
            models,
            field_name="enabled_embedding_models",
            item_label="enabled embedding model",
            supported_ids=set(get_supported_embedding_model_ids()),
        )
        if len(validated) != 1:
            raise ValueError("Select exactly one embedding model.")
        return validated

    @staticmethod
    def _validate_persisted_enabled_embedding_model_ids(models: object) -> list[str]:
        return TenantLLMService._validate_enabled_embedding_model_ids(models)

    async def validate_explicit_embedding_model(self, tenant_id: str | None, model: str) -> None:
        """Validate a KB-pinned embedding model without applying the tenant default."""
        if model not in get_supported_embedding_model_ids():
            raise TenantModelPolicyError(f"Unsupported embedding model '{model}'.")
        try:
            storage_dimension_for_model(model)
        except EmbeddingDimensionError as exc:
            raise TenantModelPolicyError(
                f"{exc} A knowledge base cannot index with it; choose an embedding model whose vectors fit."
            ) from exc

        if not tenant_id:
            return

        policy = await self.get_model_policy(tenant_id)
        if policy.uses_byo:
            provider = get_model_provider(model, default="")
            if provider not in policy.configured_providers:
                raise TenantModelPolicyError(
                    f"Embedding model '{model}' requires a configured {provider} provider for this tenant."
                )

    @staticmethod
    def _validate_persisted_council_models(value: object) -> tuple[str, ...]:
        """Enforce only the shape contract on the persisted default council models: a list of model ids.

        Catalog and tenant availability are enforced at write time and again when a call seats the models, so a
        catalog change never turns into a failed tenant read.
        """
        if not isinstance(value, list) or not all(isinstance(model, str) and model for model in value):
            raise ValueError("default_council_models must be a list of model ids.")
        return tuple(value)

    @staticmethod
    def _validate_persisted_helper_models(value: object) -> dict[str, str | None]:
        """Enforce only the shape contract on persisted assignments.

        Each entry is an explicit model id or ``null`` (helper off); a helper
        without an entry runs on the model waterfall. Catalog availability is
        enforced at write time and again at helper resolution. Re-checking the
        model catalog here would turn catalog changes into a failed
        tenant read.
        """
        if not isinstance(value, dict):
            raise ValueError("helper_models must be an object.")

        known_helpers = {helper.value for helper in AgentFlowLLMHelper}
        unknown_helpers = sorted(set(value) - known_helpers)
        if unknown_helpers:
            raise ValueError(
                f"Unknown helpers in helper_models: {', '.join(map(repr, unknown_helpers))}. "
                f"Known helpers: {', '.join(sorted(known_helpers))}."
            )

        helper_models: dict[str, str | None] = {}
        for helper in AgentFlowLLMHelper:
            if helper.value not in value:
                continue
            model = value[helper.value]
            if model is not None and (not isinstance(model, str) or not model):
                raise ValueError(f"Invalid helper model for {helper.value!r}: {model!r}.")
            helper_models[helper.value] = model
        return helper_models

    @classmethod
    def _validate_helper_models(cls, value: object) -> dict[str, str | None]:
        helper_models = cls._validate_persisted_helper_models(value)
        for helper, model in helper_models.items():
            if model is not None and not is_agentflow_model_catalog_id(model):
                raise ValueError(f"Unsupported AgentFlow chat model for {helper!r}: {model!r}.")
        return helper_models

    @classmethod
    def _validate_persisted_non_chat_disabled_model_ids(cls, models: object) -> list[str]:
        disabled_models = cls._validate_exact_id_list(
            models,
            field_name="disabled_models",
            item_label="disabled model",
            supported_ids=None,
        )
        if any(get_model_category(model) == "chat" for model in disabled_models):
            raise ValueError("Persisted disabled_models may contain non-chat models only.")
        return disabled_models

    @classmethod
    def _validate_model_availability(
        cls,
        *,
        disabled_providers: object,
        enabled_models: object,
        retained_model_ids: set[str] | frozenset[str] = frozenset(),
    ) -> tuple[list[str], list[str]]:
        disabled_provider_ids = cls._validate_disabled_provider_ids(disabled_providers)
        enabled_model_ids = cls._validate_enabled_model_ids(
            enabled_models,
            retained_model_ids=retained_model_ids,
        )
        disabled_provider_set = set(disabled_provider_ids)

        has_enabled_chat_model = any(
            is_agentflow_model_catalog_id(model) and get_model_provider(model, default="") not in disabled_provider_set
            for model in enabled_model_ids
        )
        if not has_enabled_chat_model:
            raise ValueError("Model availability must leave at least one chat model enabled.")

        return disabled_provider_ids, enabled_model_ids

    @staticmethod
    def _rate_card_entries_for_model_operation(
        rate_card: ProviderRateCard,
        model_id: str,
    ) -> tuple[ProviderRateEntry, ...]:
        operation = _RATE_CARD_OPERATION_BY_MODEL_CATEGORY[get_model_category(model_id)]
        priced_model = model_id
        if get_model_provider(
            model_id, default=None
        ) == BEDROCK_PROVIDER_ID and not rate_card.entries_for_model_operation(model_id, operation):
            try:
                priced_model = bedrock_pricing_model_id(model_id)
            except BedrockBillingDimensionError:
                return ()
        try:
            canonical_model = canonical_provider_rate_card_model_id(
                rate_card=rate_card,
                model=priced_model,
                operation=operation,
            )
        except ProviderRateCardPricingError:
            return ()

        entries = rate_card.entries_for_model_operation(canonical_model, operation)
        meters = {entry.meter for entry in entries}
        if operation == "rerank":
            return entries if meters & {"input_tokens", "search_queries"} else ()
        return entries if _REQUIRED_RATE_CARD_METERS_BY_OPERATION[operation].issubset(meters) else ()

    async def resolve_model_pricing_details(
        self,
        tenant_id: str,
        model_ids: Sequence[str],
        *,
        credential_mode: Literal["platform", "byo"],
    ) -> dict[str, ResolvedModelPricing]:
        """Resolve prices in memory; credentials/access are independently validated."""
        del tenant_id, credential_mode
        return {model_id: resolve_model_pricing(model_id) for model_id in dict.fromkeys(model_ids)}

    async def resolve_model_pricing_availability(
        self,
        tenant_id: str,
        model_ids: Sequence[str],
        *,
        credential_mode: Literal["platform", "byo"],
    ) -> dict[str, bool]:
        details = await self.resolve_model_pricing_details(
            tenant_id,
            model_ids,
            credential_mode=credential_mode,
        )
        return {model_id: detail.priceable for model_id, detail in details.items()}

    async def _validate_new_model_pricing(
        self,
        tenant_id: str,
        model_ids: Sequence[str],
        *,
        retained_model_ids: set[str] | frozenset[str],
        credential_mode: Literal["platform", "byo"],
        error_label: str,
    ) -> None:
        new_model_ids = [model_id for model_id in model_ids if model_id not in retained_model_ids]
        if not new_model_ids:
            return
        availability = await self.resolve_model_pricing_availability(
            tenant_id,
            new_model_ids,
            credential_mode=credential_mode,
        )
        unavailable = next((model_id for model_id in new_model_ids if not availability.get(model_id, False)), None)
        if unavailable is not None:
            raise ValueError(f"Unavailable {error_label}: {unavailable!r}")

    async def _validate_new_byo_model_pricing_for_scope(
        self,
        *,
        provider: str,
        billing_scope_id: str,
        model_ids: Sequence[str],
        retained_model_ids: set[str] | frozenset[str],
    ) -> None:
        del provider, billing_scope_id
        unavailable = next(
            (
                model_id
                for model_id in model_ids
                if model_id not in retained_model_ids and not resolve_model_pricing(model_id).priceable
            ),
            None,
        )
        if unavailable is not None:
            raise ValueError(f"Unavailable BYO model id: {unavailable!r}")

    @staticmethod
    def _key_metadata(api_key: str) -> tuple[str, str]:
        stripped = api_key.strip()
        return stripped[-4:] if len(stripped) >= 4 else stripped, credential_fingerprint(stripped)

    @staticmethod
    def pricing_authorization_for_configuration(_config: Any) -> ProviderPricingAuthorization:
        # Legacy scope_bound/unconfigured values are retained as historical data,
        # but no longer authorize a different pricing source for future attempts.
        return "standard_list"

    @staticmethod
    def _credential_components_fingerprint(components: dict[str, str]) -> str:
        payload = json.dumps(components, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return credential_fingerprint(payload)

    def _invalidate_tenant_caches(self, tenant_id: str) -> None:
        stale_keys = [cache_key for cache_key in self._key_cache if cache_key[0] == tenant_id]
        for cache_key in stale_keys:
            del self._key_cache[cache_key]
        self._bedrock_discovery.invalidate_tenant(tenant_id)
        invalidate_tenant_litellm_credentials(tenant_id)

    async def platform_credentialed_providers(self) -> frozenset[str]:
        """Providers platform mode can dispatch to: a platform key resolves, or for Bedrock the AWS chain does."""

        async def credentialed(provider: str) -> bool:
            if await self._get_platform_api_key(provider):
                return True
            if provider != BEDROCK_PROVIDER_ID:
                return False
            try:
                region = resolve_effective_platform_bedrock_region()
            except RuntimeError:
                return False
            from framework.services.bedrock_identity import platform_aws_credentials_available

            return await asyncio.to_thread(platform_aws_credentials_available, region)

        providers = sorted(SUPPORTED_PROVIDER_IDS)
        verdicts = await asyncio.gather(*(credentialed(provider) for provider in providers))
        return frozenset(provider for provider, available in zip(providers, verdicts, strict=True) if available)

    async def _build_model_policy_from_configs(
        self, mode: Literal["platform", "byo"], configs: list[LLMConfigurationModel]
    ) -> TenantModelPolicy:
        if mode == "platform":
            return TenantModelPolicy(
                mode=mode,
                configured_providers=await self.platform_credentialed_providers(),
                allowed_models=frozenset(),
            )

        configured_providers: set[str] = set()
        allowed_models: set[str] = set()
        for config in configs:
            if str(getattr(config, "key_source", "")) != "tenant":
                continue
            encrypted_api_key = cast(Any, config).encrypted_api_key
            if not encrypted_api_key:
                continue
            raw_provider = str(config.provider).strip().lower()
            if not is_supported_provider_id(raw_provider):
                continue
            provider = self._normalize_provider(raw_provider)
            configured_providers.add(provider)

            explicit_allowed = config.allowed_models
            if not isinstance(explicit_allowed, list):
                raise ValueError(f"allowed_models for provider {provider!r} must be a list.")

            provider_allowed = self._validate_persisted_model_list(explicit_allowed, provider)
            allowed_models.update(model for model in provider_allowed if get_model_category(model) != "embedding")

        return TenantModelPolicy(
            mode=mode,
            configured_providers=frozenset(configured_providers),
            allowed_models=frozenset(allowed_models),
        )

    @staticmethod
    def _with_model_availability(
        policy: TenantModelPolicy,
        *,
        disabled_providers: frozenset[str],
        enabled_models: frozenset[str],
        disabled_models: frozenset[str],
        enabled_embedding_models: frozenset[str] | None = None,
        default_model: str | None = None,
        default_reflection_model: str | None = None,
        default_image_generation_model: str | None = None,
        default_decision_model: str | None = None,
        default_council_models: tuple[str, ...] = (),
    ) -> TenantModelPolicy:
        return TenantModelPolicy(
            mode=policy.mode,
            configured_providers=policy.configured_providers,
            allowed_models=policy.allowed_models,
            enabled_models=enabled_models,
            disabled_providers=disabled_providers,
            disabled_models=disabled_models,
            enabled_embedding_models=(
                enabled_embedding_models if enabled_embedding_models is not None else policy.enabled_embedding_models
            ),
            default_model=default_model,
            default_reflection_model=default_reflection_model,
            default_image_generation_model=default_image_generation_model,
            default_decision_model=default_decision_model,
            default_council_models=default_council_models,
        )

    async def _get_model_policy_in_session(self, session, policy_state: _TenantModelPolicyState) -> TenantModelPolicy:
        configs = []
        if policy_state.mode == "byo":
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(LLMConfigurationModel.is_active, LLMConfigurationModel.deleted_at.is_(None))
                )
            )
            configs = list(result.scalars().all())
        return self._with_model_availability(
            await self._build_model_policy_from_configs(policy_state.mode, configs),
            disabled_providers=policy_state.disabled_providers,
            enabled_models=policy_state.enabled_models,
            disabled_models=policy_state.disabled_models,
            enabled_embedding_models=policy_state.enabled_embedding_models,
        )

    async def validate_agent_model_selection_in_session(self, session, model: str | None) -> None:
        """Validate a new explicit selection under the removal lock, held until commit.

        Agent writers take this policy lock before agent/resource locks and
        validate the selection before staging it. Policy writers use the same
        lock. An inherited/default model adds no explicit reference.
        """
        if model is None:
            return
        state = await self._lock_model_policy_state_in_session(session)
        policy = await self._get_model_policy_in_session(session, state)
        if not policy.is_model_enabled(model):
            raise ValueError(f"Model {model!r} is not available in this tenant. Select an enabled model.")

    async def _validate_model_policy_transition_in_session(
        self, session, previous: TenantModelPolicy, following: TenantModelPolicy
    ) -> None:
        candidates = previous.enabled_models | previous.allowed_models
        await self._validate_model_access_references_in_session(
            session,
            removed_models=frozenset(
                model
                for model in candidates
                if previous.is_model_enabled(model) and not following.is_model_enabled(model)
            ),
        )

    async def _validate_byo_policy_ready_in_session(
        self,
        session,
        *,
        policy_state: _TenantModelPolicyState,
        disabled_providers: frozenset[str] | None = None,
        enabled_models: frozenset[str] | None = None,
        disabled_models: frozenset[str] | None = None,
        enabled_embedding_models: frozenset[str] | None = None,
    ) -> TenantModelPolicy:
        policy = await self._get_model_policy_in_session(
            session,
            replace(
                policy_state,
                mode="byo",
                disabled_providers=(
                    disabled_providers if disabled_providers is not None else policy_state.disabled_providers
                ),
                enabled_models=enabled_models if enabled_models is not None else policy_state.enabled_models,
                disabled_models=disabled_models if disabled_models is not None else policy_state.disabled_models,
                enabled_embedding_models=(
                    enabled_embedding_models
                    if enabled_embedding_models is not None
                    else policy_state.enabled_embedding_models
                ),
            ),
        )
        self._validate_byo_policy_ready(policy)
        return policy

    def _validate_byo_policy_ready(self, policy: TenantModelPolicy) -> None:
        if not policy.configured_providers:
            raise ValueError("Save at least one tenant LLM provider key before enabling BYO mode.")

        enabled_models = frozenset(model for model in policy.allowed_models if policy.is_model_enabled(model))

        if not any(get_model_category(model) == "chat" for model in enabled_models):
            raise ValueError("BYO mode requires at least one chat model in the tenant model allowlist.")

        if not any(
            get_model_category(model) == "embedding" and policy.is_model_enabled(model)
            for model in get_supported_embedding_model_ids()
        ):
            raise ValueError(
                "BYO mode requires at least one supported embedding model so knowledge base ingestion and search "
                "continue to work."
            )

    @staticmethod
    def _model_supports_policy_vision(model: str) -> bool:
        return supports_vision(model)

    async def _lock_model_policy_state_in_session(self, session) -> _TenantModelPolicyState:
        """Lock and return the tenant policy state used by LLM config mutations.

        Every mutation of the mode, availability, or provider configs takes this
        lock before reading provider rows so BYO readiness checks serialize.
        """
        await session.execute(
            sa.text(
                """
                INSERT INTO tenant_config (id)
                VALUES (CAST(:id AS UUID))
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": _TENANT_CONFIG_SINGLETON_ID},
        )
        result = await session.execute(
            sa.text(
                """
                SELECT
                    llm_key_mode,
                    llm_disabled_providers,
                    llm_enabled_models,
                    llm_disabled_models,
                    llm_enabled_embedding_models
                FROM tenant_config
                WHERE id = CAST(:id AS UUID)
                FOR UPDATE
                """
            ),
            {"id": _TENANT_CONFIG_SINGLETON_ID},
        )
        row = result.one()
        return self._model_policy_state_from_row(row)

    async def _validate_active_byo_policy_in_session(
        self,
        session,
        *,
        policy_state: _TenantModelPolicyState,
    ) -> None:
        if policy_state.mode != "byo":
            return
        await session.flush()
        await self._validate_byo_policy_ready_in_session(session, policy_state=policy_state)

    async def get_model_access_settings(self, tenant_id: str) -> TenantModelAccessSettings:
        """Read only saved policy columns, without credentials, discovery, or initialization."""
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(
                    TenantConfigModel.llm_key_mode,
                    TenantConfigModel.llm_enabled_models,
                    TenantConfigModel.llm_enabled_embedding_models,
                    TenantConfigModel.llm_disabled_providers,
                ).where(TenantConfigModel.id == uuid.UUID(_TENANT_CONFIG_SINGLETON_ID))
            )
            row = result.one_or_none()
        if row is None:
            raise ValueError("Saved model access settings are unavailable.")

        # Historical IDs remain visible even when the current catalog no longer
        # contains them. This projection never grants permission to invoke them.
        def saved_ids(values: object, field_name: str) -> tuple[str, ...]:
            return tuple(
                sorted(
                    self._validate_exact_id_list(
                        values, field_name=field_name, item_label=field_name, supported_ids=None
                    )
                )
            )

        return TenantModelAccessSettings(
            mode=self._validate_llm_key_mode(row[0]),
            enabled_models=saved_ids(row[1], "enabled_models"),
            enabled_embedding_models=saved_ids(row[2], "enabled_embedding_models"),
            disabled_providers=saved_ids(row[3], "disabled_providers"),
        )

    async def get_llm_key_mode(self, tenant_id: str) -> Literal["platform", "byo"]:
        """Return tenant-wide LLM key mode.

        New tenants default to platform mode. Provider configuration changes
        preserve the active mode; source activation is an explicit operation.
        """
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.text("SELECT llm_key_mode FROM tenant_config WHERE id = CAST(:id AS UUID)"),
                {"id": _TENANT_CONFIG_SINGLETON_ID},
            )
            mode = result.scalar_one_or_none()
        if mode is None:
            raise ValueError("Tenant LLM policy row is missing.")
        return self._validate_llm_key_mode(mode)

    async def _load_model_policy_inputs(
        self,
        tenant_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[
        _TenantModelPolicyState,
        list[LLMConfigurationModel],
        dict[str, str | None],
        str | None,
        str | None,
        str | None,
        tuple[str, ...],
        str | None,
    ]:
        """Load the complete persisted policy snapshot in one tenant query."""
        if session is not None and get_current_tenant() != tenant_id:
            raise ValueError("A model-policy session must belong to the current tenant")
        async with self._database_for_tenant(tenant_id) as db, session_scope(db, session) as scoped_session:
            result = await scoped_session.execute(
                sa.select(
                    TenantConfigModel.llm_key_mode,
                    TenantConfigModel.llm_disabled_providers,
                    TenantConfigModel.llm_enabled_models,
                    TenantConfigModel.llm_disabled_models,
                    TenantConfigModel.llm_enabled_embedding_models,
                    TenantConfigModel.llm_helper_models,
                    TenantConfigModel.default_model,
                    TenantConfigModel.default_reflection_model,
                    TenantConfigModel.default_image_generation_model,
                    TenantConfigModel.default_council_models,
                    TenantConfigModel.default_decision_model,
                    LLMConfigurationModel,
                )
                .select_from(TenantConfigModel)
                .outerjoin(
                    LLMConfigurationModel,
                    sa.and_(
                        LLMConfigurationModel.is_active,
                        LLMConfigurationModel.deleted_at.is_(None),
                    ),
                )
                .where(TenantConfigModel.id == uuid.UUID(_TENANT_CONFIG_SINGLETON_ID))
            )
            rows = result.all()

        if not rows:
            raise ValueError("Tenant LLM policy row is missing.")

        state = self._model_policy_state_from_row(rows[0][:5])
        configs = [row[11] for row in rows if row[11] is not None]
        return (
            state,
            configs,
            self._validate_persisted_helper_models(rows[0][5]),
            rows[0][6],
            rows[0][7],
            rows[0][8],
            self._validate_persisted_council_models(rows[0][9]),
            rows[0][10],
        )

    async def _validate_model_access_references_in_session(
        self,
        session,
        *,
        removed_models: frozenset[str] = frozenset(),
        disabled_providers: frozenset[str] = frozenset(),
    ) -> None:
        """Refuse removing access to a model an active agent selects, the default council models list, or the
        workspace default image model names.

        Raises:
            ModelAccessReferenced: An active agent selects a removed model, the workspace default council models list
                one, or it is the workspace default image model.
        """
        if not removed_models and not disabled_providers:
            return
        # One tenant-scoped query covers main agents and sub-agents alike.
        result = await session.execute(
            sa.select(Agent.id, Agent.name, Agent.llm_config).where(Agent.is_active.is_(True)).order_by(Agent.id)
        )

        def removed(model: str) -> bool:
            return model in removed_models or get_model_provider(model, default="") in disabled_providers

        references = []
        for agent_id, name, llm_config in result.all():
            model = llm_config.get("model")
            if model and removed(model):
                references.append((agent_id, name, model))
        council_models, image_generation_model, decision_model = (
            await session.execute(
                sa.select(
                    TenantConfigModel.default_council_models,
                    TenantConfigModel.default_image_generation_model,
                    TenantConfigModel.default_decision_model,
                ).where(TenantConfigModel.id == uuid.UUID(_TENANT_CONFIG_SINGLETON_ID))
            )
        ).one()
        listed = [model for model in self._validate_persisted_council_models(council_models) if removed(model)]
        removed_image_model = (
            image_generation_model if image_generation_model is not None and removed(image_generation_model) else None
        )
        removed_decision_model = decision_model if decision_model is not None and removed(decision_model) else None
        if references or listed or removed_image_model is not None or removed_decision_model is not None:
            raise ModelAccessReferenced(references, listed, removed_image_model, removed_decision_model)

    async def set_model_availability(
        self,
        tenant_id: str,
        *,
        disabled_providers: list[str],
        enabled_models: list[str],
        updated_by: str,
    ) -> None:
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            persisted_disabled_model_ids = sort_model_ids_for_display(policy_state.disabled_models)
            disabled_provider_ids, enabled_model_ids = self._validate_model_availability(
                disabled_providers=disabled_providers,
                enabled_models=enabled_models,
                retained_model_ids=policy_state.enabled_models,
            )
            await self._validate_new_model_pricing(
                tenant_id,
                enabled_model_ids,
                retained_model_ids=policy_state.enabled_models,
                credential_mode=policy_state.mode,
                error_label="enabled model id",
            )
            await self._validate_model_access_references_in_session(
                session,
                removed_models=policy_state.enabled_models - frozenset(enabled_model_ids),
                disabled_providers=frozenset(disabled_provider_ids) - policy_state.disabled_providers,
            )
            if policy_state.mode == "byo":
                await self._validate_byo_policy_ready_in_session(
                    session,
                    policy_state=policy_state,
                    disabled_providers=frozenset(disabled_provider_ids),
                    enabled_models=frozenset(enabled_model_ids),
                    disabled_models=frozenset(persisted_disabled_model_ids),
                )
            await session.execute(
                sa.text(
                    """
                    INSERT INTO tenant_config (
                        id,
                        llm_disabled_providers,
                        llm_enabled_models,
                        llm_disabled_models,
                        updated_by_user_id,
                        updated_at
                    )
                    VALUES (
                        CAST(:id AS UUID),
                        CAST(:disabled_providers AS jsonb),
                        CAST(:enabled_models AS jsonb),
                        CAST(:disabled_models AS jsonb),
                        :updated_by,
                        NOW()
                    )
                    ON CONFLICT (id) DO UPDATE SET
                        llm_disabled_providers = EXCLUDED.llm_disabled_providers,
                        llm_enabled_models = EXCLUDED.llm_enabled_models,
                        llm_disabled_models = EXCLUDED.llm_disabled_models,
                        updated_by_user_id = EXCLUDED.updated_by_user_id,
                        updated_at = NOW()
                    """
                ),
                {
                    "id": _TENANT_CONFIG_SINGLETON_ID,
                    "disabled_providers": json.dumps(disabled_provider_ids),
                    "enabled_models": json.dumps(enabled_model_ids),
                    "disabled_models": json.dumps(persisted_disabled_model_ids),
                    "updated_by": updated_by,
                },
            )
            await session.commit()

        self._invalidate_tenant_caches(tenant_id)

    async def set_embedding_model_availability(
        self,
        tenant_id: str,
        *,
        enabled_embedding_models: list[str],
        updated_by: str,
    ) -> None:
        enabled_model_ids = self._validate_enabled_embedding_model_ids(enabled_embedding_models)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            from framework.llm.provider_model_access import ProviderModelAccess, resolve_provider_model_access

            model_id = enabled_model_ids[0]
            if get_model_provider(model_id) == BEDROCK_PROVIDER_ID:
                accessible_ids = await self.get_bedrock_accessible_model_ids(
                    tenant_id, model_ids=[model_id], credential_mode=policy_state.mode
                )
                access = ProviderModelAccess(accessible=model_id in accessible_ids)
            else:
                access_by_model = await resolve_provider_model_access(
                    tenant_id=tenant_id, model_ids=[model_id], credential_mode=policy_state.mode
                )
                access = access_by_model.get(model_id)
            availability = resolve_model_access_availability(
                model_id, provider_access=access, require_provider_access=True
            )
            if not availability.available:
                raise ValueError(availability.reason)
            if policy_state.mode == "byo":
                await self._validate_byo_policy_ready_in_session(
                    session,
                    policy_state=policy_state,
                    enabled_embedding_models=frozenset(enabled_model_ids),
                )

            if frozenset(enabled_model_ids) != policy_state.enabled_embedding_models:
                from framework.knowledge.index_state import mark_active_knowledge_bases_need_reindex
                from framework.memory.reembed_job import enqueue_memory_reembed_in_session

                await mark_active_knowledge_bases_need_reindex(session)
                await enqueue_memory_reembed_in_session(session, tenant_id=tenant_id)

            await session.execute(
                sa.text(
                    """
                    UPDATE tenant_config
                    SET llm_enabled_embedding_models = CAST(:enabled_embedding_models AS jsonb),
                        updated_by_user_id = :updated_by,
                        updated_at = NOW()
                    WHERE id = CAST(:id AS UUID)
                    """
                ),
                {
                    "id": _TENANT_CONFIG_SINGLETON_ID,
                    "enabled_embedding_models": json.dumps(enabled_model_ids),
                    "updated_by": updated_by,
                },
            )
            await session.commit()

        self._invalidate_tenant_caches(tenant_id)

    async def set_llm_key_mode(
        self, tenant_id: str, mode: Literal["platform", "byo"], *, updated_by: str
    ) -> Literal["platform", "byo"]:
        if mode not in LLM_KEY_MODES:
            raise ValueError("llm key mode must be 'platform' or 'byo'")
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            if mode == "byo":
                following = await self._validate_byo_policy_ready_in_session(
                    session,
                    policy_state=policy_state,
                )
            else:
                following = await self._get_model_policy_in_session(session, replace(policy_state, mode=mode))
            if policy_state.mode != mode:
                previous = await self._get_model_policy_in_session(session, policy_state)
                await self._validate_model_policy_transition_in_session(session, previous, following)
            await session.execute(
                sa.text(
                    """
                    INSERT INTO tenant_config (id, llm_key_mode, updated_by_user_id, updated_at)
                    VALUES (CAST(:id AS UUID), :mode, :updated_by, NOW())
                    ON CONFLICT (id) DO UPDATE SET
                        llm_key_mode = EXCLUDED.llm_key_mode,
                        updated_by_user_id = EXCLUDED.updated_by_user_id,
                        updated_at = NOW()
                    """
                ),
                {"id": _TENANT_CONFIG_SINGLETON_ID, "mode": mode, "updated_by": updated_by},
            )
            await session.commit()
        self._invalidate_tenant_caches(tenant_id)
        return mode

    async def get_api_key(self, tenant_id: str, provider: str) -> str | None:
        """
        Get API key for tenant and provider.

        Behavior depends on tenant's opt-in status:
        - If tenant uses custom keys: ONLY return tenant key (never fallback to platform-default)
        - If tenant uses platform-default keys: ONLY return platform-default key (never check database)

        Args:
            tenant_id: Tenant identifier
            provider: LLM provider (openai, anthropic, google, xai, bedrock, openrouter)

        Returns:
            API key string or None
        """
        provider = provider.strip().lower()
        uses_custom_keys = await self._tenant_uses_custom_keys(tenant_id)

        if not is_supported_provider_id(provider):
            if uses_custom_keys:
                logger.error(
                    f"Tenant {tenant_id} is configured for BYO LLMs but provider {provider!r} is not supported "
                    "for encrypted tenant key storage."
                )
            return None

        if uses_custom_keys and provider == BEDROCK_PROVIDER_ID:
            credentials = await self._get_tenant_bedrock_credentials(tenant_id)
            if credentials and credentials.auth_mode == BEDROCK_AUTH_MODE_API_KEY:
                logger.debug(f"Using tenant custom Bedrock API key for {tenant_id}")
                return credentials.api_key
            if credentials and credentials.auth_mode == BEDROCK_AUTH_MODE_AWS_CREDENTIALS:
                logger.debug(f"Tenant {tenant_id} uses Bedrock AWS credentials; no API key to return")
                return None
            logger.error(
                f"Tenant {tenant_id} opted in to use custom keys but no Bedrock credentials were found. "
                "Tenant must provide Bedrock credentials before calling this provider."
            )
            return None

        if uses_custom_keys:
            # Tenant opted in: ONLY use their custom key, never fallback
            tenant_key = await self._get_tenant_key(tenant_id, provider)
            if tenant_key:
                logger.debug(f"Using tenant custom key for {tenant_id}/{provider}")
                return tenant_key
            else:
                # Tenant opted in but key not found - this is an error condition
                logger.error(
                    f"Tenant {tenant_id} opted in to use custom keys but no key found for provider {provider}. "
                    "Tenant must provide their own key before calling this provider."
                )
                return None
        default_key = await self._get_platform_api_key(provider)
        if default_key:
            logger.debug(f"Using default platform-default key for {tenant_id}/{provider}")
        else:
            logger.debug(f"No default platform-default API key available for provider {provider}")
        return default_key

    async def _get_platform_api_key(self, provider: str) -> str | None:
        """Resolve a platform-managed key without consulting tenant state."""
        return await resolve_platform_provider_api_key(provider, secrets_manager=self.secrets_manager)

    async def _tenant_uses_custom_keys(self, tenant_id: str) -> bool:
        """Read the current tenant LLM key mode."""
        return await self.get_llm_key_mode(tenant_id) == "byo"

    async def get_model_policy(self, tenant_id: str, *, session: AsyncSession | None = None) -> TenantModelPolicy:
        """Return the current tenant model policy.

        Model policy is authorization state. Read it from durable tenant state
        on every call so a write handled by another worker is immediately
        visible here.
        """
        policy, _ = await self.get_model_policy_with_helpers(tenant_id, session=session)
        return policy

    async def get_model_policy_with_helpers(
        self,
        tenant_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[TenantModelPolicy, dict[str, str | None]]:
        _, policy, helper_models = await self.get_model_configuration_snapshot(tenant_id, session=session)
        return policy, helper_models

    async def get_model_configuration_snapshot(
        self,
        tenant_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[list[LLMConfigurationModel], TenantModelPolicy, dict[str, str | None]]:
        (
            state,
            configs,
            helper_models,
            default_model,
            default_reflection_model,
            default_image_generation_model,
            default_council_models,
            default_decision_model,
        ) = await self._load_model_policy_inputs(tenant_id, session=session)
        policy = await self._build_model_policy_from_configs(state.mode, configs)
        policy = self._with_model_availability(
            policy,
            disabled_providers=state.disabled_providers,
            enabled_models=state.enabled_models,
            disabled_models=state.disabled_models,
            enabled_embedding_models=state.enabled_embedding_models,
            default_model=default_model,
            default_reflection_model=default_reflection_model,
            default_image_generation_model=default_image_generation_model,
            default_decision_model=default_decision_model,
            default_council_models=default_council_models,
        )
        return configs, policy, helper_models

    async def set_helper_models(
        self,
        tenant_id: str,
        helper_models: object,
        *,
        updated_by: str,
    ) -> dict[str, str | None]:
        validated = self._validate_helper_models(helper_models)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.is_active,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            policy = self._with_model_availability(
                await self._build_model_policy_from_configs(policy_state.mode, list(result.scalars().all())),
                disabled_providers=policy_state.disabled_providers,
                enabled_models=policy_state.enabled_models,
                disabled_models=policy_state.disabled_models,
                enabled_embedding_models=policy_state.enabled_embedding_models,
            )
            for helper in AgentFlowLLMHelper:
                model = validated.get(helper.value)
                if model is None:
                    continue
                if not policy.is_model_enabled(model):
                    raise ValueError(f"Model {model!r} is not available for {helper.value!r}.")
                if helper.requires_json_object and not supports_json_object_response_format(model):
                    raise ValueError(f"Model {model!r} does not support JSON object responses.")
                if helper.requires_json_schema and not supports_json_schema_response_format(model):
                    raise ValueError(f"Model {model!r} does not support strict JSON-schema responses.")

            await session.execute(
                sa.text(
                    """
                    UPDATE tenant_config
                    SET llm_helper_models = CAST(:helper_models AS jsonb),
                        updated_by_user_id = :updated_by,
                        updated_at = NOW()
                    WHERE id = CAST(:id AS UUID)
                    """
                ),
                {
                    "id": _TENANT_CONFIG_SINGLETON_ID,
                    "helper_models": json.dumps(validated),
                    "updated_by": updated_by,
                },
            )
            await session.commit()
        return validated

    async def set_default_reflection_model(
        self,
        tenant_id: str,
        model: str | None,
        *,
        updated_by: str,
    ) -> str | None:
        """Set the tenant house-default reflection judge model.

        ``None`` clears the tenant default so reflection continues down the model
        waterfall (tenant Default model, then the cheapest capable model). A non-null
        value must be an exact, enabled model ID and strict-JSON-schema capable;
        blank and whitespace-padded values are rejected at this boundary.
        """
        normalized = _validate_reflection_model(model)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            if normalized is not None:
                result = await session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            LLMConfigurationModel.is_active,
                            LLMConfigurationModel.deleted_at.is_(None),
                        )
                    )
                )
                policy = self._with_model_availability(
                    await self._build_model_policy_from_configs(policy_state.mode, list(result.scalars().all())),
                    disabled_providers=policy_state.disabled_providers,
                    enabled_models=policy_state.enabled_models,
                    disabled_models=policy_state.disabled_models,
                    enabled_embedding_models=policy_state.enabled_embedding_models,
                )
                if not policy.is_model_enabled(normalized):
                    raise ValueError(f"Model {normalized!r} is not available in this tenant.")
                if not supports_json_schema_response_format(normalized):
                    raise ValueError(f"Model {normalized!r} does not support strict JSON-schema responses.")
            await session.execute(
                sa.text(
                    """
                    UPDATE tenant_config
                    SET default_reflection_model = :model,
                        updated_by_user_id = :updated_by,
                        updated_at = NOW()
                    WHERE id = CAST(:id AS UUID)
                    """
                ),
                {
                    "id": _TENANT_CONFIG_SINGLETON_ID,
                    "model": normalized,
                    "updated_by": updated_by,
                },
            )
            await session.commit()
        return normalized

    async def set_default_model(
        self,
        tenant_id: str,
        model: str | None,
        *,
        updated_by: str,
    ) -> str | None:
        """Set the tenant Default model, the second step of the model waterfall.

        ``None`` clears it. A non-null value must be an exact, enabled chat model
        the tenant can invoke (in BYO mode, one its keys allow).
        """
        normalized = (
            normalize_supported_model_id(model, field_name="default model", allow_none=False)
            if model is not None
            else None
        )
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            if normalized is not None:
                if get_model_category(normalized) != "chat":
                    raise ValueError(f"Model {normalized!r} is not a chat model.")
                result = await session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            LLMConfigurationModel.is_active,
                            LLMConfigurationModel.deleted_at.is_(None),
                        )
                    )
                )
                policy = self._with_model_availability(
                    await self._build_model_policy_from_configs(policy_state.mode, list(result.scalars().all())),
                    disabled_providers=policy_state.disabled_providers,
                    enabled_models=policy_state.enabled_models,
                    disabled_models=policy_state.disabled_models,
                    enabled_embedding_models=policy_state.enabled_embedding_models,
                )
                if not policy.is_model_enabled(normalized):
                    raise ValueError(f"Model {normalized!r} is not available in this tenant.")
            await session.execute(
                sa.text(
                    """
                    UPDATE tenant_config
                    SET default_model = :model,
                        updated_by_user_id = :updated_by,
                        updated_at = NOW()
                    WHERE id = CAST(:id AS UUID)
                    """
                ),
                {
                    "id": _TENANT_CONFIG_SINGLETON_ID,
                    "model": normalized,
                    "updated_by": updated_by,
                },
            )
            await session.commit()
        return normalized

    async def set_default_council_models(
        self,
        tenant_id: str,
        models: object,
        *,
        updated_by: str,
    ) -> tuple[str, ...]:
        """Replace the workspace default council models.

        ``models`` must be 2-5 distinct chat models that produce strict JSON Schema, each enabled in this tenant (in
        BYO mode, one its keys allow).

        Raises:
            ValueError: ``models`` is not such a list.
        """
        validated = validate_council_models(models)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy = await self._get_model_policy_in_session(
                session, await self._lock_model_policy_state_in_session(session)
            )
            unavailable = [model for model in validated if not policy.is_model_enabled(model)]
            if unavailable:
                raise ValueError(f"Models not available in this tenant: {', '.join(map(repr, unavailable))}.")
            await session.execute(
                sa.text(
                    """
                    UPDATE tenant_config
                    SET default_council_models = CAST(:models AS JSONB),
                        updated_by_user_id = :updated_by,
                        updated_at = NOW()
                    WHERE id = CAST(:id AS UUID)
                    """
                ),
                {
                    "id": _TENANT_CONFIG_SINGLETON_ID,
                    "models": json.dumps(list(validated)),
                    "updated_by": updated_by,
                },
            )
            await session.commit()
        return validated

    async def set_default_image_generation_model(
        self,
        tenant_id: str,
        model: str | None,
        *,
        updated_by: str,
    ) -> str | None:
        """Set the workspace default image model to an enabled, credentialed image model.

        ``None`` clears it; an image call without a model is then refused until an admin sets one.
        """
        normalized = validate_image_generation_model_id(model) if model is not None else None
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            if normalized is not None:
                result = await session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            LLMConfigurationModel.is_active,
                            LLMConfigurationModel.deleted_at.is_(None),
                        )
                    )
                )
                configs = list(result.scalars().all())
                policy = self._with_model_availability(
                    await self._build_model_policy_from_configs(policy_state.mode, configs),
                    disabled_providers=policy_state.disabled_providers,
                    enabled_models=policy_state.enabled_models,
                    disabled_models=policy_state.disabled_models,
                    enabled_embedding_models=policy_state.enabled_embedding_models,
                )
                if not policy.is_model_enabled(normalized):
                    raise ValueError(f"Model {normalized!r} is not available in this tenant.")
                credentials = await self.resolve_litellm_credentials(
                    tenant_id,
                    normalized,
                    credential_mode=policy.mode,
                    provider_snapshot=TenantProviderConfigurationSnapshot(tenant_id, tuple(configs)),
                )
                if not credentials.params.get("api_key"):
                    raise ValueError(f"Configure credentials for image model {normalized!r} before selecting it.")
            await session.execute(
                sa.text(
                    """
                    UPDATE tenant_config
                    SET default_image_generation_model = :model,
                        updated_by_user_id = :updated_by,
                        updated_at = NOW()
                    WHERE id = CAST(:id AS UUID)
                    """
                ),
                {
                    "id": _TENANT_CONFIG_SINGLETON_ID,
                    "model": normalized,
                    "updated_by": updated_by,
                },
            )
            await session.commit()
        return normalized

    async def set_default_decision_model(self, tenant_id: str, model: str | None, *, updated_by: str) -> str | None:
        """Set or clear the enabled, credentialed native decision default atomically with model policy."""
        from framework.llm.model_registry import validate_decision_model_id

        if model is not None:
            validate_decision_model_id(model)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            state = await self._lock_model_policy_state_in_session(session)
            policy = await self._get_model_policy_in_session(session, state)
            if model is not None:
                if not policy.is_model_enabled(model):
                    raise ValueError("The default decision model must be enabled and allowed")
                credentials = await self.resolve_litellm_credentials(tenant_id, model, credential_mode=policy.mode)
                if not credentials.params.get("api_key"):
                    raise ValueError("Configure OpenRouter credentials before selecting a decision default")
            await session.execute(
                sa.update(TenantConfigModel)
                .where(TenantConfigModel.id == uuid.UUID(_TENANT_CONFIG_SINGLETON_ID))
                .values(default_decision_model=model, updated_by_user_id=updated_by, updated_at=datetime.now(UTC))
            )
            await session.commit()
        return model

    async def resolve_model(
        self,
        tenant_id: str | None,
        model: str | None,
        *,
        task: str | None = None,
        principal: AuthenticatedPrincipal | None = None,
        allow_fallback: bool = True,
        require_vision: bool = False,
        require_tools: bool = False,
        require_json_object: bool = False,
        require_json_schema: bool = False,
        effective_policy: TenantModelPolicy | None = None,
    ) -> ResolvedTenantModel:
        """Resolve the model one LLM call runs on through the model waterfall.

        1. ``model``, the explicit choice for this call;
        2. the tenant Default model;
        3. the tenant's cheapest enabled chat model with the required capabilities
           (input price, then model id);
        4. otherwise :class:`TenantModelPolicyError` naming ``task`` and the capability.

        Every step must pass the tenant policy and provider entitlement. With
        ``allow_fallback=False`` an explicit ``model`` that fails is an error.
        ``task`` names the call in errors and is required when ``model`` is ``None``.
        """
        if model is not None and get_model_category(model) == "decision":
            raise TenantModelPolicyError("Use the native decision operation for decision models")
        if model is None and not task:
            raise ValueError("A model request without an explicit model must name its task.")
        resolved = await self._resolve_policy_model(
            tenant_id,
            model,
            principal=principal,
            allow_fallback=allow_fallback,
            require_vision=require_vision,
            require_tools=require_tools,
            require_json_object=require_json_object,
            require_json_schema=require_json_schema,
            effective_policy=effective_policy,
        )
        entitlement_errors: list[str] = []
        if isinstance(resolved, ResolvedTenantModel):
            if not tenant_id:
                return resolved
            try:
                await self._require_provider_model_entitlement(
                    tenant_id,
                    resolved.model,
                    credential_mode=resolved.policy.mode,
                )
            except TenantModelPolicyError as exc:
                if not allow_fallback or get_model_category(resolved.model) != "chat":
                    raise
                entitlement_errors.append(str(exc))
                policy = resolved.policy
                candidates = [
                    candidate
                    for candidate in chat_model_waterfall(
                        policy,
                        (resolved.model,),
                        require_vision=require_vision,
                        require_tools=require_tools,
                        require_json_object=require_json_object,
                        require_json_schema=require_json_schema,
                    )
                    if candidate != resolved.model
                ]
            else:
                return resolved
        else:
            policy, candidates = resolved
        assert tenant_id is not None
        for candidate in candidates:
            try:
                await self._require_provider_model_entitlement(tenant_id, candidate, credential_mode=policy.mode)
            except TenantModelPolicyError as exc:
                entitlement_errors.append(str(exc))
                continue
            if model is not None and candidate != model:
                logger.info(
                    f"Resolved tenant model for tenant={tenant_id} task={task} requested={model} effective={candidate}",
                    event="tenant_llm.model_waterfall_fallthrough",
                    data={"tenant_id": tenant_id, "task": task, "requested_model": model, "effective_model": candidate},
                )
            return ResolvedTenantModel(
                model=candidate, policy=policy, was_remapped=model is not None and candidate != model
            )
        raise TenantModelPolicyError(
            _no_model_message(
                task or f"model '{model}'",
                tenant_id=tenant_id,
                uses_byo=policy.uses_byo,
                require_vision=require_vision,
                require_tools=require_tools,
                require_json_object=require_json_object,
                require_json_schema=require_json_schema,
            )
            + (f" Provider access: {'; '.join(entitlement_errors)}" if entitlement_errors else "")
        )

    @staticmethod
    async def _require_provider_model_entitlement(
        tenant_id: str,
        model_id: str,
        *,
        credential_mode: Literal["active", "platform", "byo"] = "active",
    ) -> None:
        """Refuse a model the provider has already said this credential cannot reach.

        Without this the provider answers the same question with a raw 404
        *after* the request goes out, which reads as an AgentFlow bug rather
        than a provider entitlement the tenant can fix. Probes are read from
        cache only, so dispatch performs no new provider or database I/O and
        proceeds when no cached verdict exists.
        """
        from framework.llm.provider_model_access import resolve_provider_model_access

        access = await resolve_provider_model_access(
            tenant_id=tenant_id,
            model_ids=[model_id],
            credential_mode=credential_mode,
            cached_only=True,
        )
        entry = access.get(model_id)
        if entry is not None and entry.accessible is False:
            raise TenantModelPolicyError(entry.reason or provider_entitlement_reason(model_id))

    async def _resolve_policy_model(
        self,
        tenant_id: str | None,
        model: str | None,
        *,
        principal: AuthenticatedPrincipal | None = None,
        allow_fallback: bool = True,
        require_vision: bool = False,
        require_tools: bool = False,
        require_json_object: bool = False,
        require_json_schema: bool = False,
        effective_policy: TenantModelPolicy | None = None,
    ) -> ResolvedTenantModel | tuple[TenantModelPolicy, list[str]]:
        """Resolve an explicit model, or the policy and ordered waterfall candidates for a chat call.

        Returns a :class:`ResolvedTenantModel` when ``model`` passes the policy (or is a
        non-chat model resolved by its category). Otherwise returns the tenant policy and
        the ordered chat candidates from :func:`chat_model_waterfall`; the caller applies
        provider entitlement to each in order.
        """
        if principal is None:
            from framework.context.tool_context import get_auth_principal

            principal = get_auth_principal()
        if model is None:
            if not tenant_id:
                raise TenantModelPolicyError("A model request needs an explicit model when no tenant is active.")
            policy = effective_policy if effective_policy is not None else await self.get_model_policy(tenant_id)
            from framework.execution.scoped_runtime import merge_runtime_effective_model_policy

            policy = merge_runtime_effective_model_policy(policy, principal)
            return policy, chat_model_waterfall(
                policy,
                (),
                require_vision=require_vision,
                require_tools=require_tools,
                require_json_object=require_json_object,
                require_json_schema=require_json_schema,
            )
        if model != model.strip():
            raise TenantModelPolicyError("Model id cannot include leading or trailing whitespace.")
        requested = model
        if not tenant_id:
            from framework.execution.scoped_runtime import merge_runtime_effective_model_policy

            policy = merge_runtime_effective_model_policy(
                TenantModelPolicy("platform", frozenset(), frozenset()),
                principal,
            )
            if policy.runtime_allowed_models is not None and requested not in policy.runtime_allowed_models:
                raise TenantModelPolicyError(f"Model '{requested}' is excluded by the active runtime scope.")
            if requested in policy.disabled_models or not policy.is_provider_enabled(get_model_provider(requested)):
                raise TenantModelPolicyError(f"Model '{requested}' is excluded by the active runtime scope.")
            if require_vision and not self._model_supports_policy_vision(requested):
                raise TenantModelPolicyError(f"Model '{requested}' does not support vision.")
            if require_tools and not supports_tools(requested):
                raise TenantModelPolicyError(f"Model '{requested}' does not support tool calling.")
            if require_json_object and not supports_json_object_response_format(requested):
                raise TenantModelPolicyError(f"Model '{requested}' does not support JSON object responses.")
            if require_json_schema and not supports_json_schema_response_format(requested):
                raise TenantModelPolicyError(f"Model '{requested}' does not support strict JSON-schema responses.")
            return ResolvedTenantModel(model=requested, policy=policy)

        policy = effective_policy if effective_policy is not None else await self.get_model_policy(tenant_id)
        requested_category = get_model_category(requested)
        requested_known = (
            requested in _get_platform_non_chat_model_ids()
            or requested in get_supported_embedding_model_ids()
            or is_agentflow_model_catalog_id(requested)
            or (policy.uses_byo and requested in policy.allowed_models)
        )
        if not requested_known:
            raise TenantModelPolicyError(
                f"Unsupported model '{requested}' for tenant '{tenant_id}'. "
                "Choose a supported provider-qualified model id."
            )

        from framework.execution.scoped_runtime import merge_runtime_effective_model_policy

        policy = merge_runtime_effective_model_policy(policy, principal)

        requested_enabled = policy.is_model_enabled(requested)
        requested_allowed = (
            requested in policy.enabled_embedding_models
            if requested_category == "embedding"
            else requested in policy.allowed_models
        )
        requested_supports_vision = not require_vision or self._model_supports_policy_vision(requested)
        requested_supports_tools = not require_tools or supports_tools(requested)
        requested_supports_json_object = not require_json_object or supports_json_object_response_format(requested)
        requested_supports_json_schema = not require_json_schema or supports_json_schema_response_format(requested)
        if (
            not policy.uses_byo
            and requested_enabled
            and requested_supports_vision
            and requested_supports_tools
            and requested_supports_json_object
            and requested_supports_json_schema
        ):
            return ResolvedTenantModel(model=requested, policy=policy)

        if (
            policy.uses_byo
            and requested_enabled
            and requested_allowed
            and requested_supports_vision
            and requested_supports_tools
            and requested_supports_json_object
            and requested_supports_json_schema
        ):
            return ResolvedTenantModel(model=requested, policy=policy)

        if not allow_fallback:
            if not requested_enabled:
                raise TenantModelPolicyError(
                    f"Model '{requested}' is disabled in tenant '{tenant_id}'. Choose an enabled model."
                )
            if not requested_supports_vision:
                raise TenantModelPolicyError(f"Model '{requested}' does not support vision.")
            if not requested_supports_tools:
                raise TenantModelPolicyError(f"Model '{requested}' does not support tool calling.")
            if not requested_supports_json_object:
                raise TenantModelPolicyError(f"Model '{requested}' does not support JSON object responses.")
            if not requested_supports_json_schema:
                raise TenantModelPolicyError(f"Model '{requested}' does not support strict JSON-schema responses.")
            raise TenantModelPolicyError(
                f"Model '{requested}' is not allowed in tenant '{tenant_id}'. "
                "Choose a model from the tenant BYO LLM policy."
            )

        if requested_category == "chat":
            return policy, chat_model_waterfall(
                policy,
                (requested,),
                require_vision=require_vision,
                require_tools=require_tools,
                require_json_object=require_json_object,
                require_json_schema=require_json_schema,
            )
        if policy.uses_byo and requested_category != "embedding":
            candidate_model_ids = policy.allowed_models
        elif requested_category == "embedding":
            candidate_model_ids = policy.enabled_embedding_models
        else:
            candidate_model_ids = _get_platform_non_chat_model_ids()
        candidates = [
            candidate
            for candidate in sort_model_ids_for_display(candidate_model_ids)
            if get_model_category(candidate) == requested_category
            and not (
                get_model_provider(requested, default=None) != "openrouter"
                and get_model_provider(candidate, default=None) == "openrouter"
            )
        ]

        for candidate in candidates:
            if (
                policy.is_model_enabled(candidate)
                and (not require_vision or self._model_supports_policy_vision(candidate))
                and (not require_tools or supports_tools(candidate))
                and (not require_json_object or supports_json_object_response_format(candidate))
                and (not require_json_schema or supports_json_schema_response_format(candidate))
            ):
                logger.info(
                    f"Remapped tenant model for tenant={tenant_id} category={requested_category} "
                    f"requested={requested} effective={candidate}"
                )
                return ResolvedTenantModel(model=candidate, policy=policy, was_remapped=candidate != requested)

        required_capabilities = [
            capability
            for required, capability in (
                (require_vision, "vision"),
                (require_tools, "tool calling"),
                (require_json_object, "JSON object responses"),
                (require_json_schema, "strict JSON-schema responses"),
            )
            if required
        ]
        capability_hint = f" with {' and '.join(required_capabilities)} support" if required_capabilities else ""
        if not policy.uses_byo:
            raise TenantModelPolicyError(
                f"Tenant '{tenant_id}' has no enabled {requested_category} model{capability_hint}."
            )
        raise TenantModelPolicyError(
            f"Tenant '{tenant_id}' is configured for BYO LLMs but has no allowed {requested_category} model"
            f"{capability_hint}."
        )

    async def resolve_helper_model(
        self,
        tenant_id: str,
        helper: AgentFlowLLMHelper,
        *,
        principal: AuthenticatedPrincipal | None = None,
    ) -> ResolvedTenantModel | None:
        if principal is None:
            from framework.context.tool_context import get_auth_principal

            principal = get_auth_principal()
        policy, helper_models = await self.get_model_policy_with_helpers(tenant_id)
        from framework.execution.scoped_runtime import merge_runtime_effective_model_policy

        policy = merge_runtime_effective_model_policy(policy, principal)
        if self.helper_model_for_policy(policy, helper_models, helper) is None:
            return None
        return await self.resolve_model(
            tenant_id,
            helper_models.get(helper.value),
            task=f"the {helper.value} helper",
            principal=principal,
            require_json_object=helper.requires_json_object,
            require_json_schema=helper.requires_json_schema,
            effective_policy=policy,
        )

    @staticmethod
    def helper_model_for_policy(
        policy: TenantModelPolicy,
        helper_models: dict[str, str | None],
        helper: AgentFlowLLMHelper,
    ) -> ResolvedTenantModel | None:
        """The helper's model through the waterfall; ``None`` when the helper is off or nothing qualifies.

        A ``null`` assignment turns the helper off. A helper with no assignment, or whose
        chosen model the tenant can no longer run, takes the tenant Default model, then
        the cheapest enabled capable model.
        """
        if helper.value in helper_models and helper_models[helper.value] is None:
            return None
        candidates = chat_model_waterfall(
            policy,
            (helper_models.get(helper.value),),
            require_json_object=helper.requires_json_object,
            require_json_schema=helper.requires_json_schema,
        )
        return ResolvedTenantModel(model=candidates[0], policy=policy) if candidates else None

    async def _get_tenant_key(self, tenant_id: str, provider: str) -> str | None:
        """Fetch and decrypt tenant API key from database.

        Results are cached for _KEY_CACHE_TTL seconds per (tenant_id, provider)
        to avoid redundant DB queries during multi-call agent chats.
        """
        cache_key = (tenant_id, provider)
        cached = self._key_cache.get(cache_key)
        if cached is not None:
            value, expiry = cached
            if time.monotonic() < expiry:
                self._key_cache.move_to_end(cache_key)
                _emit_cache_metric("tenant_key", hit=True)
                return value
            del self._key_cache[cache_key]

        _emit_cache_metric("tenant_key", hit=False)
        key_value = await self._fetch_and_decrypt_tenant_key(tenant_id, provider)
        if len(self._key_cache) >= _KEY_CACHE_MAX:
            self._key_cache.popitem(last=False)
        self._key_cache[cache_key] = (key_value, time.monotonic() + _KEY_CACHE_TTL)
        return key_value

    async def _fetch_and_decrypt_tenant_key(self, tenant_id: str, provider: str) -> str | None:
        """Fetch and decrypt tenant API key from database (uncached)."""
        config = await self._fetch_active_provider_config(tenant_id, provider)
        if config is None or config.encrypted_api_key is None:
            return None
        return self._decrypt_tenant_api_key(tenant_id, provider, cast(str, config.encrypted_api_key))

    def _decrypt_tenant_api_key(self, tenant_id: str, provider: str, encrypted_api_key: str) -> str | None:
        """Decrypt one already-fetched tenant provider configuration."""
        try:
            return self._get_encryption().decrypt(encrypted_api_key)
        except ValueError as e:
            logger.warning(
                f"Cannot decrypt tenant API key for {tenant_id}/{provider}: {e}. Tenant BYO key cannot be used."
            )
            return None
        except (TypeError, RuntimeError) as e:
            logger.error(f"Failed to decrypt API key for {tenant_id}/{provider}: {e}")
            return None

    async def _fetch_active_provider_config(
        self, tenant_id: str, provider: str, *, provider_snapshot: TenantProviderConfigurationSnapshot | None = None
    ) -> LLMConfigurationModel | None:
        """Fetch an active tenant LLM provider configuration."""
        if provider_snapshot is not None:
            if provider_snapshot.tenant_id != tenant_id:
                raise ValueError("Provider configuration snapshot belongs to another tenant")
            matches = [
                config
                for config in provider_snapshot.configurations
                if cast(str, config.provider).lower() == provider
                and cast(bool, config.is_active)
                and cast(str, config.key_source) == "tenant"
                and config.encrypted_api_key is not None
                and config.deleted_at is None
            ]
            if len(matches) > 1:
                from sqlalchemy.exc import MultipleResultsFound

                raise MultipleResultsFound("Multiple active tenant provider configurations")
            return matches[0] if matches else None
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(LLMConfigurationModel).where(
                            sa.and_(
                                sa.func.lower(LLMConfigurationModel.provider) == provider,
                                LLMConfigurationModel.is_active,
                                LLMConfigurationModel.key_source == "tenant",
                                LLMConfigurationModel.encrypted_api_key.isnot(None),
                                LLMConfigurationModel.deleted_at.is_(None),
                            )
                        )
                    )
                    config = result.scalar_one_or_none()
                    return config
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    logger.debug(
                        f"llm_configurations table not found (migration may not be run). "
                        f"No tenant key available for {tenant_id}/{provider}."
                    )
                    return None
                raise

    async def _get_tenant_bedrock_credentials(
        self, tenant_id: str, *, provider_snapshot: TenantProviderConfigurationSnapshot | None = None
    ) -> BedrockCredentialPayload | None:
        config = await self._fetch_active_provider_config(
            tenant_id, BEDROCK_PROVIDER_ID, provider_snapshot=provider_snapshot
        )
        if config is None or config.encrypted_api_key is None:
            return None
        return self._decode_tenant_bedrock_credentials(tenant_id, cast(str, config.encrypted_api_key))

    def _decode_tenant_bedrock_credentials(
        self,
        tenant_id: str,
        encrypted_api_key: str,
    ) -> BedrockCredentialPayload | None:
        try:
            decrypted = self._get_encryption().decrypt(encrypted_api_key)
            return decode_bedrock_payload(decrypted)
        except ValueError as e:
            logger.warning(f"Cannot decrypt tenant Bedrock credentials for {tenant_id}: {e}.")
            return None
        except (TypeError, RuntimeError) as e:
            logger.error(f"Failed to decrypt Bedrock credentials for {tenant_id}: {e}")
            return None

    async def get_tenant_bedrock_discovered_model_ids(
        self,
        tenant_id: str,
        *,
        provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
    ) -> frozenset[str]:
        config = await self._fetch_active_provider_config(
            tenant_id,
            BEDROCK_PROVIDER_ID,
            provider_snapshot=provider_snapshot,
        )
        if not config:
            return frozenset()
        preferences = getattr(config, "model_preferences", None)
        return bedrock_discovered_model_ids_from_preferences(preferences)

    async def get_bedrock_accessible_model_ids(
        self,
        tenant_id: str,
        *,
        model_ids: Sequence[str],
        credential_mode: Literal["platform", "byo"],
        resolved_credentials: ResolvedLiteLLMCredentials | None = None,
        provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
        deadline_s: float = BEDROCK_MODEL_DISCOVERY_DEADLINE_SECONDS,
    ) -> frozenset[str]:
        """Discover exact Bedrock targets for the credential scope that pays.

        The resolved billing scope is also the discovery-cache owner, so
        each tenant provider configuration keeps an isolated inventory. A bounded
        caller may time out, but shielded discovery keeps warming the cache for
        the next catalog request.
        """
        try:
            return await asyncio.wait_for(
                asyncio.shield(
                    self._discover_bedrock_accessible_model_ids(
                        tenant_id,
                        model_ids=model_ids,
                        credential_mode=credential_mode,
                        resolved_credentials=resolved_credentials,
                        provider_snapshot=provider_snapshot,
                    )
                ),
                timeout=deadline_s,
            )
        except TimeoutError as exc:
            raise BedrockModelDiscoveryError(
                "Bedrock model discovery timed out while reading the exact provider inventory.",
                status_code=504,
            ) from exc

    async def _discover_bedrock_accessible_model_ids(
        self,
        tenant_id: str,
        *,
        model_ids: Sequence[str],
        credential_mode: Literal["platform", "byo"],
        resolved_credentials: ResolvedLiteLLMCredentials | None = None,
        provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
    ) -> frozenset[str]:
        resolved = resolved_credentials or await self.resolve_litellm_credentials(
            tenant_id,
            f"{BEDROCK_PROVIDER_ID}/probe",
            credential_mode=credential_mode,
            provider_snapshot=provider_snapshot,
        )
        params = resolved.params
        raw_region = params.get("aws_region_name")
        if not isinstance(raw_region, str) or not raw_region:
            raise BedrockModelDiscoveryError("Resolved Bedrock credentials do not include an AWS region.")
        raw_api_key = params.get("api_key")
        auth_mode = (
            BEDROCK_AUTH_MODE_API_KEY
            if isinstance(raw_api_key, str) and raw_api_key
            else BEDROCK_AUTH_MODE_AWS_CREDENTIALS
        )
        payload = BedrockCredentialPayload(
            auth_mode=auth_mode,
            aws_region=raw_region,
            api_key=raw_api_key if isinstance(raw_api_key, str) and raw_api_key else None,
            aws_access_key_id=(
                params.get("aws_access_key_id") if isinstance(params.get("aws_access_key_id"), str) else None
            ),
            aws_secret_access_key=(
                params.get("aws_secret_access_key") if isinstance(params.get("aws_secret_access_key"), str) else None
            ),
            aws_session_token=(
                params.get("aws_session_token") if isinstance(params.get("aws_session_token"), str) else None
            ),
        )
        cache_owner = f"{resolved.billing_scope_id or tenant_id}:{resolved.credential_version_id}"
        evidence = await self._bedrock_discovery.discover_evidence(
            cache_owner,
            payload,
            target_model_ids=model_ids,
        )
        accessible_ids = bedrock_discovered_model_id_set(list(evidence.models))
        credential_version_id = resolved.credential_version_id
        if isinstance(credential_version_id, str) and credential_version_id.strip():
            from framework.llm.provider_model_access import remember_target_model_access

            remember_target_model_access(
                tenant_id=tenant_id,
                provider=BEDROCK_PROVIDER_ID,
                credential_version_id=credential_version_id,
                credential_mode=credential_mode,
                checked_model_ids=set(model_ids),
                available_model_ids=accessible_ids,
                observed_at=evidence.observed_at,
                expires_at=evidence.expires_at,
            )
        return frozenset(accessible_ids)

    async def discover_tenant_bedrock_models(
        self,
        tenant_id: str,
        *,
        refresh: bool = False,
        provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
    ) -> list[BedrockDiscoveredModel]:
        credentials = await self._get_tenant_bedrock_credentials(tenant_id, provider_snapshot=provider_snapshot)
        if not credentials:
            raise ValueError("Stored Bedrock credentials are required for model discovery.")
        return await self._bedrock_discovery.discover_cached(tenant_id, credentials, refresh=refresh)

    async def discover_bedrock_models_from_payload(
        self,
        credentials: BedrockCredentialPayload,
    ) -> list[BedrockDiscoveredModel]:
        return await self._bedrock_discovery.discover_from_payload(credentials)

    async def resolve_litellm_credentials(
        self,
        tenant_id: str | None,
        model: str,
        *,
        credential_mode: Literal["active", "platform", "byo"] = "active",
        provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
    ) -> ResolvedLiteLLMCredentials:
        """Resolve LiteLLM params and the billing identity of those credentials."""
        if credential_mode == "active":
            if not tenant_id:
                return ResolvedLiteLLMCredentials()
            uses_custom_keys = await self._tenant_uses_custom_keys(tenant_id)
        elif credential_mode == "platform":
            uses_custom_keys = False
        elif credential_mode == "byo":
            if not tenant_id:
                raise RuntimeError("BYO credential resolution requires a tenant ID.")
            uses_custom_keys = True
        else:
            raise ValueError(f"Unsupported credential mode: {credential_mode!r}")

        provider = get_model_provider(model)
        if not provider:
            raise RuntimeError(f"Cannot resolve provider billing identity for model {model!r}.")

        if provider != BEDROCK_PROVIDER_ID:
            if uses_custom_keys:
                assert tenant_id is not None
                config = await self._fetch_active_provider_config(
                    tenant_id,
                    provider,
                    provider_snapshot=provider_snapshot,
                )
                if config is None or config.encrypted_api_key is None:
                    raise RuntimeError(
                        f"Tenant '{tenant_id}' is configured to use custom API keys but no key was found "
                        f"for provider '{provider}'. Please configure your API key in Settings → LLM Configuration."
                    )
                api_key = self._decrypt_tenant_api_key(
                    tenant_id,
                    provider,
                    cast(str, config.encrypted_api_key),
                )
                if not api_key:
                    raise RuntimeError(
                        f"Tenant '{tenant_id}' is configured to use custom API keys but no key was found "
                        f"for provider '{provider}'. Please configure your API key in Settings → LLM Configuration."
                    )
                identity = byo_billing_identity(
                    tenant_id=tenant_id,
                    configuration_id=str(config.uuid),
                    provider=provider,
                    credential_components={"auth_mode": "api_key", "api_key": api_key},
                )
                pricing_authorization = self.pricing_authorization_for_configuration(config)
            else:
                api_key = await self._get_platform_api_key(provider)
                identity = platform_billing_identity(
                    tenant_id=tenant_id,
                    provider=provider,
                    credential_components={
                        "auth_mode": "api_key",
                        "api_key": api_key,
                    }
                    if api_key
                    else {"auth_mode": "provider_default_chain"},
                )
                pricing_authorization = "standard_list"
            if provider == OPENROUTER_PROVIDER_ID:
                params = openrouter_litellm_params(api_key)
            else:
                params = {"api_key": api_key} if api_key else {}
            return await self._resolved_credentials(
                params,
                identity,
                scope_kind="byo" if uses_custom_keys else "platform",
                pricing_authorization=pricing_authorization,
            )

        if uses_custom_keys:
            assert tenant_id is not None
            config = await self._fetch_active_provider_config(
                tenant_id,
                BEDROCK_PROVIDER_ID,
                provider_snapshot=provider_snapshot,
            )
            if config is None or config.encrypted_api_key is None:
                raise RuntimeError(
                    f"Tenant '{tenant_id}' is configured to use custom API keys but no Bedrock credentials were found. "
                    "Please configure Bedrock credentials in Settings → LLM Configuration."
                )
            credentials = self._decode_tenant_bedrock_credentials(tenant_id, cast(str, config.encrypted_api_key))
            if not credentials:
                raise RuntimeError(
                    f"Tenant '{tenant_id}' is configured to use custom API keys but no Bedrock credentials were found. "
                    "Please configure Bedrock credentials in Settings → LLM Configuration."
                )
            params = bedrock_litellm_params(credentials)
            identity = byo_billing_identity(
                tenant_id=tenant_id,
                configuration_id=str(config.uuid),
                provider=provider,
                credential_components=self._bedrock_credential_components(credentials),
            )
            return await self._resolved_credentials(
                params,
                identity,
                scope_kind="byo",
                pricing_authorization=self.pricing_authorization_for_configuration(config),
            )

        params: dict[str, str] = {}
        default_key = await self._get_platform_api_key(BEDROCK_PROVIDER_ID)
        if default_key:
            params["api_key"] = default_key
        region = resolve_effective_platform_bedrock_region()
        params["aws_region_name"] = region
        identity = platform_billing_identity(
            tenant_id=tenant_id,
            provider=provider,
            credential_components=await self._platform_bedrock_credential_components(
                api_key=default_key,
                region=region,
            ),
        )
        return await self._resolved_credentials(
            params,
            identity,
            scope_kind="platform",
            pricing_authorization="standard_list",
        )

    @staticmethod
    async def _resolved_credentials(
        params: dict[str, Any],
        identity: ProviderBillingIdentity,
        *,
        scope_kind: Literal["platform", "byo"],
        pricing_authorization: ProviderPricingAuthorization,
    ) -> ResolvedLiteLLMCredentials:
        return ResolvedLiteLLMCredentials(
            params=params,
            billing_scope_id=identity.billing_scope_id,
            credential_version_id=identity.credential_version_id,
            billing_scope_kind=scope_kind,
            pricing_authorization=pricing_authorization,
        )

    @staticmethod
    def _bedrock_credential_components(credentials: BedrockCredentialPayload) -> dict[str, str]:
        components = {
            "auth_mode": credentials.auth_mode,
            "aws_region": credentials.aws_region,
        }
        if credentials.auth_mode == BEDROCK_AUTH_MODE_API_KEY:
            components["api_key"] = cast(str, credentials.api_key)
        else:
            components["aws_access_key_id"] = cast(str, credentials.aws_access_key_id)
            components["aws_secret_access_key"] = cast(str, credentials.aws_secret_access_key)
            if credentials.aws_session_token:
                components["aws_session_token"] = credentials.aws_session_token
        return components

    @staticmethod
    async def _platform_bedrock_credential_components(*, api_key: str | None, region: str) -> dict[str, str]:
        """Describe the exact effective Bedrock credential and payer identity."""
        if api_key:
            return {
                "auth_mode": "api_key",
                "api_key": api_key,
                "aws_region": region,
            }
        return await asyncio.to_thread(_platform_bedrock_default_chain_components, region)

    async def save_tenant_key(
        self,
        tenant_id: str,
        provider: str,
        api_key: str,
        user_id: str,
        model_preferences: dict | None = None,
        allowed_models: list[str] | None = None,
    ) -> LLMConfigurationModel:
        """
        Save or update tenant API key configuration.

        Preserves the active source and required coverage for an already active BYO policy.

        Args:
            tenant_id: Tenant identifier
            provider: LLM provider
            api_key: API key to encrypt and store
            user_id: User ID for audit trail
            model_preferences: Optional model preferences dict

        Returns:
            LLMConfigurationModel instance
        """
        provider = self._normalize_provider(provider)
        normalized_api_key = api_key.strip()
        if not normalized_api_key:
            raise ValueError("API key cannot be empty.")
        encrypted_key = self._get_encryption().encrypt(normalized_api_key)
        key_last_four, key_fingerprint = self._key_metadata(normalized_api_key)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        sa.func.lower(LLMConfigurationModel.provider) == provider,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            existing = result.scalar_one_or_none()
            retained_model_ids = set(cast(Any, existing).allowed_models or []) if existing is not None else set()
            new_configuration_id = str(uuid.uuid4()) if existing is None else None
            configuration_id = (
                str(cast(Any, existing).uuid) if existing is not None else cast(str, new_configuration_id)
            )
            effective_pricing_authorization = "standard_list"
            normalized_allowed = (
                list(cast(Any, existing).allowed_models or [])
                if existing is not None and allowed_models is None
                else self._validate_model_list(
                    allowed_models,
                    provider,
                    retained_model_ids=retained_model_ids,
                )
            )
            if any(model_id not in retained_model_ids for model_id in normalized_allowed):
                billing_identity = byo_billing_identity(
                    tenant_id=tenant_id,
                    configuration_id=configuration_id,
                    provider=provider,
                    credential_components={"auth_mode": "api_key", "api_key": normalized_api_key},
                )
                await self._validate_new_byo_model_pricing_for_scope(
                    provider=provider,
                    billing_scope_id=billing_identity.billing_scope_id,
                    model_ids=normalized_allowed,
                    retained_model_ids=retained_model_ids,
                )

            if policy_state.mode == "byo":
                await self._validate_model_access_references_in_session(
                    session, removed_models=frozenset(retained_model_ids) - frozenset(normalized_allowed)
                )
            if existing:
                # Update existing
                existing.encrypted_api_key = encrypted_key
                existing.key_source = "tenant"
                existing.model_preferences = model_preferences
                existing.allowed_models = normalized_allowed
                existing.key_last_four = key_last_four
                existing.key_fingerprint = key_fingerprint
                existing.pricing_authorization = effective_pricing_authorization
                existing.updated_by_user_id = user_id
                existing.is_active = True
                existing.provider = provider
                logger.info(f"Updated LLM config for {tenant_id}/{provider}")
            else:
                # Create new
                assert new_configuration_id is not None
                existing = LLMConfigurationModel(
                    uuid=new_configuration_id,
                    provider=provider,
                    encrypted_api_key=encrypted_key,
                    key_source="tenant",
                    model_preferences=model_preferences,
                    allowed_models=normalized_allowed,
                    key_last_four=key_last_four,
                    key_fingerprint=key_fingerprint,
                    pricing_authorization=effective_pricing_authorization,
                    is_active=True,
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
                session.add(existing)
                logger.info(f"Created new LLM config for {tenant_id}/{provider}")

            # Preserve the active source. Existing BYO tenants fail atomically
            # if this edit would remove required chat or embedding coverage.
            await self._validate_active_byo_policy_in_session(
                session,
                policy_state=policy_state,
            )

            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                policy_state = await self._lock_model_policy_state_in_session(session)
                result = await session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            sa.func.lower(LLMConfigurationModel.provider) == provider,
                            LLMConfigurationModel.deleted_at.is_(None),
                        )
                    )
                )
                existing = result.scalar_one()
                retry_pricing_authorization = "standard_list"
                retry_retained_model_ids = set(cast(Any, existing).allowed_models or [])
                normalized_allowed = (
                    list(cast(Any, existing).allowed_models or [])
                    if allowed_models is None
                    else self._validate_model_list(
                        allowed_models,
                        provider,
                        retained_model_ids=retry_retained_model_ids,
                    )
                )
                if policy_state.mode == "byo":
                    await self._validate_model_access_references_in_session(
                        session, removed_models=frozenset(retry_retained_model_ids) - frozenset(normalized_allowed)
                    )
                if any(model_id not in retry_retained_model_ids for model_id in normalized_allowed):
                    retry_billing_identity = byo_billing_identity(
                        tenant_id=tenant_id,
                        configuration_id=str(cast(Any, existing).uuid),
                        provider=provider,
                        credential_components={"auth_mode": "api_key", "api_key": normalized_api_key},
                    )
                    await self._validate_new_byo_model_pricing_for_scope(
                        provider=provider,
                        billing_scope_id=retry_billing_identity.billing_scope_id,
                        model_ids=normalized_allowed,
                        retained_model_ids=retry_retained_model_ids,
                    )
                existing.encrypted_api_key = encrypted_key
                existing.key_source = "tenant"
                existing.model_preferences = model_preferences
                existing.allowed_models = normalized_allowed
                existing.key_last_four = key_last_four
                existing.key_fingerprint = key_fingerprint
                existing.pricing_authorization = retry_pricing_authorization
                existing.updated_by_user_id = user_id
                existing.is_active = True
                existing.provider = provider
                await self._validate_active_byo_policy_in_session(
                    session,
                    policy_state=policy_state,
                )
                await session.commit()
            await session.refresh(existing)
            self._invalidate_tenant_caches(tenant_id)
            return existing

    async def save_bedrock_credentials(
        self,
        tenant_id: str,
        *,
        auth_mode: str | None,
        aws_region: str | None,
        user_id: str,
        api_key: str | None = None,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
        model_preferences: dict | None = None,
        allowed_models: list[str] | None = None,
    ) -> LLMConfigurationModel:
        validated_auth_mode = validate_bedrock_auth_mode(auth_mode, default_api_key=True)
        validated_region = validate_bedrock_region(aws_region)

        if validated_auth_mode == BEDROCK_AUTH_MODE_API_KEY:
            validated_api_key = validate_bedrock_secret_value(api_key, "api_key")
            payload = BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_API_KEY,
                aws_region=validated_region,
                api_key=validated_api_key,
            )
        else:
            validated_access_key_id = validate_bedrock_secret_value(aws_access_key_id, "aws_access_key_id")
            validated_secret_access_key = validate_bedrock_secret_value(
                aws_secret_access_key,
                "aws_secret_access_key",
            )
            validated_session_token = None
            if aws_session_token is not None:
                validated_session_token = validate_bedrock_secret_value(
                    aws_session_token,
                    "aws_session_token",
                )
            payload = BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region=validated_region,
                aws_access_key_id=validated_access_key_id,
                aws_secret_access_key=validated_secret_access_key,
                aws_session_token=validated_session_token,
            )

        discovered_models = await self.discover_bedrock_models_from_payload(payload)
        discovered_model_ids = bedrock_discovered_model_id_set(discovered_models)
        encrypted_key = self._get_encryption().encrypt(encode_bedrock_payload(payload))
        credential_label = (
            payload.api_key if payload.auth_mode == BEDROCK_AUTH_MODE_API_KEY else payload.aws_access_key_id
        )
        assert credential_label is not None
        key_last_four = credential_label[-4:] if len(credential_label) >= 4 else credential_label
        billing_components = self._bedrock_credential_components(payload)
        key_fingerprint = self._credential_components_fingerprint(billing_components)
        stored_preferences = bedrock_model_preferences(
            model_preferences,
            auth_mode=validated_auth_mode,
            aws_region=validated_region,
            discovered_models=discovered_models,
        )

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        sa.func.lower(LLMConfigurationModel.provider) == BEDROCK_PROVIDER_ID,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            existing = result.scalar_one_or_none()
            retained_model_ids = set(cast(Any, existing).allowed_models or []) if existing is not None else set()
            new_configuration_id = str(uuid.uuid4()) if existing is None else None
            configuration_id = (
                str(cast(Any, existing).uuid) if existing is not None else cast(str, new_configuration_id)
            )
            effective_pricing_authorization = "standard_list"
            normalized_allowed = (
                list(cast(Any, existing).allowed_models or [])
                if existing is not None and allowed_models is None
                else self._validate_model_list(
                    allowed_models,
                    BEDROCK_PROVIDER_ID,
                    additional_supported_model_ids=discovered_model_ids,
                    retained_model_ids=retained_model_ids,
                )
            )
            if any(model_id not in retained_model_ids for model_id in normalized_allowed):
                billing_identity = byo_billing_identity(
                    tenant_id=tenant_id,
                    configuration_id=configuration_id,
                    provider=BEDROCK_PROVIDER_ID,
                    credential_components=billing_components,
                )
                await self._validate_new_byo_model_pricing_for_scope(
                    provider=BEDROCK_PROVIDER_ID,
                    billing_scope_id=billing_identity.billing_scope_id,
                    model_ids=normalized_allowed,
                    retained_model_ids=retained_model_ids,
                )

            if policy_state.mode == "byo":
                await self._validate_model_access_references_in_session(
                    session, removed_models=frozenset(retained_model_ids) - frozenset(normalized_allowed)
                )
            if existing:
                existing.encrypted_api_key = encrypted_key
                existing.key_source = "tenant"
                existing.model_preferences = stored_preferences
                existing.allowed_models = normalized_allowed
                existing.key_last_four = key_last_four
                existing.key_fingerprint = key_fingerprint
                existing.pricing_authorization = effective_pricing_authorization
                existing.updated_by_user_id = user_id
                existing.is_active = True
                existing.provider = BEDROCK_PROVIDER_ID
                logger.info(f"Updated Bedrock LLM config for {tenant_id}")
            else:
                assert new_configuration_id is not None
                existing = LLMConfigurationModel(
                    uuid=new_configuration_id,
                    provider=BEDROCK_PROVIDER_ID,
                    encrypted_api_key=encrypted_key,
                    key_source="tenant",
                    model_preferences=stored_preferences,
                    allowed_models=normalized_allowed,
                    key_last_four=key_last_four,
                    key_fingerprint=key_fingerprint,
                    pricing_authorization=effective_pricing_authorization,
                    is_active=True,
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
                session.add(existing)
                logger.info(f"Created Bedrock LLM config for {tenant_id}")

            await self._validate_active_byo_policy_in_session(
                session,
                policy_state=policy_state,
            )
            await session.commit()
            await session.refresh(existing)
            self._invalidate_tenant_caches(tenant_id)
            return existing

    async def get_tenant_configurations(self, tenant_id: str) -> list[LLMConfigurationModel]:
        """
        Get all active LLM configurations for a tenant.

        Args:
            tenant_id: Tenant identifier

        Returns:
            List of LLMConfigurationModel instances
        """
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.is_active,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            return list(result.scalars().all())

    async def update_model_preferences(
        self,
        tenant_id: str,
        provider: str,
        model_preferences: dict | None,
        user_id: str,
        allowed_models: list[str] | None = None,
    ) -> LLMConfigurationModel:
        """Update model preferences for an existing tenant LLM configuration."""
        normalized_provider = self._normalize_provider(provider)
        normalized_allowed: list[str] | None = None
        discovered_models: list[BedrockDiscoveredModel] | None = None
        discovered_with_encrypted_key: str | None = None
        retained_model_ids: set[str] = set()
        if normalized_provider == BEDROCK_PROVIDER_ID:
            async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
                result = await session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            sa.func.lower(LLMConfigurationModel.provider) == normalized_provider,
                            LLMConfigurationModel.is_active,
                            LLMConfigurationModel.deleted_at.is_(None),
                        )
                    )
                )
                config = result.scalar_one_or_none()
                if config is None:
                    raise ValueError(f"LLM configuration not found for provider {provider!r}")
                encrypted_api_key = getattr(config, "encrypted_api_key", None)
                discovered_with_encrypted_key = encrypted_api_key if isinstance(encrypted_api_key, str) else None
                retained_model_ids = set(cast(Any, config).allowed_models or [])

            credentials = (
                self._decode_tenant_bedrock_credentials(tenant_id, encrypted_api_key)
                if isinstance(encrypted_api_key, str)
                else None
            )
            if credentials is None:
                raise ValueError("Stored Bedrock credentials are required for model discovery.")
            discovered_models = await self._bedrock_discovery.discover_cached(tenant_id, credentials, refresh=True)
            discovered_model_ids = bedrock_discovered_model_id_set(discovered_models)
            normalized_allowed = (
                self._validate_model_list(
                    allowed_models,
                    normalized_provider,
                    additional_supported_model_ids=discovered_model_ids,
                    retained_model_ids=retained_model_ids,
                )
                if allowed_models is not None
                else None
            )

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        sa.func.lower(LLMConfigurationModel.provider) == normalized_provider,
                        LLMConfigurationModel.is_active,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            config = result.scalar_one_or_none()
            if config is None:
                raise ValueError(f"LLM configuration not found for provider {provider!r}")

            if normalized_provider == BEDROCK_PROVIDER_ID:
                if discovered_models is None:
                    raise RuntimeError("Bedrock model discovery did not complete.")
                if getattr(config, "encrypted_api_key", None) != discovered_with_encrypted_key:
                    raise RuntimeError("Bedrock credentials changed during model discovery; retry the update.")
                auth_mode = bedrock_auth_mode_from_preferences(getattr(config, "model_preferences", None))
                aws_region = bedrock_region_from_preferences(getattr(config, "model_preferences", None))
                raw_existing_preferences = getattr(config, "model_preferences", None)
                if not isinstance(raw_existing_preferences, dict):
                    raise ValueError("Stored Bedrock configuration is missing model_preferences.")
                existing_preferences = dict(raw_existing_preferences)
                if model_preferences is not None:
                    if not isinstance(model_preferences, dict):
                        raise ValueError("Bedrock model_preferences must be an object.")
                    existing_preferences.update(model_preferences)
                model_preferences = bedrock_model_preferences(
                    existing_preferences,
                    auth_mode=auth_mode,
                    aws_region=aws_region,
                    discovered_models=discovered_models,
                )
                current_retained_model_ids: set[str] = set()
                if allowed_models is not None:
                    current_retained_model_ids = set(cast(Any, config).allowed_models or [])
                    normalized_allowed = self._validate_model_list(
                        allowed_models,
                        normalized_provider,
                        additional_supported_model_ids=bedrock_discovered_model_id_set(discovered_models),
                        retained_model_ids=current_retained_model_ids,
                    )
                else:
                    normalized_allowed = None
                billing_components = (
                    self._bedrock_credential_components(credentials) if normalized_allowed is not None else None
                )
            else:
                current_retained_model_ids = set()
                if allowed_models is not None:
                    current_retained_model_ids = set(cast(Any, config).allowed_models or [])
                    normalized_allowed = self._validate_model_list(
                        allowed_models,
                        normalized_provider,
                        retained_model_ids=current_retained_model_ids,
                    )
                else:
                    normalized_allowed = None
                billing_components = None
                if normalized_allowed is not None:
                    encrypted_api_key = getattr(config, "encrypted_api_key", None)
                    api_key = (
                        self._decrypt_tenant_api_key(tenant_id, normalized_provider, encrypted_api_key)
                        if isinstance(encrypted_api_key, str)
                        else None
                    )
                    if not api_key:
                        raise ValueError(f"Stored credentials are unavailable for provider {provider!r}")
                    billing_components = {"auth_mode": "api_key", "api_key": api_key}

            if normalized_allowed is not None:
                assert billing_components is not None
                billing_identity = byo_billing_identity(
                    tenant_id=tenant_id,
                    configuration_id=str(cast(Any, config).uuid),
                    provider=normalized_provider,
                    credential_components=billing_components,
                )
                await self._validate_new_byo_model_pricing_for_scope(
                    provider=normalized_provider,
                    billing_scope_id=billing_identity.billing_scope_id,
                    model_ids=normalized_allowed,
                    retained_model_ids=current_retained_model_ids,
                )

            if policy_state.mode == "byo" and normalized_allowed is not None:
                await self._validate_model_access_references_in_session(
                    session, removed_models=frozenset(current_retained_model_ids) - frozenset(normalized_allowed)
                )
            config.model_preferences = model_preferences
            if normalized_allowed is not None:
                config.allowed_models = normalized_allowed
            config.updated_by_user_id = user_id
            await self._validate_active_byo_policy_in_session(
                session,
                policy_state=policy_state,
            )
            await session.commit()
            await session.refresh(config)
            self._invalidate_tenant_caches(tenant_id)
            return config

    async def delete_tenant_key(self, tenant_id: str, config_uuid: str, user_id: str) -> bool:
        """
        Soft delete a tenant LLM configuration.

        Args:
            tenant_id: Tenant identifier
            config_uuid: Configuration UUID
            user_id: User ID for audit trail

        Returns:
            True if deleted, False if not found
        """
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.uuid == config_uuid,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            config = result.scalar_one_or_none()

            if not config:
                return False

            raw_provider = str(getattr(config, "provider", "")).strip().lower()
            if (
                policy_state.mode == "byo"
                and is_supported_provider_id(raw_provider)
                and str(getattr(config, "key_source", "")) == "tenant"
            ):
                await self._validate_model_access_references_in_session(
                    session, disabled_providers=frozenset({raw_provider})
                )
                remaining_result = await session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            LLMConfigurationModel.uuid != config_uuid,
                            LLMConfigurationModel.is_active,
                            LLMConfigurationModel.deleted_at.is_(None),
                        )
                    )
                )
                remaining_configs = list(remaining_result.scalars().all())
                self._validate_byo_policy_ready(
                    self._with_model_availability(
                        await self._build_model_policy_from_configs("byo", remaining_configs),
                        disabled_providers=policy_state.disabled_providers,
                        enabled_models=policy_state.enabled_models,
                        disabled_models=policy_state.disabled_models,
                        enabled_embedding_models=policy_state.enabled_embedding_models,
                    )
                )

            # Soft delete
            config.deleted_at = utc_now_naive()
            config.encrypted_api_key = None
            config.key_last_four = None
            config.key_fingerprint = None
            config.updated_by_user_id = user_id
            await session.commit()
            self._invalidate_tenant_caches(tenant_id)

            logger.info(f"Deleted LLM config {config_uuid} for {tenant_id}")
            return True


@cache
def get_tenant_llm_service() -> TenantLLMService:
    """Return the shared TenantLLMService singleton.

    ``functools.cache`` keeps a single instance per process so all callers
    share the same internal caches (BYOK status, decrypted keys, etc.).
    Tests that need a fresh instance can call
    ``get_tenant_llm_service.cache_clear()``.
    """
    return TenantLLMService()


async def resolve_tenant_litellm_credentials(
    tenant_id: str | None,
    model: str,
    *,
    credential_mode: Literal["active", "platform", "byo"] = "active",
    provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
) -> ResolvedLiteLLMCredentials:
    """Resolve tenant/provider credentials as LiteLLM request kwargs."""
    return await get_tenant_llm_service().resolve_litellm_credentials(
        tenant_id,
        model,
        credential_mode=credential_mode,
        provider_snapshot=provider_snapshot,
    )


async def resolve_tenant_model(
    tenant_id: str | None,
    model: str | None,
    *,
    task: str | None = None,
    principal: AuthenticatedPrincipal | None = None,
    allow_fallback: bool = True,
    require_vision: bool = False,
    require_tools: bool = False,
    require_json_object: bool = False,
    require_json_schema: bool = False,
    effective_policy: TenantModelPolicy | None = None,
) -> ResolvedTenantModel:
    """Resolve the model one LLM call runs on through the model waterfall (see ``TenantLLMService.resolve_model``)."""
    return await get_tenant_llm_service().resolve_model(
        tenant_id,
        model,
        task=task,
        principal=principal,
        allow_fallback=allow_fallback,
        require_vision=require_vision,
        require_tools=require_tools,
        require_json_object=require_json_object,
        require_json_schema=require_json_schema,
        effective_policy=effective_policy,
    )


async def resolve_task_model(
    task: str,
    *,
    require_vision: bool = False,
    require_tools: bool = False,
    require_json_object: bool = False,
    require_json_schema: bool = False,
) -> ResolvedTenantModel:
    """The current tenant's model for a framework-owned call that has no explicit model choice.

    The call declares only its task and required capabilities; the model waterfall
    (tenant Default model, then the cheapest capable enabled model) picks the model.
    Pass the result to the LLM service as ``model=resolved.model, _resolved_model=resolved``.
    """
    from framework.context.tool_context import get_tenant_id

    return await get_tenant_llm_service().resolve_model(
        get_tenant_id(),
        None,
        task=task,
        require_vision=require_vision,
        require_tools=require_tools,
        require_json_object=require_json_object,
        require_json_schema=require_json_schema,
    )


async def resolve_vision_model(tenant_id: str, model: str | None) -> str:
    """The model for a call that carries images: ``model`` when it accepts images, else the waterfall's vision model.

    The waterfall (tenant Default model, then the cheapest enabled vision model) raises
    :class:`TenantModelPolicyError` when the tenant has no model that accepts images.
    """
    if model is not None and supports_vision(model):
        return model
    resolved = await get_tenant_llm_service().resolve_model(
        tenant_id, None, task="image attachments", require_vision=True
    )
    return resolved.model


async def validate_tenant_embedding_model(tenant_id: str | None, model: str) -> None:
    """Validate a KB-pinned embedding model against supported tenant access."""
    await get_tenant_llm_service().validate_explicit_embedding_model(tenant_id, model)


def _model_input_cost(model: str) -> Decimal:
    """Per-1k input-token price that ranks waterfall candidates; unpriced models sort last."""
    spec = get_model_spec(model)
    if spec is None or not spec.cost_per_1k_tokens:
        return Decimal("Infinity")
    input_rate = spec.cost_per_1k_tokens.get("input")
    return input_rate if input_rate is not None else Decimal("Infinity")


def chat_model_waterfall(
    policy: TenantModelPolicy,
    explicit_models: Sequence[str | None],
    *,
    require_vision: bool = False,
    require_tools: bool = False,
    require_json_object: bool = False,
    require_json_schema: bool = False,
) -> list[str]:
    """Order the chat models one call may run on, most preferred first.

    The explicit choices in order, then the tenant Default model, then every other
    enabled (BYO: allowed) chat model by input price and model id. Only models the
    policy enables and that have every required capability are listed. The
    cheapest-model step never moves a call onto OpenRouter unless an explicit choice
    or the Default model is itself an OpenRouter model.
    """

    def qualifies(model: str) -> bool:
        return (
            get_model_category(model) == "chat"
            and policy.is_model_enabled(model)
            and (not require_vision or supports_vision(model))
            and (not require_tools or supports_tools(model))
            and (not require_json_object or supports_json_object_response_format(model))
            and (not require_json_schema or supports_json_schema_response_format(model))
        )

    ordered: list[str] = []
    for model in (*explicit_models, policy.default_model):
        if model is not None and model not in ordered and qualifies(model):
            ordered.append(model)
    openrouter_chosen = any(
        model is not None and get_model_provider(model, default=None) == OPENROUTER_PROVIDER_ID
        for model in (*explicit_models, policy.default_model)
    )
    pool = policy.allowed_models if policy.uses_byo else frozenset(get_model_catalog_ids(agent_invocable=True))
    ordered.extend(
        sorted(
            (
                model
                for model in pool
                if model not in ordered
                and qualifies(model)
                and (openrouter_chosen or get_model_provider(model, default=None) != OPENROUTER_PROVIDER_ID)
            ),
            key=lambda model: (_model_input_cost(model), model),
        )
    )
    return ordered


# Provider API defaults for sampling parameters the catalog publishes no default for.
PROVIDER_DEFAULT_TOP_P = 1.0
PROVIDER_DEFAULT_PENALTY = 0.0


def resolved_agent_llm_config(policy: TenantModelPolicy, llm_config: Mapping[str, Any]) -> dict[str, Any]:
    """The model and generation values an agent turn with ``llm_config`` runs with under ``policy``.

    The model comes from :func:`chat_model_waterfall`, the resolver agent turns use; a stored model is the
    explicit choice, and a stored ``response_format`` adds its JSON capability (with no fallback past a
    stored model, as at run time). Each sampling value is the stored one fitted to the model, else what the
    provider applies: the catalog default temperature, and the API defaults for ``top_p`` and penalties on
    models that accept them (``None`` where the model does not). ``max_tokens`` is the output limit the turn sends:
    the stored budget, else the model's catalog maximum, fitted under the context guard
    (:meth:`MemoryConfig.output_token_limit_for`). ``model`` is ``None`` only when nothing can run the agent.
    """
    response_format = llm_config.get("response_format")
    response_format_type = response_format.get("type") if isinstance(response_format, Mapping) else None
    stored_model = llm_config.get("model")
    candidates = chat_model_waterfall(
        policy,
        (stored_model,),
        require_json_object=response_format_type == "json_object",
        require_json_schema=response_format_type == "json_schema",
    )
    model = candidates[0] if candidates else None
    if response_format_type is not None and stored_model is not None and model != stored_model:
        model = None
    spec = get_model_spec(model) if model is not None else None
    supported = spec.supported_sampling_params if spec is not None else frozenset()

    def sampling(key: str, provider_default: float) -> float | None:
        if model is None or key not in supported:
            return None
        value = llm_config.get(key)
        return value if value is not None else provider_default

    stored_temperature = llm_config.get("temperature")
    temperature = None
    if model is not None:
        temperature = (
            normalize_temperature_for_model(model, stored_temperature)
            if stored_temperature is not None
            else spec.default_temperature
            if spec is not None
            else None
        )
    from framework.agents.conversation_memory import MemoryConfig

    max_tokens = (
        MemoryConfig().output_token_limit_for(model, llm_config.get("max_tokens")) if model is not None else None
    )
    return {
        "model": model,
        "temperature": temperature,
        "top_p": sampling("top_p", PROVIDER_DEFAULT_TOP_P),
        "frequency_penalty": sampling("frequency_penalty", PROVIDER_DEFAULT_PENALTY),
        "presence_penalty": sampling("presence_penalty", PROVIDER_DEFAULT_PENALTY),
        "max_tokens": max_tokens,
        "reasoning": (
            agent_turn_reasoning(llm_config, model).model_dump(mode="json", exclude_none=True)
            if model is not None
            else None
        ),
    }


def _no_model_message(
    task: str,
    *,
    tenant_id: str | None,
    uses_byo: bool,
    require_vision: bool,
    require_tools: bool,
    require_json_object: bool,
    require_json_schema: bool,
) -> str:
    required = [
        capability
        for needed, capability in (
            (require_vision, "vision"),
            (require_tools, "tool calling"),
            (require_json_object, "JSON object responses"),
            (require_json_schema, "strict JSON-schema responses"),
        )
        if needed
    ]
    capability_hint = f" with {' and '.join(required)} support" if required else ""
    source = "allowed" if uses_byo else "enabled"
    return (
        f"No chat model can run {task} for tenant '{tenant_id}': the tenant has no {source} chat model"
        f"{capability_hint}. Enable one or set a Default model that has it."
    )


def resolve_chat_model_from_policy(
    policy: TenantModelPolicy,
    explicit_models: Sequence[str | None],
    *,
    task: str,
    tenant_id: str | None,
    require_vision: bool = False,
    require_tools: bool = False,
    require_json_object: bool = False,
    require_json_schema: bool = False,
) -> str:
    """The first model of :func:`chat_model_waterfall`, from an already-loaded policy.

    Raises :class:`TenantModelPolicyError` naming ``task`` when no model qualifies.
    Provider entitlement is applied by :meth:`TenantLLMService.resolve_model` at dispatch.
    """
    candidates = chat_model_waterfall(
        policy,
        explicit_models,
        require_vision=require_vision,
        require_tools=require_tools,
        require_json_object=require_json_object,
        require_json_schema=require_json_schema,
    )
    if not candidates:
        raise TenantModelPolicyError(
            _no_model_message(
                task,
                tenant_id=tenant_id,
                uses_byo=policy.uses_byo,
                require_vision=require_vision,
                require_tools=require_tools,
                require_json_object=require_json_object,
                require_json_schema=require_json_schema,
            )
        )
    return candidates[0]


def _validate_reflection_model(model: object) -> str | None:
    """Validate an optional reflection model against the exact catalog contract."""
    if model is None:
        return None
    normalized = normalize_supported_model_id(model, field_name="reflection model", allow_none=False)
    return validate_json_schema_model_id(normalized)


async def resolve_reflection_model(
    tenant_id: str | None,
    agent_reflection_model: str | None,
    *,
    principal: AuthenticatedPrincipal | None = None,
) -> str:
    """Resolve the reflection judge model through the model waterfall.

    Explicit choices are the agent's ``reflection_model``, then the tenant house
    default (``tenant_config.default_reflection_model``); after them come the tenant
    Default model and the cheapest enabled strict-JSON-schema chat model. Raises
    :class:`TenantModelPolicyError` when no model qualifies; the reflection tool
    then publishes the draft under its fail-open policy, unchanged.
    """
    service = get_tenant_llm_service()
    if not tenant_id:
        if agent_reflection_model is None:
            raise TenantModelPolicyError("Reflection needs an explicit reflection model when no tenant is active.")
        resolved = await service.resolve_model(
            None,
            agent_reflection_model,
            task="reflection",
            principal=principal,
            allow_fallback=False,
            require_json_schema=True,
        )
        return resolved.model
    if principal is None:
        from framework.context.tool_context import get_auth_principal

        principal = get_auth_principal()
    from framework.execution.scoped_runtime import merge_runtime_effective_model_policy

    policy = merge_runtime_effective_model_policy(await service.get_model_policy(tenant_id), principal)
    resolved = await service.resolve_model(
        tenant_id,
        resolve_reflection_model_from_policy(policy, agent_reflection_model, tenant_id=tenant_id),
        task="reflection",
        principal=principal,
        require_json_schema=True,
        effective_policy=policy,
    )
    return resolved.model


def resolve_reflection_model_from_policy(
    policy: TenantModelPolicy,
    agent_reflection_model: str | None,
    *,
    tenant_id: str | None = None,
) -> str:
    """Resolve the reflection judge model from an already-loaded policy.

    Shares the waterfall with :func:`resolve_reflection_model` so callers holding a
    policy (the config endpoint's effective default) never re-fetch it or drift.
    """
    return resolve_chat_model_from_policy(
        policy,
        (agent_reflection_model, policy.default_reflection_model),
        task="reflection",
        tenant_id=tenant_id,
        require_json_schema=True,
    )
