"""Runtime context block API endpoints."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Path, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.endpoints.request_context import set_request_tool_context
from app.endpoints.shared import get_agent_by_id, logger
from app.middleware.auth0_middleware import Auth0User, get_current_user
from config.settings import MAIN_AGENT_NAME
from framework.agents.agent import Agent
from framework.context.tool_context import (
    set_agent_id,
    set_artifacts,
    set_knowledge_bases,
    set_personalization,
    set_skills,
)
from framework.execution.request_preparation import _extract_personalization, _load_user_settings
from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_is_preloadable, prompt_block_registry
from framework.prompts.db_blocks import dynamic_prompt_block_overrides, load_db_prompt_blocks

router = APIRouter(
    prefix="/agent",
    tags=["context-blocks"],
)
security = HTTPBearer(auto_error=False)
_BLOCK_BUILD_TIMEOUT_SEC = 8.0


class ContextBlocksBuildRequest(BaseModel):
    """Optional runtime scoping and disclosure controls for context blocks."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    names: list[str] | None = Field(
        default=None,
        description="Optional session context block names to build.",
    )
    include_content: bool = Field(
        default=False,
        description="When false, block content is redacted and only metadata is returned.",
    )
    skills: list[str] | None = None
    artifacts: list[str] | None = None
    knowledge_bases: list[str] | None = None

    @field_validator("names", "skills", "artifacts", "knowledge_bases", mode="before")
    @classmethod
    def _normalize_string_list(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if not isinstance(value, list):
            raise ValueError("must be a list of strings")

        normalized: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("must be a list of strings")
            stripped = item.strip()
            if stripped:
                normalized.append(stripped)
        return normalized


def _override_for(
    reg: PromptBlockRegistration,
    prompt_block_overrides: dict[str, dict[str, Any]] | None,
) -> dict[str, Any] | None:
    return prompt_block_overrides.get(reg.name) if prompt_block_overrides else None


def _override_order(reg: PromptBlockRegistration, override: dict[str, Any] | None) -> int | None:
    value = override.get("order") if isinstance(override, dict) else None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return reg.order


def _override_ttl(reg: PromptBlockRegistration, override: dict[str, Any] | None) -> int | None:
    value = override.get("ttl") if isinstance(override, dict) else None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return reg.ttl


def _override_agents(reg: PromptBlockRegistration, override: dict[str, Any] | None) -> list[str]:
    value = override.get("agents") if isinstance(override, dict) else None
    if isinstance(value, list):
        return [agent.strip() for agent in value if isinstance(agent, str) and agent.strip()]
    return list(reg.agents)


def _override_targets_agent(reg: PromptBlockRegistration, agent_name: str, override: dict[str, Any] | None) -> bool:
    agents = _override_agents(reg, override)
    return not agents or agent_name in agents


def _override_enabled(reg: PromptBlockRegistration, override: dict[str, Any] | None) -> bool:
    if isinstance(override, dict) and override.get("enabled") is False:
        return False
    return reg.enabled


def _registration_sort_key(
    reg: PromptBlockRegistration,
    prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
) -> tuple[int, str]:
    order = _override_order(reg, _override_for(reg, prompt_block_overrides))
    return (order if order is not None else 10_000, reg.name)


def _block_type(reg: PromptBlockRegistration) -> str:
    if reg.builder is not None:
        return "dynamic"
    if reg.content is not None:
        return "static"
    return "unknown"


def _registration_metadata(
    reg: PromptBlockRegistration,
    *,
    include_static_content: bool = False,
    prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    override = _override_for(reg, prompt_block_overrides)
    metadata: dict[str, Any] = {
        "name": reg.name,
        "description": reg.description,
        "tier": reg.tier,
        "category": reg.category,
        "agents": _override_agents(reg, override),
        "ttl": _override_ttl(reg, override),
        "order": _override_order(reg, override),
        "configurable": reg.configurable,
        "type": _block_type(reg),
        "enabled": _override_enabled(reg, override),
        "preloadable": prompt_block_is_preloadable(reg, override),
        "cache": {
            "enabled": not reg.no_cache,
            "scope_aware": reg.scope_key is not None,
        },
    }
    if reg.content is not None:
        metadata["content_length"] = len(reg.content)
        metadata["content_redacted"] = not include_static_content
        if include_static_content:
            metadata["content"] = reg.content
    return metadata


def _session_registrations(
    agent_name: str,
    names: list[str] | None = None,
    *,
    prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
) -> list[PromptBlockRegistration]:
    registrations = prompt_block_registry.list(
        None if prompt_block_overrides else agent_name,
        tier="session",
        renderable_only=True,
    )
    registrations = [
        reg
        for reg in registrations
        if _override_enabled(reg, _override_for(reg, prompt_block_overrides))
        and _override_targets_agent(reg, agent_name, _override_for(reg, prompt_block_overrides))
    ]
    registrations.sort(key=lambda reg: _registration_sort_key(reg, prompt_block_overrides))
    if names is None:
        return registrations

    requested = set(names)
    return [reg for reg in registrations if reg.name in requested]


def _missing_block_statuses(
    *,
    requested_names: list[str] | None,
    registrations: list[PromptBlockRegistration],
) -> list[dict[str, Any]]:
    if requested_names is None:
        return []

    found = {reg.name for reg in registrations}
    # Dedupe while preserving the client-sent order — _session_registrations
    # already collapses duplicates via set(names), so the missing-names path
    # has to do the same to stay consistent.
    unique_names = list(dict.fromkeys(requested_names))
    return [
        {
            "name": name,
            "tier": "session",
            "status": "not_found",
            "content_included": False,
            "content_redacted": False,
            "content_length": 0,
        }
        for name in unique_names
        if name not in found
    ]


def _non_preloadable_block_statuses(
    *,
    requested_names: list[str] | None,
    registrations: list[PromptBlockRegistration],
    preloadable_registrations: list[PromptBlockRegistration],
    prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if requested_names is None:
        return []

    found = {reg.name: reg for reg in registrations}
    preloadable = {reg.name for reg in preloadable_registrations}
    unique_names = list(dict.fromkeys(requested_names))
    return [
        {
            **_registration_metadata(found[name], prompt_block_overrides=prompt_block_overrides),
            "status": "not_preloadable",
            "content_included": False,
            "content_redacted": False,
            "content_length": 0,
        }
        for name in unique_names
        if name in found and name not in preloadable
    ]


async def _bind_context_block_runtime(
    *,
    agent: Agent,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    request: ContextBlocksBuildRequest,
) -> None:
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    user_settings = await _load_user_settings(current_user.auth0_user_id)
    personalization_data = _extract_personalization(user_settings) if agent.name == MAIN_AGENT_NAME else None
    if personalization_data is not None:
        set_personalization(personalization_data)

    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)
    if request.skills is not None:
        set_skills(request.skills)
    if request.artifacts is not None:
        set_artifacts(request.artifacts)
    if request.knowledge_bases is not None:
        set_knowledge_bases(request.knowledge_bases)


async def _build_one_block(
    *,
    agent_name: str,
    registration: PromptBlockRegistration,
    include_content: bool,
    prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    metadata = _registration_metadata(registration, prompt_block_overrides=prompt_block_overrides)
    try:
        rendered = await asyncio.wait_for(
            prompt_block_registry.build_blocks(
                agent_name,
                tier="session",
                names=[registration.name],
                metadata_overrides=prompt_block_overrides,
                raise_on_error=True,
            ),
            timeout=_BLOCK_BUILD_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        logger.warning(f"Context block '{registration.name}' timed out after {_BLOCK_BUILD_TIMEOUT_SEC:.1f}s")
        return {
            **metadata,
            "status": "timeout",
            "content_included": False,
            "content_redacted": False,
            "content_length": 0,
        }
    except Exception as e:  # noqa: BLE001 — per-block status should survive partial failure
        logger.warning(f"Context block '{registration.name}' failed: {e}", exc_info=True)
        return {
            **metadata,
            "status": "error",
            "error": type(e).__name__,
            "content_included": False,
            "content_redacted": False,
            "content_length": 0,
        }

    content = rendered.get(registration.name) if isinstance(rendered, dict) else None
    if not isinstance(content, str) or not content.strip():
        return {
            **metadata,
            "status": "empty",
            "content_included": False,
            "content_redacted": False,
            "content_length": 0,
        }

    block = {
        **metadata,
        "status": "ok",
        "content_included": include_content,
        "content_redacted": not include_content,
        "content_length": len(content),
    }
    if include_content:
        block["content"] = content
    return block


async def _build_session_block_statuses(
    *,
    agent_name: str,
    registrations: list[PromptBlockRegistration],
    include_content: bool,
    prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not registrations:
        return []
    return await asyncio.gather(
        *(
            _build_one_block(
                agent_name=agent_name,
                registration=registration,
                include_content=include_content,
                prompt_block_overrides=prompt_block_overrides,
            )
            for registration in registrations
        )
    )


def _overall_status(blocks: list[dict[str, Any]]) -> str:
    problem_statuses = {"error", "timeout", "not_found"}
    return "partial" if any(block.get("status") in problem_statuses for block in blocks) else "ok"


async def _build_context_blocks_response(
    *,
    agent_id: str,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    request: ContextBlocksBuildRequest,
    preload_only: bool = False,
) -> dict[str, Any]:
    agent = await get_agent_by_id(agent_id)
    prompt_block_overrides = dynamic_prompt_block_overrides(
        await load_db_prompt_blocks(agent.name, include_disabled=True)
    )
    await _bind_context_block_runtime(
        agent=agent,
        current_user=current_user,
        credentials=credentials,
        request=request,
    )

    registrations = _session_registrations(
        agent.name,
        names=request.names,
        prompt_block_overrides=prompt_block_overrides,
    )
    missing_status_registrations = registrations
    non_preloadable_statuses: list[dict[str, Any]] = []
    if preload_only:
        preloadable_registrations = [
            registration
            for registration in registrations
            if prompt_block_is_preloadable(registration, _override_for(registration, prompt_block_overrides))
        ]
        non_preloadable_statuses = _non_preloadable_block_statuses(
            requested_names=request.names,
            registrations=registrations,
            preloadable_registrations=preloadable_registrations,
            prompt_block_overrides=prompt_block_overrides,
        )
        registrations = preloadable_registrations
    blocks = await _build_session_block_statuses(
        agent_name=agent.name,
        registrations=registrations,
        include_content=request.include_content,
        prompt_block_overrides=prompt_block_overrides,
    )
    blocks.extend(non_preloadable_statuses)
    blocks.extend(_missing_block_statuses(requested_names=request.names, registrations=missing_status_registrations))

    return {
        "status": _overall_status(blocks),
        "agent_id": agent_id,
        "agent_name": agent.name,
        "tier": "session",
        "preloadable_only": preload_only,
        "include_content": request.include_content,
        "blocks": blocks,
    }


@router.get(
    "/{id}/context/blocks",
    summary="List Context Blocks",
    dependencies=[Depends(get_current_user)],
)
async def list_context_blocks(
    id: str = Path(..., description="The agent ID"),
    include_content: Annotated[
        bool,
        Query(description="Include static session block content when available."),
    ] = False,
):
    """List registered session context blocks for an agent."""
    agent = await get_agent_by_id(id)
    prompt_block_overrides = dynamic_prompt_block_overrides(
        await load_db_prompt_blocks(agent.name, include_disabled=True)
    )
    registrations = _session_registrations(agent.name, prompt_block_overrides=prompt_block_overrides)
    return {
        "agent_id": id,
        "agent_name": agent.name,
        "tier": "session",
        "include_content": include_content,
        "blocks": [
            _registration_metadata(
                registration,
                include_static_content=include_content,
                prompt_block_overrides=prompt_block_overrides,
            )
            for registration in registrations
        ],
    }


@router.post("/{id}/context/blocks/build", summary="Build Context Blocks")
async def build_context_blocks(
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    request: ContextBlocksBuildRequest | None = Body(default=None),
):
    """Build session context blocks for an agent.

    Requires authentication so context blocks can access tenant-scoped data
    (CRM, tasks, memory, etc.) via the bearer token.
    """
    return await _build_context_blocks_response(
        agent_id=id,
        current_user=current_user,
        credentials=credentials,
        request=request or ContextBlocksBuildRequest(),
    )


@router.post(
    "/{id}/context/preload",
    summary="Preload Context Blocks",
    operation_id="preload_agent_context_blocks",
)
async def preload_context_blocks(
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    request: ContextBlocksBuildRequest | None = Body(default=None),
):
    """Preload cacheable conversation context blocks for an agent with per-block status."""
    return await _build_context_blocks_response(
        agent_id=id,
        current_user=current_user,
        credentials=credentials,
        request=request or ContextBlocksBuildRequest(),
        preload_only=True,
    )
