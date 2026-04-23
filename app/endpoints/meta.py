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
from framework.llm.model_registry import get_model_spec, get_supported_model_ids, supports_vision
from framework.llm.utils import extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import get_current_user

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
    loaded_agents = await asyncio.gather(
        *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
        return_exceptions=True,
    )
    # A single broken agent shouldn't 500 the whole listing — skip & log,
    # so the admin UI still renders the agents that did load. We use
    # BaseException (not Exception) to cover asyncio.CancelledError and
    # friends that ``return_exceptions=True`` can surface in the list.
    for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
        if isinstance(agent, BaseException):
            logger.warning(f"Skipping agent '{cfg.agent_id}' in /agents listing: {agent}")
            continue
        if agent is None:
            logger.warning(f"Skipping agent '{cfg.agent_id}' in /agents listing: registry returned None")
            continue
        try:
            agent_dict = agent.to_dict()
        except Exception as exc:  # noqa: BLE001 — one broken agent shouldn't 500 the whole listing
            logger.warning(f"Skipping agent '{cfg.agent_id}' in /agents listing: to_dict failed: {exc}")
            continue
        agent_dict["id"] = cfg.agent_id
        agent_dict["status"] = "active"
        response_agents.append(agent_dict)

    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents


@router.get(
    "/models",
    summary="List Available Models",
    dependencies=[Depends(get_current_user)],
)
async def list_available_models() -> list[dict]:
    available_models: list[dict] = []

    for model_str in get_supported_model_ids():
        spec = get_model_spec(model_str)
        if not spec or "/" not in model_str:
            continue

        model_info: dict = {
            "id": model_str,
            "name": spec.name,
            "provider": extract_provider(model_str, default="unknown"),
            "description": spec.description or f"{spec.name} model",
            "capabilities": {
                "contextWindow": spec.context_window,
                "supportsVision": supports_vision(model_str),
                "supportsStreaming": True,
                "supportsTools": True,
                "supportsReasoning": spec.supported_reasoning_efforts is not None,
            },
            "supportedReasoningEfforts": spec.supported_reasoning_efforts,
            "available": True,
        }
        if spec.cost_per_1k_tokens is not None:
            model_info["costPer1kTokens"] = spec.cost_per_1k_tokens
        if spec.max_tokens is not None:
            model_info["maxTokens"] = spec.max_tokens

        available_models.append(model_info)

    logger.info(f"Returning {len(available_models)} available models")
    return available_models
