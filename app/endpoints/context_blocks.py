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
from framework.agents.agent import Agent
from framework.context.tool_context import (
    set_agent_id,
    set_artifacts,
    set_knowledge_bases,
    set_personalization,
    set_skills,
)
from framework.execution.request_preparation import _extract_personalization, _load_user_settings
from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_registry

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


def _registration_sort_key(reg: PromptBlockRegistration) -> tuple[int, str]:
    return (reg.order if reg.order is not None else 10_000, reg.name)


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
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "name": reg.name,
        "description": reg.description,
        "tier": reg.tier,
        "category": reg.category,
        "agents": list(reg.agents),
        "ttl": reg.ttl,
        "order": reg.order,
        "configurable": reg.configurable,
        "type": _block_type(reg),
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


def _session_registrations(agent_name: str, names: list[str] | None = None) -> list[PromptBlockRegistration]:
    registrations = prompt_block_registry.list(agent_name, tier="session", renderable_only=True)
    registrations.sort(key=_registration_sort_key)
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


async def _bind_context_block_runtime(
    *,
    agent: Agent,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    request: ContextBlocksBuildRequest,
) -> None:
    set_request_tool_context(current_user=current_user, credentials=credentials)
    user_settings = await _load_user_settings(current_user.auth0_user_id)
    personalization_data = _extract_personalization(user_settings)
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
) -> dict[str, Any]:
    metadata = _registration_metadata(registration)
    try:
        rendered = await asyncio.wait_for(
            prompt_block_registry.build_blocks(
                agent_name,
                tier="session",
                names=[registration.name],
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
) -> list[dict[str, Any]]:
    if not registrations:
        return []
    return await asyncio.gather(
        *(
            _build_one_block(
                agent_name=agent_name,
                registration=registration,
                include_content=include_content,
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
) -> dict[str, Any]:
    agent = await get_agent_by_id(agent_id)
    await _bind_context_block_runtime(
        agent=agent,
        current_user=current_user,
        credentials=credentials,
        request=request,
    )

    registrations = _session_registrations(agent.name, names=request.names)
    blocks = await _build_session_block_statuses(
        agent_name=agent.name,
        registrations=registrations,
        include_content=request.include_content,
    )
    blocks.extend(_missing_block_statuses(requested_names=request.names, registrations=registrations))

    return {
        "status": _overall_status(blocks),
        "agent_id": agent_id,
        "agent_name": agent.name,
        "tier": "session",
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
    registrations = _session_registrations(agent.name)
    return {
        "agent_id": id,
        "agent_name": agent.name,
        "tier": "session",
        "include_content": include_content,
        "blocks": [
            _registration_metadata(registration, include_static_content=include_content)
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


@router.post("/{id}/context/warm", summary="Warm Context Blocks")
async def warm_context_blocks(
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    request: ContextBlocksBuildRequest | None = Body(default=None),
):
    """Pre-warm session context blocks for an agent with per-block status."""
    return await _build_context_blocks_response(
        agent_id=id,
        current_user=current_user,
        credentials=credentials,
        request=request or ContextBlocksBuildRequest(),
    )
