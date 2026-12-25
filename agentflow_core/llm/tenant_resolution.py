"""Select enabled models and resolve access through the tenant's configured provider."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.model_registry import (
    get_known_model_ids,
    get_model_catalog_ids,
    get_model_category,
    get_model_provider,
    get_model_spec,
    is_model_catalog_candidate,
    supports_json_object_response_format,
    supports_json_schema_response_format,
    supports_tools,
    supports_vision,
)
from agentflow_core.llm.provider_model_access import (
    ProviderCredentialMode,
    ProviderModelAccess,
    probe_provider_model_access,
)
from agentflow_core.llm.tenant_default_models import (
    TenantProviderConfigurationSnapshot,
)
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import NoChatModelError, TenantModelPolicy
from agentflow_core.llm.tenant_resolver import tenant_model_resolver
from agentflow_core.provider_catalog.provider_ids import OPENROUTER_PROVIDER_ID


@dataclass(frozen=True)
class ResolvedTenantModel:
    model: str
    policy: TenantModelPolicy
    was_remapped: bool = False


def get_available_guardrail_model_ids(policy: TenantModelPolicy) -> set[str]:
    """Return live tenant-enabled chat models that support strict JSON-schema responses."""
    return {
        model_id
        for model_id in get_known_model_ids()
        if is_model_catalog_candidate(model_id)
        and policy.is_guardrail_model_enabled(model_id)
        and supports_json_schema_response_format(model_id)
    }


async def resolve_tenant_litellm_credentials(
    tenant_id: str | None,
    model: str,
    *,
    credential_mode: Literal["active", "platform", "byo"] = "active",
    provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
) -> ResolvedLiteLLMCredentials:
    """Resolve tenant/provider credentials as LiteLLM request kwargs."""
    return await tenant_model_resolver().resolve_litellm_credentials(
        tenant_id,
        model,
        credential_mode=credential_mode,
        provider_snapshot=provider_snapshot,
    )


async def resolve_provider_model_access(
    *,
    tenant_id: str,
    model_ids: list[str],
    credential_mode: ProviderCredentialMode = "active",
    cached_only: bool = False,
    deadline_s: float | None = None,
    provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
) -> dict[str, ProviderModelAccess]:
    """Probe provider access using the same tenant credential resolution as dispatch."""
    return await probe_provider_model_access(
        resolve_credentials=resolve_tenant_litellm_credentials,
        tenant_id=tenant_id,
        model_ids=model_ids,
        credential_mode=credential_mode,
        cached_only=cached_only,
        deadline_s=deadline_s,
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
    return await tenant_model_resolver().resolve_model(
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
    return await tenant_model_resolver().resolve_model(
        get_tenant_id(),
        None,
        task=task,
        require_vision=require_vision,
        require_tools=require_tools,
        require_json_object=require_json_object,
        require_json_schema=require_json_schema,
    )


async def resolve_vision_model(tenant_id: str | None, model: str | None) -> str:
    """The model for a call that carries images: ``model`` when it accepts images, else the waterfall's vision model.

    The waterfall (tenant Default model, then the cheapest enabled vision model) raises
    :class:`TenantModelPolicyError` when the tenant has no model that accepts images.
    """
    if model is not None and supports_vision(model):
        return model
    resolved = await tenant_model_resolver().resolve_model(
        tenant_id, None, task="image attachments", require_vision=True
    )
    return resolved.model


async def validate_tenant_embedding_model(tenant_id: str | None, model: str) -> None:
    """Validate a KB-pinned embedding model against supported tenant access."""
    await tenant_model_resolver().validate_explicit_embedding_model(tenant_id, model)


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


def get_available_chat_model_ids(policy: TenantModelPolicy) -> set[str]:
    """Return catalog chat models currently allowed by a tenant policy."""
    return {model_id for model_id in get_model_catalog_ids(agent_invocable=True) if policy.is_model_enabled(model_id)}


def no_model_message(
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

    Raises :class:`NoChatModelError` naming ``task`` when no model qualifies.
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
        raise NoChatModelError(
            no_model_message(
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
