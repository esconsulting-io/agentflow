"""Cross-cutting listing endpoints: agents, agent stats, and available LLM models.

Mounted under ``/api/v1`` alongside every other customer-facing router so
clients can rely on a single consistent version prefix. Health probes
(``/``, ``/health``, ``/ready``) intentionally stay at the root — those
are infrastructure contracts (ALB target health, liveness) that don't
follow the versioning scheme.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends

from app.endpoints.shared import get_agent_registry
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.agents.agent_factory import AgentFactory
from framework.agents.display_name import resolve_agent_display_name
from framework.agents.sub_agent import SubAgent
from framework.database.connection import get_database
from framework.execution.scoped_runtime import merge_runtime_effective_model_policy
from framework.goals.feature_policy import is_goal_feature_enabled
from framework.llm.model_registry import (
    get_default_reasoning_effort,
    get_model_provider,
    get_model_spec,
    get_supported_model_ids_for_display,
    sort_model_ids_for_display,
    supports_vision,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS, effective_prompt_chips, prompt_chip_source
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.services.tenant_llm_service import get_tenant_llm_service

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
async def list_agents() -> list[dict]:
    registry = get_agent_registry()
    response_agents: list[dict] = []

    agent_configs = await registry.list_active_agents()
    if not agent_configs:
        logger.info("Returning 0 agents via /agents endpoint")
        return []

    loaded_agents = await asyncio.gather(
        *(registry.get_agent_by_id(cfg.id, use_cache=True) for cfg in agent_configs),
        return_exceptions=True,
    )
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_assignments(
        db,
        [cfg.id for cfg in agent_configs if cfg.id],
    )
    # A single broken agent shouldn't 500 the whole listing — skip & log,
    # so the admin UI still renders the agents that did load. We use
    # BaseException (not Exception) to cover asyncio.CancelledError and
    # friends that ``return_exceptions=True`` can surface in the list.
    overrides = await get_agent_display_name_overrides()
    for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
        if isinstance(agent, BaseException):
            logger.warning(f"Skipping agent '{cfg.id}' in /agents listing: {agent}")
            continue
        if agent is None:
            logger.warning(f"Skipping agent '{cfg.id}' in /agents listing: registry returned None")
            continue
        if _is_hidden_sub_agent(agent):
            continue
        tool_assignments = assignments_by_agent_id.get(cfg.id)
        if tool_assignments is None:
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
        agent_dict["tool_count"] = tool_assignments.tool_count
        agent_dict["can_be_chat_root"] = not AgentFactory.inherits_parent_tools(agent.name)
        agent_dict["status"] = "active"
        agent_dict["prompt_chips"] = [chip.model_dump() for chip in effective_prompt_chips(cfg.prompt_chips)]
        agent_dict["prompt_chips_source"] = prompt_chip_source(cfg.prompt_chips)
        agent_dict["default_prompt_chips"] = [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]
        response_agents.append(agent_dict)

    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents


@router.get(
    "/models",
    summary="List Available Models",
)
async def list_available_models(current_user: AuthenticatedPrincipal = Depends(get_current_user)) -> list[dict]:
    available_models: list[dict] = []
    tenant_service = get_tenant_llm_service()
    tenant_policy = await tenant_service.get_model_policy(current_user.tenant_name)
    policy = merge_runtime_effective_model_policy(tenant_policy, current_user)
    model_ids = set(get_supported_model_ids_for_display())
    if policy.uses_byo:
        model_ids.update(policy.allowed_models)

    for model_str in sort_model_ids_for_display(model_ids):
        spec = get_model_spec(model_str)
        provider = get_model_provider(model_str, default="unknown")
        if not spec or "/" not in model_str:
            continue
        if not spec.supports_tools:
            continue
        is_available = policy.is_model_enabled(model_str) and (
            not policy.uses_byo or model_str in policy.allowed_models
        )
        if not is_available:
            continue

        model_name = spec.name
        model_info: dict = {
            "id": model_str,
            "name": model_name,
            "provider": provider,
            "description": spec.description or f"{model_name} model",
            "capabilities": {
                "contextWindow": spec.context_window,
                "supportsVision": supports_vision(model_str),
                "supportsStreaming": True,
                "supportsTools": spec.supports_tools,
                "supportsReasoning": spec.supported_reasoning_efforts is not None,
                "supportsTextVerbosity": spec.supported_text_verbosity is not None,
            },
            "supportedReasoningEfforts": spec.supported_reasoning_efforts,
            "defaultReasoningEffort": get_default_reasoning_effort(model_str),
            "supportedTextVerbosity": list(spec.supported_text_verbosity) if spec.supported_text_verbosity else None,
            "available": is_available,
            "byoAllowed": is_available,
        }
        if spec.cost_per_1k_tokens is not None:
            model_info["costPer1kTokens"] = spec.cost_per_1k_tokens
        if spec.max_tokens is not None:
            model_info["maxTokens"] = spec.max_tokens
        model_info["releasedAt"] = spec.released_at

        available_models.append(model_info)

    logger.info(f"Returning {len(available_models)} available models")
    return available_models
