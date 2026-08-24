"""Tenant-aware LLM configuration and API key management"""

from collections import OrderedDict
from collections.abc import Sequence
import contextlib
from dataclasses import dataclass, field
from functools import cache
import json
import os
import time
from typing import Any, Literal, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, ProgrammingError

from config.settings import DEFAULT_EMBEDDING_MODEL, DEFAULT_REFLECTION_LLM_MODEL
from framework.billing.pricing import has_model_pricing
from framework.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import LLMConfigurationModel, TenantConfigModel
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.llm.model_registry import (
    get_agentflow_model_catalog_ids,
    get_default_enabled_model_ids,
    get_known_model_ids,
    get_model_category,
    get_model_provider,
    get_model_spec,
    get_supported_model_ids,
    is_agentflow_model_catalog_id,
    is_catalog_model,
    is_model_currently_available,
    model_display_sort_key,
    normalize_supported_model_id,
    sort_model_ids_for_display,
    supports_json_schema_response_format,
    supports_tools,
    supports_vision,
    validate_json_schema_model_id,
)
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.logging.enhanced_logger import get_logger
from framework.security.fingerprints import credential_fingerprint
from framework.services.bedrock_llm import (
    BEDROCK_AUTH_MODE_API_KEY,
    BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
    BEDROCK_AUTH_MODE_KEY,
    BEDROCK_DISCOVERED_MODEL_IDS_KEY,
    BEDROCK_PROVIDER_ID,
    BEDROCK_REGION_KEY,
    BedrockCredentialPayload,
    BedrockDiscoveredModel,
    BedrockModelDiscovery,
    bedrock_auth_mode_from_preferences,
    bedrock_discovered_model_id_set,
    bedrock_discovered_model_ids_from_preferences,
    bedrock_litellm_params,
    bedrock_model_preferences,
    bedrock_region_from_preferences,
    bedrock_secret_metadata,
    decode_bedrock_payload,
    encode_bedrock_payload,
    validate_bedrock_auth_mode,
    validate_bedrock_region,
    validate_bedrock_secret_value,
)
from framework.services.secrets_manager import SecretsManagerService
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.encryption import get_encryption_service

logger = get_logger()

_KEY_CACHE_TTL = 30  # seconds — short TTL for decrypted API keys (security-sensitive)
_KEY_CACHE_MAX = 1000
_TENANT_CONFIG_SINGLETON_ID = "00000000-0000-0000-0000-000000000001"
LLM_KEY_MODES = {"platform", "byo"}
SUPPORTED_PROVIDER_IDS = frozenset(
    {"openai", "anthropic", "google", "xai", BEDROCK_PROVIDER_ID, OPENROUTER_PROVIDER_ID}
)
_OPENAI_EMBEDDING_MODEL_IDS = (
    DEFAULT_EMBEDDING_MODEL,
    "openai/text-embedding-3-large",
    "openai/text-embedding-ada-002",
)
SUPPORTED_EMBEDDING_MODEL_IDS = (
    *_OPENAI_EMBEDDING_MODEL_IDS,
    "bedrock/amazon.titan-embed-text-v2:0",
    "openrouter/openai/text-embedding-3-small",
)
EXTRA_BYO_MODELS_BY_PROVIDER: dict[str, frozenset[str]] = {
    "openai": frozenset(_OPENAI_EMBEDDING_MODEL_IDS),
    "bedrock": frozenset({"bedrock/amazon.titan-embed-text-v2:0"}),
    "openrouter": frozenset({"openrouter/openai/text-embedding-3-small"}),
}
_PLATFORM_NON_CHAT_MODEL_IDS = frozenset(
    model
    for model in [*get_supported_model_ids(), DEFAULT_EMBEDDING_MODEL]
    if model and get_model_category(model) != "chat"
)
__all__ = [
    "BEDROCK_AUTH_MODE_API_KEY",
    "BEDROCK_AUTH_MODE_AWS_CREDENTIALS",
    "BEDROCK_AUTH_MODE_KEY",
    "BEDROCK_DISCOVERED_MODEL_IDS_KEY",
    "BEDROCK_PROVIDER_ID",
    "BEDROCK_REGION_KEY",
    "BedrockCredentialPayload",
    "BedrockDiscoveredModel",
    "ResolvedLiteLLMCredentials",
    "ResolvedTenantModel",
    "SUPPORTED_EMBEDDING_MODEL_IDS",
    "TenantLLMService",
    "TenantModelPolicy",
    "TenantModelPolicyError",
    "get_available_guardrail_model_ids",
    "bedrock_litellm_params",
    "cached_tenant_litellm_credentials",
    "get_supported_byo_model_ids",
    "get_supported_provider_ids",
    "get_tenant_llm_service",
    "invalidate_tenant_litellm_credentials",
    "is_supported_provider_id",
    "openrouter_litellm_params",
    "resolve_reflection_model",
    "resolve_reflection_model_from_policy",
    "resolve_guardrail_model_from_policy",
    "resolve_tenant_api_key",
    "resolve_tenant_litellm_credentials",
    "resolve_tenant_model",
    "store_tenant_litellm_credentials",
]


