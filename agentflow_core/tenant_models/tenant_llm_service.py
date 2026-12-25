"""Tenant-aware LLM configuration and API key management"""

import asyncio
from collections.abc import Mapping, Sequence
from functools import cache
import json
import time
from typing import Any, Literal, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, MultipleResultsFound, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.billing.provider_billing_identity import (
    ProviderBillingIdentity,
    byo_billing_identity,
    platform_billing_identity,
)
from agentflow_core.config import environment as envvars
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.credential_binding import secret_associated_data
from agentflow_core.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate
from agentflow_core.database.connection import (
    require_matching_tenant_identity,
)
from agentflow_core.database.migration_models import LLMConfigurationModel
from agentflow_core.execution.scoped_runtime import merge_runtime_effective_model_policy
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.index_state import mark_active_knowledge_bases_need_reindex
from agentflow_core.llm import tenant_resolution
from agentflow_core.llm.billing.provider_rate_cards import (
    ProviderPricingAuthorization,
)
from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.memory_config import MemoryConfig
from agentflow_core.llm.model_registry import (
    get_decision_model_ids,
    get_image_generation_model_ids,
    get_model_category,
    get_model_provider,
    get_model_spec,
    get_supported_embedding_model_ids,
    get_supported_model_ids,
    is_agentflow_model_catalog_id,
    sort_model_ids_for_display,
    temperature_range_error,
    validate_decision_model_id,
    validate_image_generation_model_id,
)
from agentflow_core.llm.operation_catalog import SUPPORTED_RERANK_MODEL_IDS
from agentflow_core.llm.provider_model_access import (
    ProviderModelAccess,
    provider_entitlement_reason,
    remember_target_model_access,
)
from agentflow_core.llm.providers.bedrock_access import (
    BEDROCK_AUTH_MODE_API_KEY,
    BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
    BEDROCK_MODEL_DISCOVERY_DEADLINE_SECONDS,
    BEDROCK_PROVIDER_ID,
    BedrockCredentialPayload,
    BedrockDiscoveredModel,
    BedrockModelDiscoveryError,
    bedrock_auth_mode_from_preferences,
    bedrock_discovered_model_id_set,
    bedrock_discovered_model_ids_from_preferences,
    bedrock_litellm_params,
    bedrock_model_preferences,
    bedrock_region_from_preferences,
    encode_bedrock_payload,
    validate_bedrock_auth_mode,
    validate_bedrock_region,
    validate_bedrock_secret_value,
)
from agentflow_core.llm.providers.bedrock_identity import (
    resolve_platform_bedrock_identity,
)
from agentflow_core.llm.reasoning import agent_turn_reasoning
from agentflow_core.llm.tenant_default_models import (
    _TENANT_CONFIG_SINGLETON_ID,
    TenantProviderConfigurationSnapshot,
    set_credentialed_default,
)
from agentflow_core.llm.tenant_llm_types import (
    OpenRouterLiteLLMParams,
    ResolvedAgentLlmConfig,
    ResolvedLiteLLMCredentials,
)
from agentflow_core.llm.tenant_model_policy import NoChatModelError, TenantModelPolicy, TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel, chat_model_waterfall
from agentflow_core.llm.tenant_resolver import tenant_resolver_factory
from agentflow_core.memory.reembed_queue import enqueue_memory_reembed_in_session
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.provider_catalog.provider_ids import OPENROUTER_PROVIDER_ID
from agentflow_core.tenant_models.model_settings import (
    _POLICY_CAPABILITY_NAMES,
    TenantModelSettings,
    is_supported_provider_id,
    resolve_effective_platform_bedrock_region,
    resolve_model_access_availability,
)
from agentflow_core.utils.datetime_utils import utc_now_aware

logger = get_logger()

_KEY_CACHE_TTL = 30  # seconds — short TTL for decrypted API keys (security-sensitive)
_KEY_CACHE_MAX = 1000


def _platform_bedrock_default_chain_components(region: str) -> dict[str, str]:
    """Resolve the AWS principal and frozen credential material that will pay Bedrock."""
    try:
        return resolve_platform_bedrock_identity(region)
    except Exception as exc:  # noqa: BLE001 - credential providers expose heterogeneous failures
        raise RuntimeError("Could not resolve the AWS payer identity for Bedrock dispatch") from exc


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


