"""Cross-cutting listing endpoints: agents, agent stats, and available LLM models.

Mounted under ``/api/v1`` alongside every other customer-facing router so
clients can rely on a single consistent version prefix. Health probes
(``/``, ``/health``, ``/ready``) intentionally stay at the root — those
are infrastructure contracts (ALB target health, liveness) that don't
follow the versioning scheme.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import get_agent_registry
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.agents.agent_factory import AgentFactory
from framework.agents.display_name import resolve_agent_display_name
from framework.agents.identity import is_main_agent
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.agents.sub_agent import SubAgent
from framework.database.connection import get_database
from framework.execution.scoped_runtime import (
    executable_is_enabled_by_runtime_decisions,
    merge_runtime_effective_model_policy,
    runtime_resource_decisions,
)
from framework.goals.feature_policy import is_goal_feature_enabled
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.llm.model_registry import (
    get_agentflow_model_catalog_ids,
    get_model_provider,
    get_model_spec,
    public_rate_table,
    reasoning_capability_payload,
    serialize_rate_table,
    sort_model_ids_for_display,
    supported_reasoning_efforts_payload,
    supports_vision,
)
from framework.llm.provider_model_access import (
    PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
    ProviderModelAccess,
    resolve_provider_model_access,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS, effective_prompt_chips, prompt_chip_source
from framework.services.bedrock_llm import BEDROCK_PROVIDER_ID, BedrockModelDiscoveryError
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.services.tenant_llm_service import (
    TenantLLMService,
    get_available_chat_model_ids,
    get_tenant_llm_service,
    resolve_model_access_availability,
)
from framework.skills import count_skills_by_agent_ids

logger = get_logger()

router = APIRouter(tags=["meta"])


def _is_hidden_sub_agent(agent: object) -> bool:
    """Return true for internal sub-agents that are not exposed by any parent."""
    return isinstance(agent, SubAgent) and not getattr(type(agent), "_parent_agent_names", [])


@router.get(
    "/features",
    summary="Get product feature availability",
)
async def get_product_features(current_user: AuthenticatedPrincipal = Depends(get_current_user)) -> dict:
    return {
        "goals": {
            "enabled": is_goal_feature_enabled(current_user.tenant_name),
        }
    }


@router.get(
    "/agents/stats",
    summary="Get Agent Registry Statistics",
    dependencies=[Depends(get_current_user)],
)
async def get_agent_stats() -> dict:
    registry = get_agent_registry()
    agent_configs = await registry.list_active_agents()
    return {
        "total_agents": await registry.get_agent_count(),
        "active_agents": len(agent_configs),
        "agent_names": [config.name for config in agent_configs],
        "cache_stats": registry.get_cache_stats(),
        "source": "database",
    }


@router.get(
    "/agents",
    summary="List All Agents",
    dependencies=[Depends(get_current_user)],
)
async def list_agents(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    include_scope_disabled: Annotated[
        bool, Query(description="Include scope-disabled agents for tenant-admin inspection")
    ] = False,
) -> list[dict]:
    if include_scope_disabled:
        await require_tenant_admin_principal(
            current_user, detail="Tenant admin permission required to inspect scope-disabled agents."
        )
    resource_decisions = runtime_resource_decisions(current_user)
    scope_disabled_ids: set[str] = set()
    registry = get_agent_registry()
    response_agents: list[dict] = []

    agent_configs = await registry.list_active_agents()
    if not agent_configs:
        logger.info("Returning 0 agents via /agents endpoint")
        return []
    main_agent_config = next((cfg for cfg in agent_configs if is_main_agent(cfg)), None)
    agent_ids = [str(cfg.id) for cfg in agent_configs if cfg.id]
    db = await get_database()

    batch, skill_counts_by_agent_id, overrides = await asyncio.gather(
        registry.get_agents_by_id(
            agent_ids,
            use_cache=True,
            include_tool_assignments=True,
        ),
        count_skills_by_agent_ids(db, agent_ids),
        get_agent_display_name_overrides(),
    )
    # A broken optional agent shouldn't 500 the whole listing — skip & log,
    # so the admin UI still renders the agents that did load.
    for cfg in agent_configs:
        error = batch.errors_by_id.get(cfg.id)
        if error is not None:
            logger.warning(f"Skipping agent '{cfg.id}' in /agents listing: {error}")
            continue
        agent = batch.agents_by_id.get(cfg.id)
        if agent is None:
            logger.warning(f"Skipping agent '{cfg.id}' in /agents listing: registry returned None")
            continue
        if not include_scope_disabled and not executable_is_enabled_by_runtime_decisions(
            resource_decisions, executable=agent, resource_name=agent.name
        ):
            scope_disabled_ids.add(cfg.id)
            continue
        if cfg.is_system_agent and _is_hidden_sub_agent(agent):
            continue
        tool_count = batch.tool_counts_by_agent_id.get(cfg.id)
        if tool_count is None:
            logger.warning(f"Skipping agent '{cfg.id}' in /agents listing: active tool assignment snapshot missing")
            continue
        try:
            agent_dict = agent.to_dict()
        except Exception as exc:  # noqa: BLE001 — one broken agent shouldn't 500 the whole listing
            logger.warning(f"Skipping agent '{cfg.id}' in /agents listing: to_dict failed: {exc}")
            continue
        agent_dict["display_name"] = resolve_agent_display_name(
            name=agent.name,
            decorator_label=getattr(agent, "label", None),
            tenant_override=overrides.get(agent.name),
        )
        agent_dict["id"] = cfg.id
        agent_dict["tool_count"] = tool_count
        agent_dict["skill_count"] = skill_counts_by_agent_id[str(cfg.id)]
        agent_dict["can_be_chat_root"] = not AgentFactory.inherits_parent_tools(agent.name)
        agent_dict["status"] = "active"
        agent_dict["prompt_chips"] = [chip.model_dump() for chip in effective_prompt_chips(cfg.prompt_chips)]
        agent_dict["prompt_chips_source"] = prompt_chip_source(cfg.prompt_chips)
        agent_dict["default_prompt_chips"] = [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]
        response_agents.append(agent_dict)

    if (
        main_agent_config is not None
        and main_agent_config.id not in scope_disabled_ids
        and not any(agent["id"] == main_agent_config.id for agent in response_agents)
    ):
        raise AgentRegistryUnavailable(
            "Required main agent could not be listed.",
            operation="list_agents",
            agent_id=main_agent_config.id,
            agent_name=main_agent_config.name,
        )

    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents


def _model_info_dict(
    model_str: str,
    *,
    assigned_helpers: list[str] | None = None,
    provider_access: ProviderModelAccess | None = None,
    require_provider_access: bool = False,
) -> dict | None:
    spec = get_model_spec(model_str)
    provider = get_model_provider(model_str, default="unknown")
    if not spec or "/" not in model_str:
        return None

    availability = resolve_model_access_availability(
        model_str,
        provider_access=provider_access,
        require_provider_access=require_provider_access,
    )
    model_name = spec.name
    reasoning = spec.reasoning
    supported_reasoning_efforts = supported_reasoning_efforts_payload(reasoning)
    model_info: dict = {
        "id": model_str,
        "name": model_name,
        "provider": provider,
        "description": spec.description or f"{model_name} model",
        # Raw probe verdict alongside the folded availability: null means the
        # probe reached no verdict. Execution-qualified callers fail closed on
        # that unknown state while broader configuration surfaces may retain it.
        "providerAccessible": provider_access.accessible if provider_access is not None else None,
        "providerAccessReason": provider_access.reason if provider_access is not None else None,
        "capabilities": {
            "contextWindow": spec.context_window,
            "supportsVision": supports_vision(model_str),
            "supportsStreaming": True,
            "supportsTools": spec.supports_tools,
            "supportsReasoning": reasoning is not None and reasoning.state in {"supported", "mandatory"},
            "reasoning": reasoning_capability_payload(reasoning),
            "supportsTextVerbosity": spec.supported_text_verbosity is not None,
            "supportsJsonObjectResponseFormat": spec.supports_json_object_response_format,
            "supportsJsonSchemaResponseFormat": spec.supports_json_schema_response_format,
            "supportedSamplingParameters": sorted(spec.supported_sampling_params),
        },
        "supportedReasoningEfforts": supported_reasoning_efforts,
        "defaultReasoningEffort": reasoning.default_effort if reasoning is not None else None,
        "supportedTextVerbosity": list(spec.supported_text_verbosity) if spec.supported_text_verbosity else None,
        # Access is independent of pricing. The catalog rates below are display
        # metadata; dispatch captures and validates its own financial evidence.
        "available": availability.available,
        "availabilityReason": availability.reason,
        "pricingMode": availability.pricing_mode,
        "byoAllowed": True,
        "assignedHelpers": assigned_helpers or [],
    }
    if spec.cost_per_1k_tokens is not None:
        model_info["costPer1kTokens"] = public_rate_table(spec.cost_per_1k_tokens)
        model_info["costPer1kTokensExact"] = serialize_rate_table(spec.cost_per_1k_tokens)
    if spec.max_tokens is not None:
        model_info["maxTokens"] = spec.max_tokens
    model_info["releasedAt"] = spec.released_at
    return model_info


def catalog_model_payloads() -> list[dict]:
    """Return the full AgentFlow chat catalog without tenant filtering or access probes."""
    available_models: list[dict] = []
    for model_str in sort_model_ids_for_display(get_agentflow_model_catalog_ids()):
        model_info = _model_info_dict(model_str)
        if model_info is not None:
            available_models.append(model_info)
    return available_models


async def tenant_model_payloads(principal: AuthenticatedPrincipal) -> list[dict]:
    """Return chat models enabled for this principal's tenant.

    Eval replay and the chat picker both use this set. The live LiteLLM catalog
    can contain models the tenant has not enabled; those IDs fail before any
    scenario runs.
    """
    tenant_service = get_tenant_llm_service()
    tenant_policy, helper_models = await tenant_service.get_model_policy_with_helpers(principal.tenant_name)
    policy = merge_runtime_effective_model_policy(tenant_policy, principal)
    model_ids = sort_model_ids_for_display(get_available_chat_model_ids(policy))
    helpers_by_model: dict[str, list[str]] = {}
    for helper in AgentFlowLLMHelper:
        resolved = TenantLLMService.helper_model_for_policy(policy, helper_models, helper)
        if resolved is not None:
            helpers_by_model.setdefault(resolved.model, []).append(helper.value)

    # One probe per provider, bounded so a slow provider cannot hold up the
    # picker. This execution-qualified surface fails closed when a supported
    # provider cannot establish positive access.
    access_by_model = await resolve_provider_model_access(
        tenant_id=principal.tenant_name,
        model_ids=list(model_ids),
        credential_mode=policy.mode,
        deadline_s=PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
    )
    bedrock_model_ids = [
        model_id for model_id in model_ids if get_model_provider(model_id, default="") == BEDROCK_PROVIDER_ID
    ]
    if bedrock_model_ids:
        try:
            accessible_bedrock_ids = await tenant_service.get_bedrock_accessible_model_ids(
                principal.tenant_name,
                model_ids=bedrock_model_ids,
                credential_mode=policy.mode,
                deadline_s=PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
            )
        except (BedrockModelDiscoveryError, RuntimeError, ValueError) as exc:
            logger.warning(
                "Bedrock access could not be verified while building the tenant model catalog",
                data={"tenant_id": principal.tenant_name, "error": str(exc)},
            )
            access_by_model.update(
                {
                    model_id: ProviderModelAccess(
                        accessible=None,
                        reason="Bedrock access could not be verified for this exact inference target.",
                    )
                    for model_id in bedrock_model_ids
                }
            )
        else:
            access_by_model.update(
                {
                    model_id: ProviderModelAccess(
                        accessible=model_id in accessible_bedrock_ids,
                        reason=(
                            None
                            if model_id in accessible_bedrock_ids
                            else (
                                "Bedrock did not list this exact inference target for the resolved credentials "
                                "and region."
                            )
                        ),
                    )
                    for model_id in bedrock_model_ids
                }
            )

    available_models: list[dict] = []
    for model_str in sort_model_ids_for_display(model_ids):
        model_info = _model_info_dict(
            model_str,
            assigned_helpers=helpers_by_model.get(model_str, []),
            provider_access=access_by_model.get(model_str),
            require_provider_access=True,
        )
        if model_info is not None:
            available_models.append(model_info)
    if not any(model["available"] for model in available_models) and any(
        access.accessible is None for access in access_by_model.values()
    ):
        raise HTTPException(
            status_code=503,
            detail="Model access verification is temporarily unavailable. Please retry.",
            headers={"Retry-After": "2"},
        )
    return available_models


@router.get(
    "/models",
    summary="List Available Models",
)
async def list_available_models(
    scope: Literal["tenant", "catalog"] = Query(
        "tenant",
        description=(
            "tenant: models enabled for the current tenant (default). "
            "catalog: full AgentFlow chat catalog, including open-source models."
        ),
    ),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> list[dict]:
    # Provider access is probed once inside ``tenant_model_payloads`` (bounded
    # deadline, folded into the dispatch-availability verdict) and every payload
    # carries the raw verdict -- there is no opt-in second probe.
    if scope == "catalog":
        available_models = catalog_model_payloads()
    else:
        available_models = await tenant_model_payloads(current_user)

    logger.info(f"Returning {len(available_models)} available models (scope={scope})")
    return available_models
