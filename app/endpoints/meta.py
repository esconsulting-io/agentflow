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
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.agents.display_name import resolve_agent_display_name
from framework.llm.model_registry import (
    get_model_provider,
    get_model_spec,
    get_supported_model_ids_for_display,
    sort_model_ids_for_display,
    supports_vision,
)
from framework.logging.enhanced_logger import get_logger
from framework.services.bedrock_llm import BEDROCK_PROVIDER_ID
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.services.tenant_llm_service import get_tenant_llm_service

logger = get_logger()

router = APIRouter(tags=["meta"])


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
        try:
            agent_dict = agent.to_dict()
        except Exception as exc:  # noqa: BLE001 — one broken agent shouldn't 500 the whole listing
            logger.warning(f"Skipping agent '{cfg.id}' in /agents listing: to_dict failed: {exc}")
            continue
        agent_dict["display_name"] = await resolve_agent_display_name(
            name=agent.name,
            decorator_label=getattr(agent, "label", None),
            tenant_override=overrides.get(agent.name),
        )
        agent_dict["id"] = cfg.id
        agent_dict["status"] = "active"
        response_agents.append(agent_dict)

    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents


@router.get(
    "/models",
    summary="List Available Models",
)
async def list_available_models(current_user: Auth0User = Depends(get_current_user)) -> list[dict]:
    available_models: list[dict] = []
    policy = await get_tenant_llm_service().get_model_policy(current_user.tenant_name)
    model_ids = set(get_supported_model_ids_for_display())
    if policy.uses_byo:
        model_ids.update(policy.allowed_models)

    for model_str in sort_model_ids_for_display(model_ids):
        spec = get_model_spec(model_str)
        provider = get_model_provider(model_str, default="unknown")
        is_dynamic_bedrock_model = provider == BEDROCK_PROVIDER_ID and spec is None
        if (not spec and not is_dynamic_bedrock_model) or "/" not in model_str:
            continue
        is_allowed = not policy.uses_byo or model_str in policy.allowed_models
        if policy.uses_byo and not is_allowed:
            continue

        model_name = spec.name if spec else model_str.split("/", 1)[1]
        model_info: dict = {
            "id": model_str,
            "name": model_name,
            "provider": provider,
            "description": (spec.description or f"{model_name} model") if spec else f"{model_name} Bedrock model",
            "capabilities": {
                "contextWindow": spec.context_window if spec else None,
                "supportsVision": supports_vision(model_str) if spec else model_str in policy.vision_models,
                "supportsStreaming": True,
                "supportsTools": True,
                "supportsReasoning": bool(spec and spec.supported_reasoning_efforts is not None),
                "supportsTextVerbosity": bool(spec and spec.supported_text_verbosity is not None),
            },
            "supportedReasoningEfforts": spec.supported_reasoning_efforts if spec else None,
            "supportedTextVerbosity": list(spec.supported_text_verbosity)
            if spec and spec.supported_text_verbosity
            else None,
            "available": is_allowed,
            "byoAllowed": is_allowed,
        }
        if spec and spec.cost_per_1k_tokens is not None:
            model_info["costPer1kTokens"] = spec.cost_per_1k_tokens
        if spec and spec.max_tokens is not None:
            model_info["maxTokens"] = spec.max_tokens
        if spec:
            model_info["releasedAt"] = spec.released_at

        available_models.append(model_info)

    logger.info(f"Returning {len(available_models)} available models")
    return available_models