def openrouter_litellm_params(api_key: str | None = None) -> OpenRouterLiteLLMParams:
    """Return the narrow env-driven LiteLLM params for OpenRouter requests.

    Omit ``api_key`` entirely when absent so callers never hand LiteLLM a
    literal ``None`` key. Key resolution decides whether a missing key is
    allowed before runtime routing reaches this helper.
    """
    params: OpenRouterLiteLLMParams = {}
    if api_key:
        params["api_key"] = api_key

    base_url = envvars.OPENROUTER_API_BASE.get("").strip()
    if base_url:
        params["base_url"] = base_url

    extra_headers: dict[str, str] = {}
    site_url = envvars.OR_SITE_URL.get("").strip()
    if site_url:
        extra_headers["HTTP-Referer"] = site_url
    app_name = envvars.OR_APP_NAME.get("").strip()
    if app_name:
        extra_headers["X-OpenRouter-Title"] = app_name
    if extra_headers:
        params["extra_headers"] = extra_headers

    return params


def _emit_cache_metric(cache_name: str, *, hit: bool) -> None:
    """Record tenant key-cache outcomes without coupling resolution to DogStatsD."""
    outcome = "hit" if hit else "miss"
    safe_increment("tenant_llm.cache", tags=[f"cache:{cache_name}", f"outcome:{outcome}"])


