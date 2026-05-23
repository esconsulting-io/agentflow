"""Tenant-aware LLM configuration and API key management"""

from collections import OrderedDict
import contextlib
from dataclasses import dataclass
from functools import cache
import hashlib
import os
import time
from typing import Any, Literal, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError

from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_AUTOCOMPLETE_LLM_MODEL,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_ENRICHMENT_LLM_MODEL,
    DEFAULT_PLANNING_LLM_CONFIG,
    DEFAULT_QUERY_PROCESSOR_LLM_MODEL,
    DEFAULT_RECOMMENDER_LLM_MODEL,
    DEFAULT_REFLECTION_LLM_CONFIG,
    DEFAULT_RERANKER_MODEL,
    DEFAULT_TITLE_LLM_MODEL,
    DEFAULT_TOOL_LLM_MODEL,
    DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
)
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import LLMConfigurationModel
from framework.llm.model_registry import (
    get_model_provider,
    get_supported_model_ids,
    supports_vision,
)
from framework.logging.enhanced_logger import get_logger
from framework.services.secrets_manager import SecretsManagerService
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.encryption import get_encryption_service

logger = get_logger()

_CUSTOM_KEYS_CACHE_TTL = 60  # seconds
_KEY_CACHE_TTL = 30  # seconds — short TTL for decrypted API keys (security-sensitive)
_CUSTOM_KEYS_CACHE_MAX = 500
_KEY_CACHE_MAX = 1000
_POLICY_CACHE_TTL = 30
_POLICY_CACHE_MAX = 500
_TENANT_CONFIG_SINGLETON_ID = "00000000-0000-0000-0000-000000000001"
LLM_KEY_MODES = {"platform", "byo"}
SUPPORTED_PROVIDER_IDS = frozenset({"openai", "anthropic", "google", "xai"})
PROVIDER_LOCKED_USE_CASES = frozenset({"embedding", "rerank"})
EXTRA_BYO_MODELS_BY_PROVIDER: dict[str, frozenset[str]] = {
    "openai": frozenset(
        model
        for model in (
            DEFAULT_EMBEDDING_MODEL,
            "openai/text-embedding-3-large",
            "openai/text-embedding-ada-002",
        )
        if model
    ),
}
BYOModelCategory = Literal["chat", "embedding", "rerank"]
DEFAULT_MODELS_BY_USE_CASE: dict[str, str] = {
    "chat": DEFAULT_AGENT_LLM_MODEL,
    "agent": DEFAULT_AGENT_LLM_MODEL,
    "raw_llm": DEFAULT_AGENT_LLM_MODEL,
    "batch": DEFAULT_AGENT_LLM_MODEL,
    "label": DEFAULT_AGENT_LLM_MODEL,
    "extract": DEFAULT_AGENT_LLM_MODEL,
    "summarize": DEFAULT_AGENT_LLM_MODEL,
    "conversation_summary": DEFAULT_AGENT_LLM_MODEL,
    "code_generation": DEFAULT_AGENT_LLM_MODEL,
    "tool": DEFAULT_TOOL_LLM_MODEL,
    "sub_agent": DEFAULT_TOOL_LLM_MODEL,
    "title": DEFAULT_TITLE_LLM_MODEL,
    "recommendation": DEFAULT_RECOMMENDER_LLM_MODEL,
    "autocomplete": DEFAULT_AUTOCOMPLETE_LLM_MODEL,
    "enrichment": DEFAULT_ENRICHMENT_LLM_MODEL,
    "follow_up_questions": DEFAULT_ENRICHMENT_LLM_MODEL,
    "query_processing": DEFAULT_QUERY_PROCESSOR_LLM_MODEL,
    "query_rewrite": DEFAULT_AGENT_LLM_MODEL,
    "planning": str(DEFAULT_PLANNING_LLM_CONFIG["model"]),
    "reflection": str(DEFAULT_REFLECTION_LLM_CONFIG["model"]),
    "research_planning": str(DEFAULT_PLANNING_LLM_CONFIG["model"]),
    "research_reflection": str(DEFAULT_REFLECTION_LLM_CONFIG["model"]),
    "research_synthesis": DEFAULT_AGENT_LLM_MODEL,
    "status": DEFAULT_TOOL_LLM_MODEL,
    "transcript_summary": DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
    "summarize_transcript": DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
    "embedding": DEFAULT_EMBEDDING_MODEL,
    "rerank": DEFAULT_RERANKER_MODEL or "",
    "vision": DEFAULT_AGENT_LLM_MODEL,
}