@dataclass(frozen=True)
class TenantModelPolicy:
    mode: Literal["platform", "byo"]
    configured_providers: frozenset[str]
    allowed_models: frozenset[str]
    enabled_models: frozenset[str] = field(default_factory=lambda: frozenset(get_default_enabled_model_ids()))
    disabled_providers: frozenset[str] = field(default_factory=frozenset)
    disabled_models: frozenset[str] = field(default_factory=frozenset)
    enabled_embedding_models: frozenset[str] = field(default_factory=lambda: frozenset({DEFAULT_EMBEDDING_MODEL}))
    # Tenant-admin house default judge for reflection. ``None`` means "no tenant
    # default"; the reflection resolver then falls back to the platform default
    # or the cheapest enabled schema-capable chat model.
    default_reflection_model: str | None = None

    @property
    def uses_byo(self) -> bool:
        return self.mode == "byo"

    def is_provider_enabled(self, provider: str | None) -> bool:
        return bool(provider) and provider not in self.disabled_providers

    def is_model_enabled(self, model: str) -> bool:
        provider = get_model_provider(model, default="")
        category = get_model_category(model)
        if category == "embedding":
            if model not in self.enabled_embedding_models:
                return False
            return not self.uses_byo or provider in self.configured_providers
        if not self.is_provider_enabled(provider) or model in self.disabled_models:
            return False
        if category == "chat" and (model not in self.enabled_models or not is_agentflow_model_catalog_id(model)):
            return False
        return not self.uses_byo or model in self.allowed_models

    def is_guardrail_model_enabled(self, model: str) -> bool:
        """Return whether a chat model is enabled for guardrail evaluation."""
        if get_model_category(model) != "chat":
            return False
        provider = get_model_provider(model, default="")
        if not self.is_provider_enabled(provider) or model in self.disabled_models:
            return False
        return model in (self.allowed_models if self.uses_byo else self.enabled_models)


@dataclass(frozen=True)
class ResolvedTenantModel:
    model: str
    policy: TenantModelPolicy
    was_remapped: bool = False


@dataclass(frozen=True)
class ResolvedLiteLLMCredentials:
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _TenantModelPolicyState:
    mode: Literal["platform", "byo"]
    disabled_providers: frozenset[str]
    enabled_models: frozenset[str]
    disabled_models: frozenset[str]
    enabled_embedding_models: frozenset[str] = field(default_factory=lambda: frozenset({DEFAULT_EMBEDDING_MODEL}))


class TenantModelPolicyError(RuntimeError):
    """Raised when a tenant BYO model policy blocks an LLM call."""


def get_available_chat_model_ids(policy: TenantModelPolicy) -> set[str]:
    """Return catalog chat models currently allowed by a tenant policy."""
    return {model_id for model_id in get_agentflow_model_catalog_ids() if policy.is_model_enabled(model_id)}


def get_available_guardrail_model_ids(policy: TenantModelPolicy) -> set[str]:
    """Return live tenant-enabled chat models that support strict JSON-schema responses."""
    return {
        model_id
        for model_id in get_known_model_ids()
        if is_model_currently_available(model_id)
        and policy.is_guardrail_model_enabled(model_id)
        and supports_json_schema_response_format(model_id)
    }


def resolve_guardrail_model_from_policy(
    policy: TenantModelPolicy,
    preferred_model: str | None,
    *,
    tenant_id: str | None = None,
) -> str:
    """Select a live strict-schema guardrail model, preferring the shipped default."""
    available_models = get_available_guardrail_model_ids(policy)
    if not available_models:
        raise TenantModelPolicyError(
            f"Tenant '{tenant_id}' has no enabled chat model that supports strict JSON-schema responses."
        )
    if preferred_model is not None and preferred_model in available_models:
        return preferred_model
    return sort_model_ids_for_display(available_models)[0]