class TenantLLMService(TenantModelSettings):
    """Manages tenant-specific LLM configurations and API keys"""

    async def get_pdf_vision_model(self, tenant_id: str) -> str:
        async with self._tenant_scope(tenant_id, None) as session:
            result = await session.execute(
                sa.text("SELECT pdf_vision_model FROM tenant_config WHERE id = CAST(:id AS UUID)"),
                {"id": _TENANT_CONFIG_SINGLETON_ID},
            )
            saved = result.scalar_one_or_none()
            return "auto" if saved is None else saved

    async def set_pdf_vision_model(self, tenant_id: str, model: str, updated_by: str) -> None:
        async with self._tenant_scope(tenant_id, None, write=True) as session:
            state = await self._lock_model_policy_state_in_session(session)
            if model not in {"native-only", "auto"}:
                policy = await self._get_model_policy_in_session(session, state)
                if not policy.is_model_enabled(model):
                    raise ValueError("PDF vision model is no longer enabled. Refresh and choose an available model.")
            await session.execute(
                sa.text("""UPDATE tenant_config SET pdf_vision_model = :model,
                    updated_by_user_id = :actor, updated_at = NOW() WHERE id = CAST(:id AS UUID)"""),
                {"id": _TENANT_CONFIG_SINGLETON_ID, "model": model, "actor": updated_by},
            )

    async def set_embedding_model_availability(
        self,
        tenant_id: str,
        *,
        enabled_embedding_models: list[str],
        updated_by: str,
        session: AsyncSession | None = None,
    ) -> None:
        enabled_model_ids = self._validate_enabled_embedding_model_ids(enabled_embedding_models)
        async with self._tenant_scope(tenant_id, session, write=True, invalidate=True) as session:
            policy_state = await self._lock_model_policy_state_in_session(session)

            model_id = enabled_model_ids[0]
            if get_model_provider(model_id) == BEDROCK_PROVIDER_ID:
                accessible_ids = await self.get_bedrock_accessible_model_ids(
                    tenant_id, model_ids=[model_id], credential_mode=policy_state.mode
                )
                access = ProviderModelAccess(accessible=model_id in accessible_ids)
            else:
                access_by_model = await tenant_resolution.resolve_provider_model_access(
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
                runtime_events.log_llm_tenant_key_provider_unsupported(logger, tenant_id, provider)
            return None

        if uses_custom_keys and provider == BEDROCK_PROVIDER_ID:
            credentials = await self._get_tenant_bedrock_credentials(tenant_id)
            if credentials and credentials.auth_mode == BEDROCK_AUTH_MODE_API_KEY:
                logger.debug(f"Using tenant custom Bedrock API key for {tenant_id}")
                return credentials.api_key
            if credentials and credentials.auth_mode == BEDROCK_AUTH_MODE_AWS_CREDENTIALS:
                logger.debug(f"Tenant {tenant_id} uses Bedrock AWS credentials; no API key to return")
                return None
            runtime_events.log_llm_tenant_key_bedrock_missing(logger, tenant_id)
            return None

        if uses_custom_keys:
            # Tenant opted in: ONLY use their custom key, never fallback
            tenant_key = await self._get_tenant_key(tenant_id, provider)
            if tenant_key:
                logger.debug(f"Using tenant custom key for {tenant_id}/{provider}")
                return tenant_key
            else:
                # Tenant opted in but key not found - this is an error condition
                runtime_events.log_llm_tenant_key_missing(logger, tenant_id, provider)
                return None
        default_key = await self._get_platform_api_key(provider)
        if default_key:
            logger.debug(f"Using default platform-default key for {tenant_id}/{provider}")
        else:
            logger.debug(f"No default platform-default API key available for provider {provider}")
        return default_key

    async def _tenant_uses_custom_keys(self, tenant_id: str) -> bool:
        """Read the current tenant LLM key mode."""
        return await self.get_llm_key_mode(tenant_id) == "byo"

    async def set_default_image_generation_model(
        self, tenant_id: str, model: str | None, *, updated_by: str, session: AsyncSession | None = None
    ) -> str | None:
        """Set the workspace default image model to an enabled, credentialed image model.

        ``None`` clears it; an image call without a model is then refused until an admin sets one.
        """
        normalized = validate_image_generation_model_id(model) if model is not None else None

        def require_enabled(policy: TenantModelPolicy, selected: str) -> None:
            if not policy.is_model_enabled(selected):
                raise ValueError(f"Model {selected!r} is not available in this tenant.")

        await set_credentialed_default(
            self,
            tenant_id,
            normalized,
            configs_in_platform_mode=True,
            require_enabled=require_enabled,
            missing_key_message=f"Configure credentials for image model {normalized!r} before selecting it.",
            column="default_image_generation_model",
            updated_by=updated_by,
            session=session,
        )
        return normalized

    async def set_default_decision_model(
        self, tenant_id: str, model: str | None, *, updated_by: str, session: AsyncSession | None = None
    ) -> str | None:
        """Set or clear the enabled, credentialed native decision default atomically with model policy."""
        if model is not None:
            validate_decision_model_id(model)

        def require_enabled(policy: TenantModelPolicy, selected: str) -> None:
            if not policy.is_model_enabled(selected):
                raise ValueError("The default decision model must be enabled and allowed")

        await set_credentialed_default(
            self,
            tenant_id,
            model,
            configs_in_platform_mode=False,
            require_enabled=require_enabled,
            missing_key_message="Configure OpenRouter credentials before selecting a decision default",
            column="default_decision_model",
            updated_by=updated_by,
            session=session,
        )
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
        raise NoChatModelError(
            tenant_resolution.no_model_message(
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

        access = await tenant_resolution.resolve_provider_model_access(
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
            principal = get_auth_principal()
        if model is None:
            if not tenant_id:
                raise TenantModelPolicyError("A model request needs an explicit model when no tenant is active.")
            policy = effective_policy if effective_policy is not None else await self.get_model_policy(tenant_id)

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
        required = (require_vision, require_tools, require_json_object, require_json_schema)
        if not tenant_id:
            policy = merge_runtime_effective_model_policy(
                TenantModelPolicy("platform", frozenset(), frozenset()),
                principal,
            )
            if policy.runtime_allowed_models is not None and requested not in policy.runtime_allowed_models:
                raise TenantModelPolicyError(f"Model '{requested}' is excluded by the active runtime scope.")
            if requested in policy.disabled_models or not policy.is_provider_enabled(get_model_provider(requested)):
                raise TenantModelPolicyError(f"Model '{requested}' is excluded by the active runtime scope.")
            if missing := self._policy_capability_gap(requested, required):
                raise TenantModelPolicyError(f"Model '{requested}' does not support {missing}.")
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

        policy = merge_runtime_effective_model_policy(policy, principal)

        requested_enabled = policy.is_model_enabled(requested)
        requested_allowed = (
            requested in policy.enabled_embedding_models
            if requested_category == "embedding"
            else requested in policy.allowed_models
        )
        requested_missing = self._policy_capability_gap(requested, required)
        if requested_enabled and requested_missing is None and (not policy.uses_byo or requested_allowed):
            return ResolvedTenantModel(model=requested, policy=policy)

        if not allow_fallback:
            if not requested_enabled:
                raise TenantModelPolicyError(
                    f"Model '{requested}' is disabled in tenant '{tenant_id}'. Choose an enabled model."
                )
            if requested_missing is not None:
                raise TenantModelPolicyError(f"Model '{requested}' does not support {requested_missing}.")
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
                # The tenant explicitly selects its single embedding provider in Model Access.
                requested_category != "embedding"
                and get_model_provider(requested, default=None) != "openrouter"
                and get_model_provider(candidate, default=None) == "openrouter"
            )
        ]

        for candidate in candidates:
            if policy.is_model_enabled(candidate) and self._policy_capability_gap(candidate, required) is None:
                logger.info(
                    f"Remapped tenant model for tenant={tenant_id} category={requested_category} "
                    f"requested={requested} effective={candidate}"
                )
                return ResolvedTenantModel(model=candidate, policy=policy, was_remapped=candidate != requested)

        required_capabilities = [
            name for needed, name in zip(required, _POLICY_CAPABILITY_NAMES, strict=True) if needed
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
            principal = get_auth_principal()
        policy, helper_models = await self.get_model_policy_with_helpers(tenant_id)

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
        require_matching_tenant_identity(tenant_id)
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
        return self._decrypt_tenant_api_key(tenant_id, provider, str(config.uuid), cast(str, config.encrypted_api_key))

    async def _fetch_active_provider_config(
        self,
        tenant_id: str,
        provider: str,
        *,
        provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
        session: AsyncSession | None = None,
    ) -> LLMConfigurationModel | None:
        """Fetch an active tenant LLM provider configuration."""
        if provider_snapshot is not None:
            if provider_snapshot.tenant_id != tenant_id:
                raise ValueError("Provider configuration snapshot belongs to another tenant")
            matches = [
                config
                for config in provider_snapshot.configurations
                if cast(str, config.provider).lower() == provider
                and cast(str, config.key_source) == "tenant"
                and config.encrypted_api_key is not None
                and config.archived_at is None
            ]
            if len(matches) > 1:
                raise MultipleResultsFound("Multiple active tenant provider configurations")
            return matches[0] if matches else None
        try:
            async with self._tenant_scope(tenant_id, session) as session:
                result = await session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            sa.func.lower(LLMConfigurationModel.provider) == provider,
                            LLMConfigurationModel.key_source == "tenant",
                            LLMConfigurationModel.encrypted_api_key.isnot(None),
                            LLMConfigurationModel.live(),
                        )
                    )
                )
                return result.scalar_one_or_none()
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
        return self._decode_tenant_bedrock_credentials(tenant_id, str(config.uuid), cast(str, config.encrypted_api_key))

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
                    str(config.uuid),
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
            provider_params: dict[str, Any] = {"api_key": api_key} if api_key else {}
            if provider == OPENROUTER_PROVIDER_ID:
                provider_params = dict(openrouter_litellm_params(api_key))
            return await self._resolved_credentials(
                provider_params,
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
            credentials = self._decode_tenant_bedrock_credentials(
                tenant_id, str(config.uuid), cast(str, config.encrypted_api_key)
            )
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
        components = await self._platform_bedrock_credential_components(api_key=default_key, region=region)
        # Dispatch the same frozen credentials whose version identifies the payer; never resolve the SDK chain again.
        if not default_key:
            params.update({key: components[key] for key in ("aws_access_key_id", "aws_secret_access_key")})
            if "aws_session_token" in components:
                params["aws_session_token"] = components["aws_session_token"]
        identity = platform_billing_identity(
            tenant_id=tenant_id,
            provider=provider,
            credential_components=components,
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

    @staticmethod
    def _live_provider_config_query(provider: str) -> Any:
        """Select the provider's live (undeleted) configuration row."""
        return sa.select(LLMConfigurationModel).where(
            sa.and_(sa.func.lower(LLMConfigurationModel.provider) == provider, LLMConfigurationModel.live())
        )

    def _tenant_key_allowed_models(
        self, existing: Any, allowed_models: list[str] | None, provider: str, retained_model_ids: set[str]
    ) -> list[str]:
        """Keep an existing row's models when none are given; otherwise validate the requested list."""
        if existing is not None and allowed_models is None:
            return list(cast(Any, existing).allowed_models or [])
        return self._validate_model_list(allowed_models, provider, retained_model_ids=retained_model_ids)

    async def _validate_new_api_key_model_pricing(
        self,
        *,
        tenant_id: str,
        configuration_id: str,
        provider: str,
        api_key: str,
        model_ids: list[str],
        retained_model_ids: set[str],
    ) -> None:
        """Require rate cards for models an API-key BYO configuration newly allows."""
        if not any(model_id not in retained_model_ids for model_id in model_ids):
            return
        billing_identity = byo_billing_identity(
            tenant_id=tenant_id,
            configuration_id=configuration_id,
            provider=provider,
            credential_components={"auth_mode": "api_key", "api_key": api_key},
        )
        await self._validate_new_byo_model_pricing_for_scope(
            provider=provider,
            billing_scope_id=billing_identity.billing_scope_id,
            model_ids=model_ids,
            retained_model_ids=retained_model_ids,
        )

    @staticmethod
    def _apply_tenant_key(
        config: Any,
        *,
        provider: str,
        encrypted_key: Any,
        key_last_four: Any,
        key_fingerprint: Any,
        model_preferences: dict | None,
        allowed_models: list[str],
        user_id: str,
    ) -> None:
        """Point an existing configuration row at a newly saved tenant API key."""
        config.encrypted_api_key = encrypted_key
        config.key_source = "tenant"
        config.model_preferences = model_preferences
        config.allowed_models = allowed_models
        config.key_last_four = key_last_four
        config.key_fingerprint = key_fingerprint
        config.pricing_authorization = "standard_list"
        config.updated_by_user_id = user_id
        config.archived_at = None
        config.provider = provider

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
        key_last_four, key_fingerprint = self._key_metadata(normalized_api_key)

        # Unit-of-work root: the IntegrityError retry rolls back and commits again, so it never joins a caller.
        async with self._tenant_scope(tenant_id, None) as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            result = await session.execute(self._live_provider_config_query(provider))
            existing = result.scalar_one_or_none()
            retained_model_ids = set(cast(Any, existing).allowed_models or []) if existing is not None else set()
            new_configuration_id = str(uuid.uuid4()) if existing is None else None
            configuration_id = (
                str(cast(Any, existing).uuid) if existing is not None else cast(str, new_configuration_id)
            )
            encrypted_key = self._get_encryption().encrypt(
                normalized_api_key,
                associated_data=secret_associated_data(
                    "llm_configuration", configuration_id, provider, tenant=tenant_id
                ),
            )
            normalized_allowed = self._tenant_key_allowed_models(existing, allowed_models, provider, retained_model_ids)
            await self._validate_new_api_key_model_pricing(
                tenant_id=tenant_id,
                configuration_id=configuration_id,
                provider=provider,
                api_key=normalized_api_key,
                model_ids=normalized_allowed,
                retained_model_ids=retained_model_ids,
            )

            if policy_state.mode == "byo":
                await self._validate_model_access_references_in_session(
                    session, removed_models=frozenset(retained_model_ids) - frozenset(normalized_allowed)
                )
            if existing:
                self._apply_tenant_key(
                    existing,
                    provider=provider,
                    encrypted_key=encrypted_key,
                    key_last_four=key_last_four,
                    key_fingerprint=key_fingerprint,
                    model_preferences=model_preferences,
                    allowed_models=normalized_allowed,
                    user_id=user_id,
                )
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
                    pricing_authorization="standard_list",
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
                result = await session.execute(self._live_provider_config_query(provider))
                existing = result.scalar_one()
                retry_retained_model_ids = set(cast(Any, existing).allowed_models or [])
                normalized_allowed = self._tenant_key_allowed_models(
                    existing, allowed_models, provider, retry_retained_model_ids
                )
                if policy_state.mode == "byo":
                    await self._validate_model_access_references_in_session(
                        session, removed_models=frozenset(retry_retained_model_ids) - frozenset(normalized_allowed)
                    )
                await self._validate_new_api_key_model_pricing(
                    tenant_id=tenant_id,
                    configuration_id=str(cast(Any, existing).uuid),
                    provider=provider,
                    api_key=normalized_api_key,
                    model_ids=normalized_allowed,
                    retained_model_ids=retry_retained_model_ids,
                )
                encrypted_key = self._get_encryption().encrypt(
                    normalized_api_key,
                    associated_data=secret_associated_data(
                        "llm_configuration", str(existing.uuid), provider, tenant=tenant_id
                    ),
                )
                self._apply_tenant_key(
                    existing,
                    provider=provider,
                    encrypted_key=encrypted_key,
                    key_last_four=key_last_four,
                    key_fingerprint=key_fingerprint,
                    model_preferences=model_preferences,
                    allowed_models=normalized_allowed,
                    user_id=user_id,
                )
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
        session: AsyncSession | None = None,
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

        async with self._tenant_scope(tenant_id, session, write=True, invalidate=True) as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        sa.func.lower(LLMConfigurationModel.provider) == BEDROCK_PROVIDER_ID,
                        LLMConfigurationModel.live(),
                    )
                )
            )
            existing = result.scalar_one_or_none()
            retained_model_ids = set(cast(Any, existing).allowed_models or []) if existing is not None else set()
            new_configuration_id = str(uuid.uuid4()) if existing is None else None
            configuration_id = (
                str(cast(Any, existing).uuid) if existing is not None else cast(str, new_configuration_id)
            )
            encrypted_key = self._get_encryption().encrypt(
                encode_bedrock_payload(payload),
                associated_data=secret_associated_data(
                    "llm_configuration", configuration_id, BEDROCK_PROVIDER_ID, tenant=tenant_id
                ),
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
                existing.archived_at = None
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
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
                session.add(existing)
                logger.info(f"Created Bedrock LLM config for {tenant_id}")

            await self._validate_active_byo_policy_in_session(session, policy_state=policy_state)
            await session.flush()  # refresh() now runs before the scope commits: flush so it cannot discard edits
            await session.refresh(existing)
            return existing

    async def get_tenant_configurations(
        self, tenant_id: str, *, session: AsyncSession | None = None
    ) -> list[LLMConfigurationModel]:
        """
        Get all active LLM configurations for a tenant.

        Args:
            tenant_id: Tenant identifier

        Returns:
            List of LLMConfigurationModel instances
        """
        async with self._tenant_scope(tenant_id, session) as session:
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.live(),
                    )
                )
            )
            return list(result.scalars().all())

    @staticmethod
    async def _require_active_provider_config(session: Any, provider: str, requested_provider: str) -> Any:
        result = await session.execute(
            sa.select(LLMConfigurationModel).where(
                sa.and_(
                    sa.func.lower(LLMConfigurationModel.provider) == provider,
                    LLMConfigurationModel.live(),
                )
            )
        )
        config = result.scalar_one_or_none()
        if config is None:
            raise ValueError(f"LLM configuration not found for provider {requested_provider!r}")
        return config

    @staticmethod
    def _updated_bedrock_preferences(
        config: Any,
        model_preferences: dict | None,
        discovered_models: list[BedrockDiscoveredModel] | None,
        discovered_with_encrypted_key: str | None,
    ) -> dict:
        """Merge a Bedrock preference update over the stored ones, checked against the discovery's credentials."""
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
        return bedrock_model_preferences(
            existing_preferences, auth_mode=auth_mode, aws_region=aws_region, discovered_models=discovered_models
        )

    async def update_model_preferences(
        self,
        tenant_id: str,
        provider: str,
        model_preferences: dict | None,
        user_id: str,
        allowed_models: list[str] | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> LLMConfigurationModel:
        """Update model preferences for an existing tenant LLM configuration."""
        normalized_provider = self._normalize_provider(provider)
        is_bedrock = normalized_provider == BEDROCK_PROVIDER_ID
        discovered_models: list[BedrockDiscoveredModel] | None = None
        discovered_with_encrypted_key: str | None = None
        if is_bedrock:
            async with self._tenant_scope(tenant_id, session) as read_session:
                config = await self._require_active_provider_config(read_session, normalized_provider, provider)
                encrypted_api_key = getattr(config, "encrypted_api_key", None)
                discovered_with_encrypted_key = encrypted_api_key if isinstance(encrypted_api_key, str) else None
                retained_model_ids = set(cast(Any, config).allowed_models or [])

            credentials = (
                self._decode_tenant_bedrock_credentials(tenant_id, str(config.uuid), encrypted_api_key)
                if isinstance(encrypted_api_key, str)
                else None
            )
            if credentials is None:
                raise ValueError("Stored Bedrock credentials are required for model discovery.")
            discovered_models = await self._bedrock_discovery.discover_cached(tenant_id, credentials, refresh=True)
            discovered_model_ids = bedrock_discovered_model_id_set(discovered_models)
            if allowed_models is not None:
                self._validate_model_list(
                    allowed_models,
                    normalized_provider,
                    additional_supported_model_ids=discovered_model_ids,
                    retained_model_ids=retained_model_ids,
                )

        async with self._tenant_scope(tenant_id, session, write=True, invalidate=True) as session:
            policy_state = await self._lock_model_policy_state_in_session(session)
            config = await self._require_active_provider_config(session, normalized_provider, provider)
            if is_bedrock:
                model_preferences = self._updated_bedrock_preferences(
                    config, model_preferences, discovered_models, discovered_with_encrypted_key
                )
            current_retained_model_ids: set[str] = set()
            normalized_allowed: list[str] | None = None
            if allowed_models is not None:
                current_retained_model_ids = set(cast(Any, config).allowed_models or [])
                normalized_allowed = self._validate_model_list(
                    allowed_models,
                    normalized_provider,
                    additional_supported_model_ids=(
                        bedrock_discovered_model_id_set(cast(Any, discovered_models)) if is_bedrock else None
                    ),
                    retained_model_ids=current_retained_model_ids,
                )

            if normalized_allowed is not None:
                if is_bedrock:
                    billing_components = self._bedrock_credential_components(credentials)
                else:
                    encrypted_api_key = getattr(config, "encrypted_api_key", None)
                    api_key = (
                        self._decrypt_tenant_api_key(
                            tenant_id, normalized_provider, str(config.uuid), encrypted_api_key
                        )
                        if isinstance(encrypted_api_key, str)
                        else None
                    )
                    if not api_key:
                        raise ValueError(f"Stored credentials are unavailable for provider {provider!r}")
                    billing_components = {"auth_mode": "api_key", "api_key": api_key}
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
            await self._validate_active_byo_policy_in_session(session, policy_state=policy_state)
            await session.flush()  # refresh() now runs before the scope commits: flush so it cannot discard edits
            await session.refresh(config)
            return config

    async def delete_tenant_key(
        self, tenant_id: str, config_uuid: str, user_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        """
        Soft delete a tenant LLM configuration.

        Args:
            tenant_id: Tenant identifier
            config_uuid: Configuration UUID
            user_id: User ID for audit trail

        Returns:
            True if deleted, False if not found
        """
        async with self._tenant_scope(tenant_id, session, write=True) as write_session:
            policy_state = await self._lock_model_policy_state_in_session(write_session)
            result = await write_session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.uuid == config_uuid,
                        LLMConfigurationModel.live(),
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
                    write_session, disabled_providers=frozenset({raw_provider})
                )
                remaining_result = await write_session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            LLMConfigurationModel.uuid != config_uuid,
                            LLMConfigurationModel.live(),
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
            config.archived_at = utc_now_aware()
            config.encrypted_api_key = None
            config.key_last_four = None
            config.key_fingerprint = None
            config.updated_by_user_id = user_id
        self._invalidate_tenant_caches_on_commit(tenant_id, session)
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


# Provider API defaults for sampling parameters the catalog publishes no default for.
PROVIDER_DEFAULT_TOP_P = 1.0
PROVIDER_DEFAULT_PENALTY = 0.0


def resolved_agent_llm_config(policy: TenantModelPolicy, llm_config: Mapping[str, Any]) -> ResolvedAgentLlmConfig:
    """The model and generation values an agent turn with ``llm_config`` runs with under ``policy``.

    The model comes from :func:`chat_model_waterfall`, the resolver agent turns use; a stored model is the
    explicit choice, and a stored ``response_format`` adds its JSON capability (with no fallback past a
    stored model, as at run time). Each sampling value is the stored one fitted to the model, else what the
    provider applies: the catalog default temperature, and the API defaults for ``top_p`` and penalties on
    models that accept them (``None`` where the model does not). ``max_tokens`` is the ceiling before input fitting:
    the stored budget, else the model's catalog maximum. Long requests can lower the default at dispatch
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
    temperature = spec.default_temperature if spec is not None else None
    if model is not None and stored_temperature is not None and not temperature_range_error(model, stored_temperature):
        temperature = stored_temperature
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


def install_model_resolution() -> None:
    """Bind the current service getter without creating a provider client at import time."""
    if tenant_resolver_factory.value is None:
        tenant_resolver_factory.set(lambda: get_tenant_llm_service())