def byo_model_category(model_id: str) -> BYOModelCategory:
    normalized = model_id.split("/", 1)[-1].lower()
    if "embedding" in normalized:
        return "embedding"
    if "rerank" in normalized:
        return "rerank"
    return "chat"


def is_byo_embedding_model(model_id: str) -> bool:
    return byo_model_category(model_id) == "embedding"


def is_byo_chat_model(model_id: str) -> bool:
    return byo_model_category(model_id) == "chat"


def byo_model_matches_use_case(model_id: str, use_case: str) -> bool:
    if use_case == "embedding":
        return is_byo_embedding_model(model_id)
    if use_case == "rerank":
        return byo_model_category(model_id) == "rerank"
    return is_byo_chat_model(model_id)


@dataclass(frozen=True)
class TenantModelPolicy:
    mode: Literal["platform", "byo"]
    configured_providers: frozenset[str]
    allowed_models: frozenset[str]
    default_models: dict[str, str]

    @property
    def uses_byo(self) -> bool:
        return self.mode == "byo"


@dataclass(frozen=True)
class ResolvedTenantModel:
    model: str
    policy: TenantModelPolicy
    was_remapped: bool = False


class TenantModelPolicyError(RuntimeError):
    """Raised when a tenant BYO model policy blocks an LLM call."""


def get_supported_byo_model_ids(provider: str | None = None) -> list[str]:
    """Return model ids admins may include in a BYO model policy."""
    model_ids = set(get_supported_model_ids())
    for extra_models in EXTRA_BYO_MODELS_BY_PROVIDER.values():
        model_ids.update(extra_models)
    if provider:
        normalized = provider.strip().lower()
        model_ids = {model for model in model_ids if TenantLLMService._model_matches_provider(model, normalized)}
    return sorted(model_ids)


