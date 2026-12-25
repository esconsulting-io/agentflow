"""Tenant model settings, pricing and policy validation."""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Sequence
import contextlib
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import json
from typing import Any, Literal, cast
import uuid

import sqlalchemy as sa
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_configuration_errors import AgentConfigurationConflict
from agentflow_core.config import environment as envvars
from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL, local_development_features_enabled
from agentflow_core.database.connection import (
    get_current_tenant,
    get_database,
    tenant_context,
)
from agentflow_core.database.migration_models import Agent, LLMConfigurationModel, TenantConfigModel
from agentflow_core.llm.billing.bedrock_billing_dimensions import (
    BedrockBillingDimensionError,
    bedrock_pricing_model_id,
)
from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
from agentflow_core.llm.billing.model_spec_pricing import published_catalog_rate_card
from agentflow_core.llm.billing.provider_rate_cards import (
    ProviderPricingAuthorization,
    ProviderRateCard,
    ProviderRateCardPricingError,
    ProviderRateEntry,
    canonical_provider_rate_card_model_id,
)
from agentflow_core.llm.billing.provider_receipts import requires_exact_provider_cost_receipt
from agentflow_core.llm.council_models import validate_council_models
from agentflow_core.llm.embedding_dimensions import EmbeddingDimensionError, storage_dimension_for_model
from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.model_registry import (
    get_decision_model_ids,
    get_image_generation_model_ids,
    get_known_model_ids,
    get_model_catalog_ids,
    get_model_category,
    get_model_provider,
    get_supported_embedding_model_ids,
    is_agentflow_model_catalog_id,
    is_model_catalog_candidate,
    normalize_supported_model_id,
    sort_model_ids_for_display,
    supports_json_object_response_format,
    supports_json_schema_response_format,
    supports_tools,
    supports_vision,
)
from agentflow_core.llm.operation_catalog import SUPPORTED_RERANK_MODEL_IDS
from agentflow_core.llm.provider_model_access import (
    ProviderModelAccess,
    is_provider_model_access_probe_supported,
    provider_entitlement_reason,
)
from agentflow_core.llm.providers.bedrock_access import (
    BEDROCK_PROVIDER_ID,
    BedrockModelDiscovery,
)
from agentflow_core.llm.providers.bedrock_identity import (
    platform_aws_credentials_available,
)
from agentflow_core.llm.providers.secrets_manager import (
    SecretsManagerService,
    resolve_platform_provider_api_key,
)
from agentflow_core.llm.tenant_credential_encryption import TenantCredentialEncryptionMixin
from agentflow_core.llm.tenant_default_models import (
    _TENANT_CONFIG_SINGLETON_ID,
)
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy, TenantModelPolicyError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.provider_ids import OPENROUTER_PROVIDER_ID
from agentflow_core.security.fingerprints import credential_fingerprint
from agentflow_core.utils.db_session import session_scope, write_scope

logger = get_logger()

_LOCAL_DEVELOPMENT_BEDROCK_REGION = "us-west-2"
_BEDROCK_REGION_ENV_NAMES = ("AWS_REGION_NAME", "AWS_REGION", "AWS_DEFAULT_REGION")
_POLICY_CAPABILITY_NAMES = ("vision", "tool calling", "JSON object responses", "strict JSON-schema responses")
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


EXTRA_BYO_MODELS_BY_PROVIDER: dict[str, frozenset[str]] = {
    "cohere": SUPPORTED_RERANK_MODEL_IDS,
    "openai": frozenset(model_id for model_id in SUPPORTED_EMBEDDING_MODEL_IDS if model_id.startswith("openai/")),
    "bedrock": frozenset(model_id for model_id in SUPPORTED_EMBEDDING_MODEL_IDS if model_id.startswith("bedrock/")),
    "openrouter": frozenset(
        model_id for model_id in SUPPORTED_EMBEDDING_MODEL_IDS if model_id.startswith("openrouter/")
    ),
}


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
    if (
        require_provider_access
        and is_provider_model_access_probe_supported(model_id)
        and (provider_access is None or provider_access.accessible is not True)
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
    entries = TenantModelSettings._rate_card_entries_for_model_operation(card, model_id)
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
        env_name: value for env_name in _BEDROCK_REGION_ENV_NAMES if (value := envvars.read_env(env_name, "").strip())
    }
    distinct_regions = set(configured.values())
    if len(distinct_regions) > 1:
        raise RuntimeError(
            "Bedrock source region environment variables disagree; configure exactly one effective AWS region."
        )
    if distinct_regions:
        return distinct_regions.pop()
    if local_development_features_enabled():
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


@dataclass(frozen=True)
class TenantModelAccessSettings:
    """Saved selections only; this does not describe credential or invocation readiness."""

    mode: Literal["platform", "byo"]
    enabled_models: tuple[str, ...]
    enabled_embedding_models: tuple[str, ...]
    disabled_providers: tuple[str, ...]