def get_supported_byo_model_ids(provider: str | None = None) -> list[str]:
    """Return model IDs accepted in persisted BYO policy allowlists."""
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
            if get_model_provider(model, default="") != BEDROCK_PROVIDER_ID or model in SUPPORTED_EMBEDDING_MODEL_IDS
        }
    model_ids = {
        model
        for model in model_ids
        if model in SUPPORTED_EMBEDDING_MODEL_IDS or is_model_currently_available(model) or is_catalog_model(model)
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
# costs up to two tenant-DB round trips (``get_llm_key_mode`` is read once by
# ``get_api_key`` and, when that finds no key, again by ``resolve_api_key`` to
# decide whether the miss is an error). Those round trips queue on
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
_credential_cache: OrderedDict[tuple[str, str], tuple[dict[str, Any], float]] = OrderedDict()


def cached_tenant_litellm_credentials(tenant_id: str | None, model: str) -> ResolvedLiteLLMCredentials | None:
    """Return cached credentials for ``(tenant_id, model)``, or ``None`` on miss/expiry."""
    if not tenant_id:
        return None
    cache_key = (tenant_id, model)
    entry = _credential_cache.get(cache_key)
    if entry is None:
        _emit_cache_metric("litellm_credentials", hit=False)
        return None
    params, expires_at = entry
    if time.monotonic() >= expires_at:
        del _credential_cache[cache_key]
        _emit_cache_metric("litellm_credentials", hit=False)
        return None
    _credential_cache.move_to_end(cache_key)
    _emit_cache_metric("litellm_credentials", hit=True)
    # Copy on the way out: consumers own the params mapping they receive, and a
    # mutation of a shared entry would put one tenant's key on another's request.
    return ResolvedLiteLLMCredentials(dict(params))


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
        dict(credentials.params),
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
    ) -> list[str]:
        if models is None:
            return []
        supported = set(get_supported_byo_model_ids(provider))
        if provider == BEDROCK_PROVIDER_ID:
            supported &= set(additional_supported_model_ids or ())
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
            if get_model_category(model) == "chat" and not has_model_pricing(model):
                raise ValueError(f"Model {model!r} does not have configured pricing.")
            if model in validated:
                raise ValueError(f"Duplicate BYO model id: {model!r}")
            if get_model_category(model) == "embedding":
                raise ValueError("Provider model allowlists must not contain embedding models.")
            validated.append(model)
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
    def _validate_enabled_model_ids(models: object) -> list[str]:
        return TenantLLMService._validate_exact_id_list(
            models,
            field_name="enabled_models",
            item_label="enabled model",
            supported_ids=set(get_agentflow_model_catalog_ids()),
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
            supported_ids=set(SUPPORTED_EMBEDDING_MODEL_IDS),
        )
        if len(validated) != 1:
            raise ValueError("Select exactly one embedding model.")
        return validated

    @staticmethod
    def _validate_persisted_enabled_embedding_model_ids(models: object) -> list[str]:
        return TenantLLMService._validate_enabled_embedding_model_ids(models)

    @staticmethod
    def _validate_helper_models(value: object) -> dict[str, str | None]:
        if not isinstance(value, dict):
            raise ValueError("helper_models must be an object.")

        expected_keys = {helper.value for helper in AgentFlowLLMHelper}
        if set(value) != expected_keys:
            raise ValueError(f"helper_models must contain exactly: {', '.join(sorted(expected_keys))}.")

        helper_models: dict[str, str | None] = {}
        for helper in AgentFlowLLMHelper:
            model = value[helper.value]
            if model is None:
                helper_models[helper.value] = None
                continue
            if not isinstance(model, str) or not is_agentflow_model_catalog_id(model):
                raise ValueError(f"Unsupported AgentFlow chat model for {helper.value!r}: {model!r}.")
            helper_models[helper.value] = model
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
    ) -> tuple[list[str], list[str]]:
        disabled_provider_ids = cls._validate_disabled_provider_ids(disabled_providers)
        enabled_model_ids = cls._validate_enabled_model_ids(enabled_models)
        disabled_provider_set = set(disabled_provider_ids)

        has_enabled_chat_model = any(
            get_model_provider(model, default="") not in disabled_provider_set for model in enabled_model_ids
        )
        if not has_enabled_chat_model:
            raise ValueError("Model availability must leave at least one chat model enabled.")

        return disabled_provider_ids, enabled_model_ids

    @staticmethod
    def _key_metadata(api_key: str) -> tuple[str, str]:
        stripped = api_key.strip()
        return stripped[-4:] if len(stripped) >= 4 else stripped, credential_fingerprint(stripped)

    def _invalidate_tenant_caches(self, tenant_id: str) -> None:
        stale_keys = [cache_key for cache_key in self._key_cache if cache_key[0] == tenant_id]
        for cache_key in stale_keys:
            del self._key_cache[cache_key]
        self._bedrock_discovery.invalidate_tenant(tenant_id)
        invalidate_tenant_litellm_credentials(tenant_id)

    def _build_model_policy_from_configs(
        self, mode: Literal["platform", "byo"], configs: list[LLMConfigurationModel]
    ) -> TenantModelPolicy:
        if mode == "platform":
            return TenantModelPolicy(mode=mode, configured_providers=frozenset(), allowed_models=frozenset())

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

            provider_allowed = self._validate_model_list(
                explicit_allowed,
                provider,
                additional_supported_model_ids=bedrock_discovered_model_ids_from_preferences(
                    getattr(config, "model_preferences", None)
                )
                if provider == BEDROCK_PROVIDER_ID
                else None,
            )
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
        default_reflection_model: str | None = None,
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
            default_reflection_model=default_reflection_model,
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
    ) -> None:
        result = await session.execute(
            sa.select(LLMConfigurationModel).where(
                sa.and_(
                    LLMConfigurationModel.is_active,
                    LLMConfigurationModel.deleted_at.is_(None),
                )
            )
        )
        policy = self._build_model_policy_from_configs("byo", list(result.scalars().all()))
        self._validate_byo_policy_ready(
            self._with_model_availability(
                policy,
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
            )
        )

    def _validate_byo_policy_ready(self, policy: TenantModelPolicy) -> None:
        if not policy.configured_providers:
            raise ValueError("Save at least one tenant LLM provider key before enabling BYO mode.")

        enabled_models = frozenset(model for model in policy.allowed_models if policy.is_model_enabled(model))

        if not any(get_model_category(model) == "chat" for model in enabled_models):
            raise ValueError("BYO mode requires at least one chat model in the tenant model allowlist.")

        if not any(
            get_model_category(model) == "embedding" and policy.is_model_enabled(model)
            for model in SUPPORTED_EMBEDDING_MODEL_IDS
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

    async def _apply_byo_mode_if_policy_ready_in_session(
        self,
        tenant_id: str,
        session,
        *,
        policy_state: _TenantModelPolicyState,
    ) -> None:
        await session.flush()
        try:
            await self._validate_byo_policy_ready_in_session(session, policy_state=policy_state)
        except ValueError:
            if policy_state.mode == "byo":
                raise
            return

        await self._set_tenant_uses_custom_keys_in_session(tenant_id, True, session)

    async def get_llm_key_mode(self, tenant_id: str) -> Literal["platform", "byo"]:
        """Return tenant-wide LLM key mode.

        New tenants default to platform mode. Saving tenant keys switches the
        mode to BYO once the resulting policy has required chat and embedding
        coverage; BYO mode stays on until explicitly changed.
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
    ) -> tuple[
        _TenantModelPolicyState,
        list[LLMConfigurationModel],
        dict[str, str | None],
        str | None,
    ]:
        """Load the complete persisted policy snapshot in one tenant query."""
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(
                    TenantConfigModel.llm_key_mode,
                    TenantConfigModel.llm_disabled_providers,
                    TenantConfigModel.llm_enabled_models,
                    TenantConfigModel.llm_disabled_models,
                    TenantConfigModel.llm_enabled_embedding_models,
                    TenantConfigModel.llm_helper_models,
                    TenantConfigModel.default_reflection_model,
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
        configs = [row[7] for row in rows if row[7] is not None]
        return state, configs, self._validate_helper_models(rows[0][5]), rows[0][6]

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
            if policy_state.mode == "byo":
                await self._validate_byo_policy_ready_in_session(
                    session,
                    policy_state=policy_state,
                    enabled_embedding_models=frozenset(enabled_model_ids),
                )

            if frozenset(enabled_model_ids) != policy_state.enabled_embedding_models:
                await session.execute(
                    sa.text(
                        """
                        UPDATE knowledge_bases
                        SET config = jsonb_set(
                                COALESCE(config, '{}'::jsonb),
                                '{source_config,needs_reindex}',
                                'true'::jsonb,
                                true
                            ),
                            updated_at = NOW()
                        WHERE is_active IS TRUE
                        """
                    )
                )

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
                await self._validate_byo_policy_ready_in_session(
                    session,
                    policy_state=policy_state,
                )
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
        else:
            # Tenant NOT opted in: ONLY use platform-default default key, skip database lookup
            try:
                default_key = await self.secrets_manager.get_api_key(provider)
            except ValueError:
                # Provider not in platform-default's managed set (e.g. cohere, voyage, bedrock) -
                # not an error, just means litellm should use its own env-var lookup.
                return None
            if default_key:
                logger.debug(f"Using default platform-default key for {tenant_id}/{provider}")
                return default_key
            if provider == "google":
                gemini_api_key = os.getenv("GEMINI_API_KEY")
                if gemini_api_key:
                    return gemini_api_key
            if provider == OPENROUTER_PROVIDER_ID:
                openrouter_api_key = os.getenv("OPENROUTER_API_KEY")
                if openrouter_api_key:
                    return openrouter_api_key
            logger.debug(f"No default platform-default API key available for provider {provider}")
            return None

    async def resolve_api_key(self, tenant_id: str | None, model: str) -> str | None:
        """
        Resolve the API key for a tenant + model string.

        Returns the key if found, None if no tenant or tenant uses platform-default keys.
        Raises RuntimeError if tenant opted into BYOK but has no key for the provider.
        """
        if not tenant_id:
            return None
        provider = get_model_provider(model)
        if provider is None:
            return None
        if provider == BEDROCK_PROVIDER_ID and await self._tenant_uses_custom_keys(tenant_id):
            credentials = await self._get_tenant_bedrock_credentials(tenant_id)
            if credentials and credentials.auth_mode == BEDROCK_AUTH_MODE_API_KEY:
                return credentials.api_key
            if credentials and credentials.auth_mode == BEDROCK_AUTH_MODE_AWS_CREDENTIALS:
                return None
            raise RuntimeError(
                f"Tenant '{tenant_id}' is configured to use custom API keys but no Bedrock credentials were found. "
                "Please configure Bedrock credentials in Settings → LLM Configuration."
            )
        api_key = await self.get_api_key(tenant_id, provider)
        if api_key:
            return api_key
        if await self._tenant_uses_custom_keys(tenant_id):
            raise RuntimeError(
                f"Tenant '{tenant_id}' is configured to use custom API keys but no key was found "
                f"for provider '{provider}'. Please configure your API key in Settings → LLM Configuration."
            )
        return None

    async def _tenant_uses_custom_keys(self, tenant_id: str) -> bool:
        """Read the current tenant LLM key mode."""
        return await self.get_llm_key_mode(tenant_id) == "byo"

    async def get_model_policy(self, tenant_id: str) -> TenantModelPolicy:
        """Return the current tenant model policy.

        Model policy is authorization state. Read it from durable tenant state
        on every call so a write handled by another worker is immediately
        visible here.
        """
        policy, _ = await self.get_model_policy_with_helpers(tenant_id)
        return policy

    async def get_model_policy_with_helpers(
        self,
        tenant_id: str,
    ) -> tuple[TenantModelPolicy, dict[str, str | None]]:
        _, policy, helper_models = await self.get_model_configuration_snapshot(tenant_id)
        return policy, helper_models

    async def get_model_configuration_snapshot(
        self,
        tenant_id: str,
    ) -> tuple[list[LLMConfigurationModel], TenantModelPolicy, dict[str, str | None]]:
        state, configs, helper_models, default_reflection_model = await self._load_model_policy_inputs(tenant_id)
        policy = self._build_model_policy_from_configs(state.mode, configs)
        policy = self._with_model_availability(
            policy,
            disabled_providers=state.disabled_providers,
            enabled_models=state.enabled_models,
            disabled_models=state.disabled_models,
            enabled_embedding_models=state.enabled_embedding_models,
            default_reflection_model=default_reflection_model,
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
                self._build_model_policy_from_configs(policy_state.mode, list(result.scalars().all())),
                disabled_providers=policy_state.disabled_providers,
                enabled_models=policy_state.enabled_models,
                disabled_models=policy_state.disabled_models,
                enabled_embedding_models=policy_state.enabled_embedding_models,
            )
            for helper in AgentFlowLLMHelper:
                model = validated[helper.value]
                if model is None:
                    continue
                if not policy.is_model_enabled(model):
                    raise ValueError(f"Model {model!r} is not available for {helper.value!r}.")
                if helper.requires_structured_output and not supports_json_schema_response_format(model):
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

        ``None`` clears the tenant default so reflection resolves the platform
        default or the cheapest enabled schema-capable chat model. A non-null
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
                    self._build_model_policy_from_configs(policy_state.mode, list(result.scalars().all())),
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

    async def resolve_model(
        self,
        tenant_id: str | None,
        model: str,
        *,
        allow_fallback: bool = True,
        require_vision: bool = False,
        require_tools: bool = False,
        require_json_schema: bool = False,
        effective_policy: TenantModelPolicy | None = None,
    ) -> ResolvedTenantModel:
        """Resolve an effective model satisfying the tenant policy and requested capabilities."""
        if model != model.strip():
            raise TenantModelPolicyError("Model id cannot include leading or trailing whitespace.")
        requested = model
        if not tenant_id:
            if require_vision and not self._model_supports_policy_vision(requested):
                raise TenantModelPolicyError(f"Model '{requested}' does not support vision.")
            if require_tools and not supports_tools(requested):
                raise TenantModelPolicyError(f"Model '{requested}' does not support tool calling.")
            if require_json_schema and not supports_json_schema_response_format(requested):
                raise TenantModelPolicyError(f"Model '{requested}' does not support strict JSON-schema responses.")
            return ResolvedTenantModel(model=requested, policy=TenantModelPolicy("platform", frozenset(), frozenset()))

        policy = effective_policy if effective_policy is not None else await self.get_model_policy(tenant_id)
        requested_category = get_model_category(requested)
        requested_known = (
            requested in _PLATFORM_NON_CHAT_MODEL_IDS
            or requested in SUPPORTED_EMBEDDING_MODEL_IDS
            or is_agentflow_model_catalog_id(requested)
            or (policy.uses_byo and requested in policy.allowed_models)
        )
        if not requested_known:
            raise TenantModelPolicyError(
                f"Unsupported model '{requested}' for tenant '{tenant_id}'. "
                "Choose a supported provider-qualified model id."
            )

        requested_enabled = policy.is_model_enabled(requested)
        requested_allowed = (
            requested in policy.enabled_embedding_models
            if requested_category == "embedding"
            else requested in policy.allowed_models
        )
        requested_supports_vision = not require_vision or self._model_supports_policy_vision(requested)
        requested_supports_tools = not require_tools or supports_tools(requested)
        requested_supports_json_schema = not require_json_schema or supports_json_schema_response_format(requested)
        if (
            not policy.uses_byo
            and requested_enabled
            and requested_supports_vision
            and requested_supports_tools
            and requested_supports_json_schema
        ):
            return ResolvedTenantModel(model=requested, policy=policy)

        if (
            policy.uses_byo
            and requested_enabled
            and requested_allowed
            and requested_supports_vision
            and requested_supports_tools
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
            if not requested_supports_json_schema:
                raise TenantModelPolicyError(f"Model '{requested}' does not support strict JSON-schema responses.")
            raise TenantModelPolicyError(
                f"Model '{requested}' is not allowed in tenant '{tenant_id}'. "
                "Choose a model from the tenant BYO LLM policy."
            )

        if policy.uses_byo and requested_category != "embedding":
            candidate_model_ids = policy.allowed_models
        elif requested_category == "chat":
            candidate_model_ids = policy.enabled_models
        elif requested_category == "embedding":
            candidate_model_ids = policy.enabled_embedding_models
        else:
            candidate_model_ids = _PLATFORM_NON_CHAT_MODEL_IDS
        candidates = [
            candidate
            for candidate in sort_model_ids_for_display(candidate_model_ids)
            if get_model_category(candidate) == requested_category
        ]

        for candidate in candidates:
            if (
                policy.is_model_enabled(candidate)
                and (not require_vision or self._model_supports_policy_vision(candidate))
                and (not require_tools or supports_tools(candidate))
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
    ) -> ResolvedTenantModel | None:
        policy, helper_models = await self.get_model_policy_with_helpers(tenant_id)
        return self.helper_model_for_policy(policy, helper_models, helper)

    @staticmethod
    def helper_model_for_policy(
        policy: TenantModelPolicy,
        helper_models: dict[str, str | None],
        helper: AgentFlowLLMHelper,
    ) -> ResolvedTenantModel | None:
        model = helper_models[helper.value]
        if (
            model is None
            or not policy.is_model_enabled(model)
            or (helper.requires_structured_output and not supports_json_schema_response_format(model))
        ):
            return None
        return ResolvedTenantModel(model=model, policy=policy)

    async def _set_tenant_uses_custom_keys_in_session(self, tenant_id: str, use_custom: bool, _session) -> None:
        """
        Set the tenant's opt-in flag for using custom API keys (within existing session).

        Args:
            tenant_id: Tenant identifier
            use_custom: True to use custom keys, False to use platform-default keys
            session: Database session (must be active)
        """

        mode = "byo" if use_custom else "platform"
        await _session.execute(
            sa.text(
                """
                INSERT INTO tenant_config (id, llm_key_mode, updated_at)
                VALUES (CAST(:id AS UUID), :mode, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    llm_key_mode = EXCLUDED.llm_key_mode,
                    updated_at = NOW()
                """
            ),
            {"id": _TENANT_CONFIG_SINGLETON_ID, "mode": mode},
        )
        logger.info(f"Set tenant LLM key mode for {tenant_id}: {mode}")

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
        encrypted_api_key = cast(str, config.encrypted_api_key)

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

    async def _fetch_active_provider_config(self, tenant_id: str, provider: str) -> LLMConfigurationModel | None:
        """Fetch an active tenant LLM provider configuration."""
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

    async def _get_tenant_bedrock_credentials(self, tenant_id: str) -> BedrockCredentialPayload | None:
        config = await self._fetch_active_provider_config(tenant_id, BEDROCK_PROVIDER_ID)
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
    ) -> frozenset[str]:
        config = await self._fetch_active_provider_config(tenant_id, BEDROCK_PROVIDER_ID)
        if not config:
            return frozenset()
        preferences = getattr(config, "model_preferences", None)
        return bedrock_discovered_model_ids_from_preferences(preferences)

    async def discover_tenant_bedrock_models(
        self,
        tenant_id: str,
        *,
        refresh: bool = False,
    ) -> list[BedrockDiscoveredModel]:
        credentials = await self._get_tenant_bedrock_credentials(tenant_id)
        if not credentials:
            raise ValueError("Stored Bedrock credentials are required for model discovery.")
        return await self._bedrock_discovery.discover_cached(tenant_id, credentials, refresh=refresh)

    async def discover_bedrock_models_from_payload(
        self,
        credentials: BedrockCredentialPayload,
    ) -> list[BedrockDiscoveredModel]:
        return await self._bedrock_discovery.discover_from_payload(credentials)

    async def resolve_litellm_credentials(self, tenant_id: str | None, model: str) -> ResolvedLiteLLMCredentials:
        """Resolve provider credentials as LiteLLM request parameters."""
        if not tenant_id:
            return ResolvedLiteLLMCredentials()

        provider = get_model_provider(model)
        if provider != BEDROCK_PROVIDER_ID:
            api_key = await self.resolve_api_key(tenant_id, model)
            if provider == OPENROUTER_PROVIDER_ID:
                return ResolvedLiteLLMCredentials(openrouter_litellm_params(api_key))
            return ResolvedLiteLLMCredentials({"api_key": api_key} if api_key else {})

        uses_custom_keys = await self._tenant_uses_custom_keys(tenant_id)
        if uses_custom_keys:
            credentials = await self._get_tenant_bedrock_credentials(tenant_id)
            if not credentials:
                raise RuntimeError(
                    f"Tenant '{tenant_id}' is configured to use custom API keys but no Bedrock credentials were found. "
                    "Please configure Bedrock credentials in Settings → LLM Configuration."
                )
            return ResolvedLiteLLMCredentials(bedrock_litellm_params(credentials))

        params: dict[str, str] = {}
        try:
            default_key = await self.secrets_manager.get_api_key(BEDROCK_PROVIDER_ID)
        except ValueError:
            default_key = None
        if default_key:
            params["api_key"] = default_key
        region = (
            os.getenv("AWS_REGION_NAME", "").strip()
            or os.getenv("AWS_REGION", "").strip()
            or os.getenv("AWS_DEFAULT_REGION", "").strip()
        )
        if region:
            params["aws_region_name"] = region
        return ResolvedLiteLLMCredentials(params)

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

        Enables BYO mode when the saved configuration leaves the tenant with a complete BYO policy.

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
        normalized_allowed = self._validate_model_list(allowed_models, provider)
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

            if existing:
                # Update existing
                existing.encrypted_api_key = encrypted_key
                existing.key_source = "tenant"
                existing.model_preferences = model_preferences
                existing.allowed_models = normalized_allowed
                existing.key_last_four = key_last_four
                existing.key_fingerprint = key_fingerprint
                existing.updated_by_user_id = user_id
                existing.is_active = True
                existing.provider = provider
                logger.info(f"Updated LLM config for {tenant_id}/{provider}")
            else:
                # Create new
                existing = LLMConfigurationModel(
                    uuid=str(uuid.uuid4()),
                    provider=provider,
                    encrypted_api_key=encrypted_key,
                    key_source="tenant",
                    model_preferences=model_preferences,
                    allowed_models=normalized_allowed,
                    key_last_four=key_last_four,
                    key_fingerprint=key_fingerprint,
                    is_active=True,
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
                session.add(existing)
                logger.info(f"Created new LLM config for {tenant_id}/{provider}")

            # If the resulting policy is usable, enable BYO mode atomically with
            # the key update. Existing BYO tenants fail fast if this edit would
            # remove required chat or embedding coverage.
            await self._apply_byo_mode_if_policy_ready_in_session(
                tenant_id,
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
                existing.encrypted_api_key = encrypted_key
                existing.key_source = "tenant"
                existing.model_preferences = model_preferences
                existing.allowed_models = normalized_allowed
                existing.key_last_four = key_last_four
                existing.key_fingerprint = key_fingerprint
                existing.updated_by_user_id = user_id
                existing.is_active = True
                existing.provider = provider
                await self._apply_byo_mode_if_policy_ready_in_session(
                    tenant_id,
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
        normalized_allowed = self._validate_model_list(
            allowed_models,
            BEDROCK_PROVIDER_ID,
            additional_supported_model_ids=discovered_model_ids,
        )
        encrypted_key = self._get_encryption().encrypt(encode_bedrock_payload(payload))
        key_last_four, key_fingerprint = bedrock_secret_metadata(payload)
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

            if existing:
                existing.encrypted_api_key = encrypted_key
                existing.key_source = "tenant"
                existing.model_preferences = stored_preferences
                existing.allowed_models = normalized_allowed
                existing.key_last_four = key_last_four
                existing.key_fingerprint = key_fingerprint
                existing.updated_by_user_id = user_id
                existing.is_active = True
                existing.provider = BEDROCK_PROVIDER_ID
                logger.info(f"Updated Bedrock LLM config for {tenant_id}")
            else:
                existing = LLMConfigurationModel(
                    uuid=str(uuid.uuid4()),
                    provider=BEDROCK_PROVIDER_ID,
                    encrypted_api_key=encrypted_key,
                    key_source="tenant",
                    model_preferences=stored_preferences,
                    allowed_models=normalized_allowed,
                    key_last_four=key_last_four,
                    key_fingerprint=key_fingerprint,
                    is_active=True,
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
                session.add(existing)
                logger.info(f"Created Bedrock LLM config for {tenant_id}")

            await self._apply_byo_mode_if_policy_ready_in_session(
                tenant_id,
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
            else:
                normalized_allowed = (
                    self._validate_model_list(allowed_models, normalized_provider)
                    if allowed_models is not None
                    else None
                )

            config.model_preferences = model_preferences
            if normalized_allowed is not None:
                config.allowed_models = normalized_allowed
            config.updated_by_user_id = user_id
            await self._apply_byo_mode_if_policy_ready_in_session(
                tenant_id,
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
                        self._build_model_policy_from_configs("byo", remaining_configs),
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


async def resolve_tenant_api_key(tenant_id: str | None, model: str) -> str | None:
    """Resolve the tenant-specific API key for a model, if applicable.

    Returns None when no tenant-specific key applies (no tenant_id,
    non-BYOK tenant, or unsupported provider).  Raises RuntimeError
    when a BYOK tenant is missing a required provider key.
    """
    if not tenant_id:
        return None
    return await get_tenant_llm_service().resolve_api_key(tenant_id, model)


async def resolve_tenant_litellm_credentials(tenant_id: str | None, model: str) -> ResolvedLiteLLMCredentials:
    """Resolve tenant/provider credentials as LiteLLM request kwargs."""
    return await get_tenant_llm_service().resolve_litellm_credentials(tenant_id, model)


async def resolve_tenant_model(
    tenant_id: str | None,
    model: str,
    *,
    allow_fallback: bool = True,
    require_vision: bool = False,
    require_tools: bool = False,
    require_json_schema: bool = False,
    effective_policy: TenantModelPolicy | None = None,
) -> ResolvedTenantModel:
    """Resolve the effective model under tenant BYO policy."""
    return await get_tenant_llm_service().resolve_model(
        tenant_id,
        model,
        allow_fallback=allow_fallback,
        require_vision=require_vision,
        require_tools=require_tools,
        require_json_schema=require_json_schema,
        effective_policy=effective_policy,
    )


def _reflection_model_input_cost(model: str) -> float:
    """Per-1k input-token price used to rank reflection judge candidates.

    Missing pricing sorts last so an unpriced model is never chosen as the
    cheapest judge over a priced one.
    """
    spec = get_model_spec(model)
    if spec is None or not spec.cost_per_1k_tokens:
        return float("inf")
    input_rate = spec.cost_per_1k_tokens.get("input")
    return input_rate if input_rate is not None else float("inf")


def _validate_reflection_model(model: object) -> str | None:
    """Validate an optional reflection model against the exact catalog contract."""
    if model is None:
        return None
    normalized = normalize_supported_model_id(model, field_name="reflection model", allow_none=False)
    return validate_json_schema_model_id(normalized)


async def resolve_reflection_model(
    tenant_id: str | None,
    agent_reflection_model: str | None,
) -> str:
    """Resolve the effective reflection judge model for a tenant.

    Resolution chain (highest priority first), skipping any candidate that is
    not enabled in the tenant AND strict-JSON-schema capable:

    1. the agent's persisted ``reflection_model``,
    2. the tenant house default (``tenant_config.default_reflection_model``),
    3. the platform default (:data:`DEFAULT_REFLECTION_LLM_MODEL`),
    4. otherwise the cheapest enabled schema-capable chat model in the tenant
       (ties broken by display sort).

    Every resolved model is guaranteed enabled + schema-capable, so a tenant
    that disables its configured judge can never fall through to a disabled,
    verdict-incapable, or arbitrarily expensive model. Raises
    :class:`TenantModelPolicyError` when no enabled schema-capable chat model
    exists — the reflection tool then publishes the draft under its fail-open
    policy, unchanged.
    """
    if not tenant_id:
        preferred = agent_reflection_model or DEFAULT_REFLECTION_LLM_MODEL
        if not supports_json_schema_response_format(preferred):
            raise TenantModelPolicyError(
                f"Reflection judge model '{preferred}' does not support strict JSON-schema responses."
            )
        return preferred

    policy = await get_tenant_llm_service().get_model_policy(tenant_id)
    return resolve_reflection_model_from_policy(policy, agent_reflection_model, tenant_id=tenant_id)


def resolve_reflection_model_from_policy(
    policy: TenantModelPolicy,
    agent_reflection_model: str | None,
    *,
    tenant_id: str | None = None,
) -> str:
    """Resolve the effective reflection judge model from an already-loaded policy.

    Shares the tenant resolution chain with :func:`resolve_reflection_model` so
    callers holding a policy (e.g. the config endpoint building its effective
    default) never re-fetch it or drift from the runtime resolver.
    """
    for candidate in (agent_reflection_model, policy.default_reflection_model, DEFAULT_REFLECTION_LLM_MODEL):
        if candidate and policy.is_model_enabled(candidate) and supports_json_schema_response_format(candidate):
            return candidate

    schema_capable_chat_models = [
        model
        for model in policy.enabled_models
        if get_model_category(model) == "chat"
        and policy.is_model_enabled(model)
        and supports_json_schema_response_format(model)
    ]
    if not schema_capable_chat_models:
        raise TenantModelPolicyError(
            f"Tenant '{tenant_id}' has no enabled JSON-schema-capable chat model for reflection."
        )
    return min(
        schema_capable_chat_models,
        key=lambda model: (_reflection_model_input_cost(model), model_display_sort_key(model)),
    )