def _emit_cache_metric(cache_name: str, *, hit: bool) -> None:
    """Emit a hit/miss counter for a TenantLLMService internal cache layer.

    Fire-and-forget: any DataDog client failure is swallowed so tenant key
    resolution never fails due to observability plumbing. Used by the
    ``_custom_keys_cache`` and ``_key_cache`` read paths to give us
    per-layer hit-rate data in production, confirming the short TTLs
    (60s / 30s) are still earning their keep on agent chat traffic.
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


class TenantLLMService:
    """Manages tenant-specific LLM configurations and API keys"""

    def __init__(self):
        self.secrets_manager = SecretsManagerService()
        self._encryption = None
        self._custom_keys_cache: OrderedDict[str, tuple[bool, float]] = OrderedDict()
        self._key_cache: OrderedDict[tuple[str, str], tuple[str | None, float]] = OrderedDict()
        self._policy_cache: OrderedDict[str, tuple[TenantModelPolicy, float]] = OrderedDict()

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
        if normalized not in SUPPORTED_PROVIDER_IDS:
            raise ValueError(f"Unsupported LLM provider: {provider!r}")
        return normalized

    @staticmethod
    def _model_matches_provider(model: str, provider: str) -> bool:
        return "/" in model and get_model_provider(model, default="") == provider

    @staticmethod
    def _validate_model_list(models: list[str] | None, provider: str) -> list[str]:
        if models is None:
            return []
        supported = set(get_supported_byo_model_ids(provider))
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
            validated.append(model)
        return validated

    @staticmethod
    def _validate_default_models(default_models: dict[str, str] | None, allowed_models: set[str]) -> dict[str, str]:
        if not default_models:
            return {}
        validated: dict[str, str] = {}
        for raw_use_case, raw_model in default_models.items():
            if not isinstance(raw_use_case, str):
                raise ValueError("Default model use cases must be strings.")
            if not isinstance(raw_model, str):
                raise ValueError("Default model ids must be strings.")
            use_case = raw_use_case
            model = raw_model
            if not use_case:
                raise ValueError("Default model use case cannot be empty.")
            if not model:
                raise ValueError("Default model id cannot be empty.")
            if use_case != use_case.strip():
                raise ValueError("Default model use case cannot include leading or trailing whitespace.")
            if model != model.strip():
                raise ValueError("Default model id cannot include leading or trailing whitespace.")
            if use_case != use_case.lower():
                raise ValueError("Default model use case must be lowercase.")
            if use_case not in DEFAULT_MODELS_BY_USE_CASE:
                raise ValueError(f"Unsupported default model use case: {use_case!r}")
            if model not in allowed_models:
                raise ValueError(f"Default model {model!r} for {use_case!r} must also be in allowed_models")
            if not byo_model_matches_use_case(model, use_case):
                raise ValueError(f"Default model {model!r} is not valid for use case {use_case!r}")
            if use_case in PROVIDER_LOCKED_USE_CASES:
                expected_provider = get_model_provider(DEFAULT_MODELS_BY_USE_CASE.get(use_case, ""), default="")
                actual_provider = get_model_provider(model, default="")
                if expected_provider and actual_provider != expected_provider:
                    raise ValueError(
                        f"Default model {model!r} for provider-locked use case {use_case!r} "
                        f"must use provider {expected_provider!r}"
                    )
            validated[use_case] = model
        return validated

    @staticmethod
    def _key_metadata(api_key: str) -> tuple[str, str]:
        stripped = api_key.strip()
        return stripped[-4:] if len(stripped) >= 4 else stripped, hashlib.sha256(stripped.encode()).hexdigest()

    def _invalidate_tenant_policy_cache(self, tenant_id: str) -> None:
        self._custom_keys_cache.pop(tenant_id, None)
        self._policy_cache.pop(tenant_id, None)
        stale_keys = [cache_key for cache_key in self._key_cache if cache_key[0] == tenant_id]
        for cache_key in stale_keys:
            del self._key_cache[cache_key]

    def _cache_custom_keys_result(self, tenant_id: str, uses_custom_keys: bool) -> bool:
        if len(self._custom_keys_cache) >= _CUSTOM_KEYS_CACHE_MAX:
            self._custom_keys_cache.popitem(last=False)
        self._custom_keys_cache[tenant_id] = (uses_custom_keys, time.monotonic() + _CUSTOM_KEYS_CACHE_TTL)
        return uses_custom_keys

    def _build_model_policy_from_configs(
        self, mode: Literal["platform", "byo"], configs: list[LLMConfigurationModel]
    ) -> TenantModelPolicy:
        configured_providers: set[str] = set()
        allowed_models: set[str] = set()
        default_models: dict[str, str] = {}
        for config in configs:
            if str(getattr(config, "key_source", "")) != "tenant":
                continue
            encrypted_api_key = cast(Any, config).encrypted_api_key
            if not encrypted_api_key:
                continue
            raw_provider = str(config.provider).strip().lower()
            if raw_provider not in SUPPORTED_PROVIDER_IDS:
                continue
            provider = self._normalize_provider(raw_provider)
            configured_providers.add(provider)

            explicit_allowed = config.allowed_models
            explicit_defaults = config.default_models
            if explicit_allowed is None:
                explicit_allowed = []
            if explicit_defaults is None:
                explicit_defaults = {}
            if not isinstance(explicit_allowed, list):
                raise ValueError(f"allowed_models for provider {provider!r} must be a list.")
            if not isinstance(explicit_defaults, dict):
                raise ValueError(f"default_models for provider {provider!r} must be a mapping.")

            provider_allowed = self._validate_model_list(
                explicit_allowed,
                provider,
            )
            allowed_models.update(provider_allowed)
            default_models.update(
                self._validate_default_models(
                    explicit_defaults,
                    set(provider_allowed),
                )
            )

        if mode == "byo":
            sorted_allowed_models = sorted(allowed_models)
            for use_case, platform_default in DEFAULT_MODELS_BY_USE_CASE.items():
                if not platform_default or use_case in default_models:
                    continue
                provider = get_model_provider(platform_default, default="")
                candidate = next(
                    (
                        model
                        for model in sorted_allowed_models
                        if get_model_provider(model, default="") == provider
                        and byo_model_matches_use_case(model, use_case)
                    ),
                    None,
                )
                if candidate:
                    default_models[use_case] = candidate
                elif use_case not in PROVIDER_LOCKED_USE_CASES:
                    fallback = next((model for model in sorted_allowed_models if is_byo_chat_model(model)), None)
                    if fallback:
                        default_models[use_case] = fallback

        return TenantModelPolicy(
            mode=mode,
            configured_providers=frozenset(configured_providers),
            allowed_models=frozenset(allowed_models),
            default_models=default_models,
        )

    def _validate_byo_policy_ready(self, policy: TenantModelPolicy) -> None:
        if not policy.configured_providers:
            raise ValueError("Save at least one tenant LLM provider key before enabling BYO mode.")

        if not any(is_byo_chat_model(model) for model in policy.allowed_models):
            raise ValueError("BYO mode requires at least one chat model in the tenant model allowlist.")

        embedding_default = DEFAULT_MODELS_BY_USE_CASE.get("embedding")
        if embedding_default:
            embedding_provider = get_model_provider(embedding_default, default="")
            has_embedding_model = any(
                get_model_provider(model, default="") == embedding_provider and is_byo_embedding_model(model)
                for model in policy.allowed_models
            )
            if not has_embedding_model:
                raise ValueError(
                    "BYO mode requires at least one OpenAI embedding model so knowledge base ingestion and search "
                    "continue to work."
                )

    async def _validate_byo_policy_ready_for_tenant(self, tenant_id: str) -> None:
        configs = await self.get_tenant_configurations(tenant_id)
        self._validate_byo_policy_ready(self._build_model_policy_from_configs("byo", configs))

    async def _apply_byo_mode_if_policy_ready_in_session(
        self,
        tenant_id: str,
        session,
        *,
        current_mode: Literal["platform", "byo"],
    ) -> None:
        await session.flush()
        result = await session.execute(
            sa.select(LLMConfigurationModel).where(
                sa.and_(
                    LLMConfigurationModel.is_active,
                    LLMConfigurationModel.deleted_at.is_(None),
                )
            )
        )
        policy = self._build_model_policy_from_configs("byo", list(result.scalars().all()))
        try:
            self._validate_byo_policy_ready(policy)
        except ValueError:
            if current_mode == "byo":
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
            try:
                result = await session.execute(
                    sa.text("SELECT llm_key_mode FROM tenant_config WHERE id = CAST(:id AS UUID)"),
                    {"id": _TENANT_CONFIG_SINGLETON_ID},
                )
                mode = result.scalar_one_or_none()
            except ProgrammingError as exc:
                if "llm_key_mode" in str(exc) or "tenant_config" in str(exc):
                    return "byo" if await self._tenant_has_active_keys_uncached(tenant_id) else "platform"
                raise
        return "byo" if mode == "byo" else "platform"

    async def set_llm_key_mode(
        self, tenant_id: str, mode: Literal["platform", "byo"], *, updated_by: str
    ) -> Literal["platform", "byo"]:
        if mode not in LLM_KEY_MODES:
            raise ValueError("llm key mode must be 'platform' or 'byo'")
        if mode == "byo":
            await self._validate_byo_policy_ready_for_tenant(tenant_id)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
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
        self._invalidate_tenant_policy_cache(tenant_id)
        return mode

    async def get_api_key(self, tenant_id: str, provider: str) -> str | None:
        """
        Get API key for tenant and provider.

        Behavior depends on tenant's opt-in status:
        - If tenant uses custom keys: ONLY return tenant key (never fallback to platform-default)
        - If tenant uses platform-default keys: ONLY return platform-default key (never check database)

        Args:
            tenant_id: Tenant identifier
            provider: LLM provider (openai, anthropic, google, xai)

        Returns:
            API key string or None
        """
        provider = provider.strip().lower()
        # Check if tenant has opted in to use custom API keys
        uses_custom_keys = await self._tenant_uses_custom_keys(tenant_id)

        if provider not in SUPPORTED_PROVIDER_IDS:
            if uses_custom_keys:
                logger.error(
                    f"Tenant {tenant_id} is configured for BYO LLMs but provider {provider!r} is not supported "
                    "for encrypted tenant key storage."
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
        """
        Check if tenant has opted in to use custom API keys.
        Results are cached for _CUSTOM_KEYS_CACHE_TTL seconds per tenant.
        """
        cached = self._custom_keys_cache.get(tenant_id)
        if cached is not None:
            result, expiry = cached
            if time.monotonic() < expiry:
                self._custom_keys_cache.move_to_end(tenant_id)
                _emit_cache_metric("custom_keys", hit=True)
                return result
            del self._custom_keys_cache[tenant_id]

        _emit_cache_metric("custom_keys", hit=False)
        try:
            uses_custom_keys = await self.get_llm_key_mode(tenant_id) == "byo"
            return self._cache_custom_keys_result(tenant_id, uses_custom_keys)
        except (ValueError, TypeError, RuntimeError, TimeoutError, OSError) as e:
            logger.warning(
                f"Error checking tenant LLM key mode for {tenant_id}: {e}. Falling back to active-key probe."
            )

        try:
            return self._cache_custom_keys_result(tenant_id, await self._tenant_has_active_keys_uncached(tenant_id))
        except (ValueError, TypeError, RuntimeError, TimeoutError, OSError) as e:
            logger.warning(f"Error checking tenant custom keys for {tenant_id}: {e}. Defaulting to platform keys.")
            return False

    async def _tenant_has_active_keys_uncached(self, tenant_id: str) -> bool:
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(LLMConfigurationModel.id)
                        .where(
                            sa.and_(
                                sa.func.lower(LLMConfigurationModel.provider).in_(sorted(SUPPORTED_PROVIDER_IDS)),
                                LLMConfigurationModel.key_source == "tenant",
                                LLMConfigurationModel.is_active,
                                LLMConfigurationModel.encrypted_api_key.isnot(None),
                                LLMConfigurationModel.deleted_at.is_(None),
                            )
                        )
                        .limit(1)
                    )
                    return result.scalar_one_or_none() is not None
            except ProgrammingError as exc:
                if "does not exist" in str(exc):
                    return False
                raise

    async def get_model_policy(self, tenant_id: str) -> TenantModelPolicy:
        """Return tenant model policy with BYO allowlists/default mappings."""
        cached = self._policy_cache.get(tenant_id)
        if cached is not None:
            policy, expiry = cached
            if time.monotonic() < expiry:
                self._policy_cache.move_to_end(tenant_id)
                return policy
            del self._policy_cache[tenant_id]

        mode = await self.get_llm_key_mode(tenant_id)
        configs = await self.get_tenant_configurations(tenant_id)
        policy = self._build_model_policy_from_configs(mode, configs)
        if len(self._policy_cache) >= _POLICY_CACHE_MAX:
            self._policy_cache.popitem(last=False)
        self._policy_cache[tenant_id] = (policy, time.monotonic() + _POLICY_CACHE_TTL)
        return policy

    async def resolve_model(
        self,
        tenant_id: str | None,
        model: str,
        *,
        use_case: str = "chat",
        allow_fallback: bool = True,
        require_vision: bool = False,
    ) -> ResolvedTenantModel:
        """Resolve the effective model under the tenant's model policy."""
        requested = model.strip()
        if not tenant_id:
            return ResolvedTenantModel(
                model=requested, policy=TenantModelPolicy("platform", frozenset(), frozenset(), {})
            )

        policy = await self.get_model_policy(tenant_id)
        if not policy.uses_byo:
            return ResolvedTenantModel(model=requested, policy=policy)

        normalized_use_case = use_case.strip().lower() or "chat"
        if (
            requested in policy.allowed_models
            and byo_model_matches_use_case(requested, normalized_use_case)
            and (not require_vision or supports_vision(requested))
        ):
            return ResolvedTenantModel(model=requested, policy=policy)

        if not allow_fallback:
            raise TenantModelPolicyError(
                f"Model '{requested}' is not allowed for use case '{normalized_use_case}' in tenant '{tenant_id}'. "
                "Choose a model from the tenant BYO LLM policy."
            )

        candidates: list[str] = []
        default_model = policy.default_models.get(normalized_use_case)
        if normalized_use_case not in PROVIDER_LOCKED_USE_CASES:
            default_model = default_model or policy.default_models.get("chat")
        if default_model and byo_model_matches_use_case(default_model, normalized_use_case):
            candidates.append(default_model)
        if normalized_use_case in PROVIDER_LOCKED_USE_CASES:
            requested_provider = get_model_provider(requested, default="")
            candidates.extend(
                model
                for model in sorted(policy.allowed_models)
                if get_model_provider(model, default="") == requested_provider
                and byo_model_matches_use_case(model, normalized_use_case)
            )
        else:
            candidates.extend(model for model in sorted(policy.allowed_models) if is_byo_chat_model(model))

        for candidate in candidates:
            if candidate in policy.allowed_models and (not require_vision or supports_vision(candidate)):
                logger.info(
                    f"Remapped BYO tenant model for tenant={tenant_id} use_case={normalized_use_case} "
                    f"requested={requested} effective={candidate}"
                )
                return ResolvedTenantModel(model=candidate, policy=policy, was_remapped=candidate != requested)

        capability_hint = " with vision support" if require_vision else ""
        raise TenantModelPolicyError(
            f"Tenant '{tenant_id}' is configured for BYO LLMs but has no allowed model{capability_hint} "
            f"for use case '{normalized_use_case}'."
        )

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

                    if not config or not config.encrypted_api_key:
                        return None

                    # Decrypt the API key. BYO tenants fail closed in resolve_api_key
                    # when this returns None.
                    try:
                        return self._get_encryption().decrypt(config.encrypted_api_key)
                    except ValueError as e:
                        logger.warning(
                            f"Cannot decrypt tenant API key for {tenant_id}/{provider}: {e}. "
                            "Tenant BYO key cannot be used."
                        )
                        return None
                    except (TypeError, RuntimeError) as e:
                        # Other decryption errors - log and fall back
                        logger.error(f"Failed to decrypt API key for {tenant_id}/{provider}: {e}")
                        return None
            except ProgrammingError as e:
                if "does not exist" in str(e) or "llm_configurations" in str(e).lower():
                    logger.debug(
                        f"llm_configurations table not found (migration may not be run). "
                        f"No tenant key available for {tenant_id}/{provider}."
                    )
                    return None
                # Re-raise other database errors
                raise

    async def save_tenant_key(
        self,
        tenant_id: str,
        provider: str,
        api_key: str,
        user_id: str,
        model_preferences: dict | None = None,
        allowed_models: list[str] | None = None,
        default_models: dict[str, str] | None = None,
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
        allowed_for_defaults = set(normalized_allowed)
        normalized_defaults = self._validate_default_models(default_models, allowed_for_defaults)
        normalized_api_key = api_key.strip()
        if not normalized_api_key:
            raise ValueError("API key cannot be empty.")
        encrypted_key = self._get_encryption().encrypt(normalized_api_key)
        key_last_four, key_fingerprint = self._key_metadata(normalized_api_key)
        current_mode = await self.get_llm_key_mode(tenant_id)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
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
                existing.default_models = normalized_defaults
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
                    default_models=normalized_defaults,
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
            await self._apply_byo_mode_if_policy_ready_in_session(tenant_id, session, current_mode=current_mode)

            await session.commit()
            await session.refresh(existing)
            self._invalidate_tenant_policy_cache(tenant_id)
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
        default_models: dict[str, str] | None = None,
    ) -> LLMConfigurationModel:
        """Update model preferences for an existing tenant LLM configuration."""
        normalized_provider = self._normalize_provider(provider)
        current_mode = await self.get_llm_key_mode(tenant_id)
        normalized_allowed = (
            self._validate_model_list(allowed_models, normalized_provider) if allowed_models is not None else None
        )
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

            config.model_preferences = model_preferences
            if normalized_allowed is not None:
                config.allowed_models = normalized_allowed
            if default_models is not None:
                allowed_for_defaults = set(config.allowed_models or [])
                normalized_defaults = self._validate_default_models(default_models, allowed_for_defaults)
                config.default_models = normalized_defaults
            config.updated_by_user_id = user_id
            await self._apply_byo_mode_if_policy_ready_in_session(tenant_id, session, current_mode=current_mode)
            await session.commit()
            await session.refresh(config)
            self._invalidate_tenant_policy_cache(tenant_id)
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
                await self.get_llm_key_mode(tenant_id) == "byo"
                and raw_provider in SUPPORTED_PROVIDER_IDS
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
                self._validate_byo_policy_ready(self._build_model_policy_from_configs("byo", remaining_configs))

            # Soft delete
            config.deleted_at = utc_now_naive()
            config.encrypted_api_key = None
            config.key_last_four = None
            config.key_fingerprint = None
            config.updated_by_user_id = user_id
            await session.commit()
            self._invalidate_tenant_policy_cache(tenant_id)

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


async def resolve_tenant_model(
    tenant_id: str | None,
    model: str,
    *,
    use_case: str = "chat",
    allow_fallback: bool = True,
    require_vision: bool = False,
) -> ResolvedTenantModel:
    """Resolve the effective model under tenant BYO policy."""
    return await get_tenant_llm_service().resolve_model(
        tenant_id,
        model,
        use_case=use_case,
        allow_fallback=allow_fallback,
        require_vision=require_vision,
    )