def get_supported_byo_model_ids(provider: str | None = None) -> list[str]:
    """Return model IDs accepted in persisted BYO policy allowlists."""
    supported_embedding_model_ids = set(get_supported_embedding_model_ids())
    model_ids = set(get_known_model_ids())
    for extra_models in EXTRA_BYO_MODELS_BY_PROVIDER.values():
        model_ids.update(extra_models)
    if provider:
        normalized = provider.strip().lower()
        model_ids = {model for model in model_ids if TenantModelSettings._model_matches_provider(model, normalized)}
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


class TenantModelSettings(TenantCredentialEncryptionMixin):
    """Shared policy and storage operations for the tenant model service."""

    def __init__(self):
        self.secrets_manager = SecretsManagerService()
        self._encryption = None
        self._key_cache: OrderedDict[tuple[str, str], tuple[str | None, float]] = OrderedDict()
        self._bedrock_discovery = BedrockModelDiscovery()

    @contextlib.asynccontextmanager
    async def _database_for_tenant(self, tenant_id: str):
        """Resolve the tenant DB under the explicit tenant argument."""
        if get_current_tenant() not in (None, tenant_id):
            raise ValueError("Provider configuration tenant differs from the active tenant context")
        async with tenant_context(tenant_id):
            yield await get_database()

    @contextlib.asynccontextmanager
    async def _tenant_scope(
        self, tenant_id: str, session: AsyncSession | None, *, write: bool = False, invalidate: bool = False
    ) -> AsyncIterator[AsyncSession]:
        """Join the caller's session (current tenant only) or own one; ``invalidate`` drops caches once committed."""
        if session is not None and get_current_tenant() != tenant_id:
            raise ValueError("A joined session must belong to the current tenant")
        async with (
            self._database_for_tenant(tenant_id) as db,
            write_scope(db, session) if write else session_scope(db, session) as scoped_session,
        ):
            yield scoped_session
        if invalidate:
            self._invalidate_tenant_caches_on_commit(tenant_id, session)

    def _invalidate_tenant_caches_on_commit(self, tenant_id: str, session: AsyncSession | None) -> None:
        """Invalidate now after an owned commit; a joined session invalidates when its caller commits."""
        if session is None:
            return self._invalidate_tenant_caches(tenant_id)
        invalidate = lambda _committed: self._invalidate_tenant_caches(tenant_id)  # noqa: E731
        sa_event.listen(session.sync_session, "after_commit", invalidate, once=True)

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
            if not TenantModelSettings._model_matches_provider(model, provider):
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
        validated = TenantModelSettings._validate_exact_id_list(
            models,
            field_name="allowed_models",
            item_label="BYO model",
            supported_ids=None,
        )
        for model in validated:
            if not TenantModelSettings._model_matches_provider(model, provider):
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
        return TenantModelSettings._validate_exact_id_list(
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
        return TenantModelSettings._validate_exact_id_list(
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
        return TenantModelSettings._validate_exact_id_list(
            models,
            field_name="enabled_models",
            item_label="enabled model",
            supported_ids=None,
        )

    @staticmethod
    def _validate_enabled_embedding_model_ids(models: object) -> list[str]:
        validated = TenantModelSettings._validate_exact_id_list(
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
        return TenantModelSettings._validate_enabled_embedding_model_ids(models)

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
            default_image_generation_model=default_image_generation_model,
            default_decision_model=default_decision_model,
            default_council_models=default_council_models,
        )

    async def _get_model_policy_in_session(self, session, policy_state: _TenantModelPolicyState) -> TenantModelPolicy:
        configs = []
        if policy_state.mode == "byo":
            result = await session.execute(sa.select(LLMConfigurationModel).where(LLMConfigurationModel.live()))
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
            raise AgentConfigurationConflict(
                f"Model {model!r} is not available in this tenant. Select an enabled model."
            )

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

    def _policy_capability_gap(self, model: str, required: tuple[bool, bool, bool, bool]) -> str | None:
        """Return the first required capability (vision, tools, JSON object, JSON schema) ``model`` lacks."""
        checks = (self._model_supports_policy_vision, supports_tools)
        checks += (supports_json_object_response_format, supports_json_schema_response_format)
        for needed, name, check in zip(required, _POLICY_CAPABILITY_NAMES, checks, strict=True):
            if needed and not check(model):
                return name
        return None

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

    async def get_model_access_settings(
        self, tenant_id: str, *, session: AsyncSession | None = None
    ) -> TenantModelAccessSettings:
        """Read only saved policy columns, without credentials, discovery, or initialization."""
        async with self._tenant_scope(tenant_id, session) as session:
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

    async def get_llm_key_mode(
        self, tenant_id: str, *, session: AsyncSession | None = None
    ) -> Literal["platform", "byo"]:
        """Return tenant-wide LLM key mode.

        New tenants default to platform mode. Provider configuration changes
        preserve the active mode; source activation is an explicit operation.
        """
        async with self._tenant_scope(tenant_id, session) as session:
            result = await session.execute(
                sa.text("SELECT llm_key_mode FROM tenant_config WHERE id = CAST(:id AS UUID)"),
                {"id": _TENANT_CONFIG_SINGLETON_ID},
            )
            mode = result.scalar_one_or_none()
        if mode is None:
            raise ValueError("Tenant LLM policy row is missing.")
        return self._validate_llm_key_mode(mode)

    async def _load_model_policy_inputs(
        self, tenant_id: str, *, session: AsyncSession | None = None
    ) -> tuple[
        _TenantModelPolicyState,
        list[LLMConfigurationModel],
        dict[str, str | None],
        str | None,
        str | None,
        tuple[str, ...],
        str | None,
    ]:
        """Load the complete persisted policy snapshot in one tenant query."""
        async with self._tenant_scope(tenant_id, session) as scoped_session:
            result = await scoped_session.execute(
                sa.select(
                    TenantConfigModel.llm_key_mode,
                    TenantConfigModel.llm_disabled_providers,
                    TenantConfigModel.llm_enabled_models,
                    TenantConfigModel.llm_disabled_models,
                    TenantConfigModel.llm_enabled_embedding_models,
                    TenantConfigModel.llm_helper_models,
                    TenantConfigModel.default_model,
                    TenantConfigModel.default_image_generation_model,
                    TenantConfigModel.default_council_models,
                    TenantConfigModel.default_decision_model,
                    LLMConfigurationModel,
                )
                .select_from(TenantConfigModel)
                .outerjoin(
                    LLMConfigurationModel,
                    sa.and_(
                        LLMConfigurationModel.live(),
                    ),
                )
                .where(TenantConfigModel.id == uuid.UUID(_TENANT_CONFIG_SINGLETON_ID))
            )
            rows = result.all()

        if not rows:
            raise ValueError("Tenant LLM policy row is missing.")

        state = self._model_policy_state_from_row(rows[0][:5])
        configs = [row[10] for row in rows if row[10] is not None]
        return (
            state,
            configs,
            self._validate_persisted_helper_models(rows[0][5]),
            rows[0][6],
            rows[0][7],
            self._validate_persisted_council_models(rows[0][8]),
            rows[0][9],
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
            sa.select(Agent.id, Agent.name, Agent.llm_config).where(Agent.live()).order_by(Agent.id)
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
        session: AsyncSession | None = None,
    ) -> None:
        async with self._tenant_scope(tenant_id, session, write=True, invalidate=True) as session:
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

    async def set_llm_key_mode(
        self, tenant_id: str, mode: Literal["platform", "byo"], *, updated_by: str, session: AsyncSession | None = None
    ) -> Literal["platform", "byo"]:
        if mode not in LLM_KEY_MODES:
            raise ValueError("llm key mode must be 'platform' or 'byo'")
        async with self._tenant_scope(tenant_id, session, write=True, invalidate=True) as session:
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
        return mode

    async def _get_platform_api_key(self, provider: str) -> str | None:
        """Resolve a platform-managed key without consulting tenant state."""
        return await resolve_platform_provider_api_key(provider, secrets_manager=self.secrets_manager)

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
            default_image_generation_model=default_image_generation_model,
            default_decision_model=default_decision_model,
            default_council_models=default_council_models,
        )
        return configs, policy, helper_models

    async def set_helper_models(
        self, tenant_id: str, helper_models: object, *, updated_by: str, session: AsyncSession | None = None
    ) -> dict[str, str | None]:
        validated = self._validate_helper_models(helper_models)
        async with self._tenant_scope(tenant_id, session, write=True) as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.live(),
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
        return validated

    async def set_default_model(
        self, tenant_id: str, model: str | None, *, updated_by: str, session: AsyncSession | None = None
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
        async with self._tenant_scope(tenant_id, session, write=True) as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            if normalized is not None:
                if get_model_category(normalized) != "chat":
                    raise ValueError(f"Model {normalized!r} is not a chat model.")
                result = await session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            LLMConfigurationModel.live(),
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
        return normalized

    async def set_default_council_models(
        self, tenant_id: str, models: object, *, updated_by: str, session: AsyncSession | None = None
    ) -> tuple[str, ...]:
        """Replace the workspace default council models.

        ``models`` must be 2-5 distinct chat models that produce strict JSON Schema, each enabled in this tenant (in
        BYO mode, one its keys allow).

        Raises:
            ValueError: ``models`` is not such a list.
        """
        validated = validate_council_models(models)
        async with self._tenant_scope(tenant_id, session, write=True) as session:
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
        return validated
