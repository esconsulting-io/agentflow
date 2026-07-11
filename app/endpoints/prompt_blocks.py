"""First-class prompt block management endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Path
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from config.settings import MAIN_AGENT_NAME
from framework.agents.agent_factory import AgentFactory
from framework.context.tool_context import set_agent_id, set_agent_name
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.prompts.agent_targets import validate_agent_execution_role
from framework.prompts.block_registry import (
    default_prompt_block_message,
    default_prompt_block_mode,
    invalidate_prompt_block_cache,
    prompt_block_registry,
    resolve_prompt_block_placement,
    validate_prompt_block_agents,
    validate_prompt_block_name,
    validate_prompt_block_placement,
    validate_prompt_mode,
    validate_prompt_tags,
    wrap_prompt_block,
)
from framework.prompts.db_blocks import (
    invalidate_db_prompt_block_rows_cache,
    prompt_block_data_to_dict,
)
from framework.prompts.errors import PromptBlockContractError

logger = get_logger()
router = APIRouter(tags=["prompt-blocks"])

_PREVIEW_TIMEOUT_SEC = 8.0
_NULLABLE_UPDATE_FIELDS = frozenset({"order", "ttl", "body", "content"})
_ADMIN_DETAIL = "This endpoint requires a tenant admin principal."
_ERROR_CODE_HEADER = "x-agentflow-error-code"
_PROMPT_BLOCK_ALREADY_EXISTS_CODE = "prompt_block_already_exists"


def _validate_agent_names(value: Any, *, allow_empty: bool = False) -> list[str]:
    AgentFactory.ensure_implementations_registered()
    return validate_prompt_block_agents(
        value,
        known_agent_names=AgentFactory.list_implementations(),
        allow_empty=allow_empty,
    )


class PromptBlockCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    message: Literal["system", "user"] | None = None
    type: Literal["static"] = "static"
    mode: Literal["cached", "real_time"] | None = None
    scope: Literal["conversation", "turn"] | None = None
    tags: list[str] = Field(default_factory=list)
    order: int | None = None
    ttl: int | None = Field(default=None, ge=1, le=3600)
    agents: list[str] | None = None
    body: str
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return validate_prompt_block_name(value)

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, value: list[str]) -> list[str]:
        return validate_prompt_tags(value)

    @field_validator("agents", mode="before")
    @classmethod
    def validate_agents(cls, value: Any) -> list[str]:
        if value is None:
            raise ValueError("agents cannot be null; omit agents to target all agents")
        return _validate_agent_names(value)

    @field_validator("description", "body")
    @classmethod
    def validate_strings(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("value must be a string")
        return value

    @model_validator(mode="after")
    def apply_defaults(self) -> PromptBlockCreateRequest:
        if self.scope is None:
            self.scope = "conversation"
        if self.message is None:
            self.message = default_prompt_block_message(self.scope)
        validate_prompt_block_placement(scope=self.scope, message=self.message, block_name=self.name)
        self.mode = validate_prompt_mode(self.mode, default=default_prompt_block_mode(self.scope))
        return self


class PromptBlockUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    message: Literal["system", "user"] | None = None
    type: Literal["static", "dynamic"] | None = None
    mode: Literal["cached", "real_time"] | None = None
    scope: Literal["conversation", "turn"] | None = None
    tags: list[str] | None = None
    order: int | None = None
    ttl: int | None = Field(default=None, ge=1, le=3600)
    agents: list[str] | None = None
    content: str | None = None
    body: str | None = None
    enabled: bool | None = None

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, value: list[str] | None) -> list[str] | None:
        return validate_prompt_tags(value) if value is not None else None

    @field_validator("agents", mode="before")
    @classmethod
    def validate_agents(cls, value: Any) -> list[str] | None:
        return _validate_agent_names(value, allow_empty=True) if value is not None else None

    @field_validator("description", "content", "body")
    @classmethod
    def validate_optional_strings(cls, value: str | None) -> str | None:
        if value is not None and not isinstance(value, str):
            raise ValueError("value must be a string")
        return value

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, value: str | None) -> str | None:
        return validate_prompt_mode(value, default="cached") if value is not None else None

    @model_validator(mode="after")
    def validate_placement(self) -> PromptBlockUpdateRequest:
        if self.scope is not None and self.message is not None:
            validate_prompt_block_placement(scope=self.scope, message=self.message)
        return self


class PromptBlockPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_name: str = MAIN_AGENT_NAME
    body: str | None = None

    @field_validator("agent_name", mode="before")
    @classmethod
    def validate_agent_name(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("agent_name must be a string")
        if not value or not value.strip():
            raise ValueError("agent_name cannot be blank")
        if value != value.strip():
            raise ValueError("agent_name cannot contain leading or trailing whitespace")
        return value


def _registry_block_to_dict(name: str, *, include_body: bool = False) -> dict[str, Any] | None:
    reg = prompt_block_registry.get_block(name)
    if reg is None:
        return None
    data: dict[str, Any] = {
        "name": reg.name,
        "description": reg.description,
        "message": reg.message,
        "type": reg.block_type,
        "mode": reg.mode,
        "scope": reg.scope,
        "tags": reg.tags,
        "order": reg.order,
        "ttl": reg.ttl,
        "agents": reg.agents,
        "enabled": reg.enabled,
        "created_by": None,
        "created_at": None,
        "updated_at": None,
    }
    if include_body and reg.content is not None:
        data["body"] = reg.content
    return data


def _require_registry_block_dict(name: str, *, include_body: bool = False) -> dict[str, Any]:
    data = _registry_block_to_dict(name, include_body=include_body)
    if data is None:
        raise RuntimeError(f"Code-managed prompt block {name!r} is no longer registered")
    return data


def _merge_registry_block_override(registry_block: dict[str, Any], override: dict[str, Any] | None) -> dict[str, Any]:
    if not override:
        return registry_block
    merged = dict(registry_block)
    for key in (
        "description",
        "type",
        "message",
        "mode",
        "scope",
        "tags",
        "order",
        "ttl",
        "agents",
        "enabled",
        "created_by",
        "created_at",
        "updated_at",
        "content",
        "body",
    ):
        if key in override:
            merged[key] = override[key]
    return merged


def _validated_update_payload(request: PromptBlockUpdateRequest) -> dict[str, Any]:
    updates = request.model_dump(exclude_unset=True)
    if "content" in updates and "body" in updates:
        raise HTTPException(status_code=400, detail="Use either 'content' or 'body', not both")
    if "content" in updates:
        updates["body"] = updates.pop("content")
    for key, value in updates.items():
        if value is None and key not in _NULLABLE_UPDATE_FIELDS:
            raise HTTPException(status_code=400, detail=f"Prompt block field {key!r} cannot be null")
    return updates


def _resolve_prompt_block_metadata(
    block_name: str,
    updates: dict[str, Any],
    *,
    default_message: str | None,
    default_mode: str | None,
    default_scope: str | None,
) -> tuple[str, str, str]:
    placement = resolve_prompt_block_placement(
        block_name=block_name,
        updates=updates,
        default_message=default_message,
        default_mode=default_mode,
        default_scope=default_scope,
    )
    return placement.message, placement.mode, placement.scope


def _updates_with_resolved_prompt_block_metadata(
    block_name: str,
    updates: dict[str, Any],
    *,
    default_message: str | None,
    default_mode: str | None,
    default_scope: str | None,
) -> dict[str, Any]:
    if not {"message", "mode", "scope"} & set(updates):
        return updates
    message, mode, scope = _resolve_prompt_block_metadata(
        block_name,
        updates,
        default_message=default_message,
        default_mode=default_mode,
        default_scope=default_scope,
    )
    return {**updates, "message": message, "mode": mode, "scope": scope}


def _updates_with_resolved_prompt_block_metadata_or_400(
    block_name: str,
    updates: dict[str, Any],
    *,
    default_message: str | None,
    default_mode: str | None,
    default_scope: str | None,
) -> dict[str, Any]:
    try:
        return _updates_with_resolved_prompt_block_metadata(
            block_name,
            updates,
            default_message=default_message,
            default_mode=default_mode,
            default_scope=default_scope,
        )
    except PromptBlockContractError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _resolve_prompt_block_metadata_or_400(
    block_name: str,
    updates: dict[str, Any],
    *,
    default_message: str | None,
    default_mode: str | None,
    default_scope: str | None,
) -> tuple[str, str, str]:
    try:
        return _resolve_prompt_block_metadata(
            block_name,
            updates,
            default_message=default_message,
            default_mode=default_mode,
            default_scope=default_scope,
        )
    except PromptBlockContractError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validate_body_payload(block_name: str, updates: dict[str, Any]) -> None:
    body = updates.get("body")
    if isinstance(body, str):
        try:
            wrap_prompt_block(block_name, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


def _prompt_block_already_exists(name: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=f"Prompt block {name!r} already exists",
        headers={_ERROR_CODE_HEADER: _PROMPT_BLOCK_ALREADY_EXISTS_CODE},
    )


def _create_static_prompt_block_payload(request: PromptBlockCreateRequest, reg: Any | None) -> dict[str, Any]:
    if reg is None:
        return {
            "description": request.description,
            "message": request.message,
            "block_type": request.type,
            "mode": request.mode,
            "scope": request.scope,
            "tags": request.tags,
            "order": request.order,
            "ttl": request.ttl,
            "agents": [] if request.agents is None else request.agents,
            "body": request.body,
            "enabled": request.enabled,
        }

    provided = request.model_fields_set

    def field_value(field_name: str, registry_value: Any) -> Any:
        return getattr(request, field_name) if field_name in provided else registry_value

    tags = field_value("tags", reg.tags)
    agents = field_value("agents", reg.agents)

    message, mode, scope = _resolve_prompt_block_metadata_or_400(
        request.name,
        {key: getattr(request, key) for key in ("message", "mode", "scope") if key in provided},
        default_message=reg.message,
        default_mode=reg.mode,
        default_scope=reg.scope,
    )

    return {
        "description": field_value("description", reg.description),
        "message": message,
        "block_type": "static",
        "mode": mode,
        "scope": scope,
        "tags": list(tags),
        "order": field_value("order", reg.order),
        "ttl": field_value("ttl", reg.ttl),
        "agents": list(agents),
        "body": request.body,
        "enabled": field_value("enabled", reg.enabled),
    }


def _all_registry_block_dicts() -> list[dict[str, Any]]:
    return [
        data
        for reg in sorted(
            prompt_block_registry.get_all_blocks(),
            key=lambda item: (item.order if item.order is not None else 10_000, item.name),
        )
        if (data := _registry_block_to_dict(reg.name)) is not None
    ]


async def _db_prompt_block(name: str):
    db = await get_database()
    return await db.get_prompt_block(name)


async def _bind_preview_agent_context(agent_name: str, db: Any) -> str:
    agent = await db.get_agent_by_name(agent_name)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_name!r} not found")
    role = validate_agent_execution_role(getattr(agent, "role", None))
    if role is None:
        raise HTTPException(status_code=500, detail=f"Agent {agent_name!r} has no execution role")
    agent_id = getattr(agent, "id", None)
    if agent_id:
        set_agent_id(str(agent_id))
    set_agent_name(agent_name)
    return role


async def _require_prompt_block_admin(
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    await require_tenant_admin_principal(current_principal, detail=_ADMIN_DETAIL)
    return current_principal


async def _invalidate_prompt_block_row_state(block_name: str, current_user: AuthenticatedPrincipal) -> None:
    await invalidate_db_prompt_block_rows_cache(current_user.tenant_name)
    invalidate_prompt_block_cache(block_name, tenant_id=current_user.tenant_name)


@asynccontextmanager
async def _prompt_block_row_mutation(block_name: str, current_user: AuthenticatedPrincipal) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await _invalidate_prompt_block_row_state(block_name, current_user)


@router.get("/prompt-blocks")
async def list_prompt_blocks(
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_block_admin),
) -> dict[str, list[dict[str, Any]]]:
    """List code-registered and DB-backed prompt blocks."""
    db = await get_database()
    db_rows = await db.list_prompt_blocks()
    db_by_name = {row.name: prompt_block_data_to_dict(row, include_body=False) for row in db_rows}
    registry_blocks = [
        _merge_registry_block_override(block, db_by_name.get(block["name"])) for block in _all_registry_block_dicts()
    ]
    seen = {block["name"] for block in registry_blocks}
    db_blocks = [prompt_block_data_to_dict(row, include_body=False) for row in db_rows if row.name not in seen]
    blocks = sorted(
        [*registry_blocks, *db_blocks],
        key=lambda block: (block.get("order") if block.get("order") is not None else 10_000, block["name"]),
    )
    return {"blocks": blocks}


@router.post("/prompt-blocks", status_code=201)
async def create_prompt_block(
    request: PromptBlockCreateRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_block_admin),
) -> dict[str, Any]:
    """Create a DB-backed static prompt block or tenant override for a code-managed static block."""
    reg = prompt_block_registry.get_block(request.name)
    if reg is not None and not (reg.block_type == "static" and request.type == "static"):
        raise HTTPException(status_code=409, detail=f"Prompt block {request.name!r} is code-managed")
    db = await get_database()
    existing = await db.get_prompt_block(request.name)
    if existing is not None:
        raise _prompt_block_already_exists(request.name)
    payload = _create_static_prompt_block_payload(request, reg)
    _validate_body_payload(request.name, {"body": payload["body"]})
    try:
        async with _prompt_block_row_mutation(request.name, current_user):
            row = await db.create_prompt_block(
                name=request.name,
                description=payload["description"],
                message=payload["message"],
                block_type=payload["block_type"],
                mode=payload["mode"],
                scope=payload["scope"],
                tags=payload["tags"],
                order=payload["order"],
                ttl=payload["ttl"],
                agents=payload["agents"],
                body=payload["body"],
                enabled=payload["enabled"],
                created_by_user_id=current_user.user_id,
            )
    except IntegrityError as exc:
        raise _prompt_block_already_exists(request.name) from exc
    except SQLAlchemyError as exc:
        logger.error(f"Failed to create prompt block {request.name!r}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create prompt block") from exc
    return prompt_block_data_to_dict(row, include_body=True)


@router.get("/prompt-blocks/{name}")
async def get_prompt_block(
    name: str = Path(...),
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_block_admin),
) -> dict[str, Any]:
    """Fetch prompt block metadata and static body when available."""
    block_name = validate_prompt_block_name(name)
    db_row = await _db_prompt_block(block_name)
    registry_block = _registry_block_to_dict(block_name, include_body=True)
    if registry_block is not None:
        override = prompt_block_data_to_dict(db_row, include_body=True) if db_row is not None else None
        return _merge_registry_block_override(registry_block, override)
    if db_row is not None:
        return prompt_block_data_to_dict(db_row, include_body=True)
    raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")


@router.patch("/prompt-blocks/{name}")
async def update_prompt_block(
    name: str,
    request: PromptBlockUpdateRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_block_admin),
) -> dict[str, Any]:
    """Update a DB-backed static block, static override, or code-managed dynamic metadata."""
    block_name = validate_prompt_block_name(name)
    updates = _validated_update_payload(request)
    _validate_body_payload(block_name, updates)
    reg = prompt_block_registry.get_block(block_name)
    if reg is not None:
        db = await get_database()
        existing = await db.get_prompt_block(block_name)
        if reg.block_type == "static":
            if updates.get("type") not in (None, "static"):
                raise HTTPException(status_code=400, detail="Code-managed static prompt block overrides must be static")
            if updates.get("body") is None and "body" in updates:
                raise HTTPException(status_code=400, detail="Static prompt block overrides require body content")
            if not updates and existing is None:
                return _require_registry_block_dict(block_name, include_body=True)
            if existing is None:
                message, mode, scope = _resolve_prompt_block_metadata_or_400(
                    block_name,
                    updates,
                    default_message=reg.message,
                    default_mode=reg.mode,
                    default_scope=reg.scope,
                )
                body = updates.get("body") if isinstance(updates.get("body"), str) else reg.content
                if body is None:
                    raise HTTPException(status_code=400, detail="Static prompt block overrides require body content")
                async with _prompt_block_row_mutation(block_name, current_user):
                    row = await db.create_prompt_block(
                        name=block_name,
                        description=updates.get("description", reg.description),
                        message=message,
                        block_type="static",
                        mode=mode,
                        scope=scope,
                        tags=updates.get("tags", reg.tags),
                        order=updates.get("order", reg.order),
                        ttl=updates.get("ttl", reg.ttl),
                        agents=updates.get("agents", reg.agents),
                        body=body,
                        enabled=updates.get("enabled", reg.enabled),
                        created_by_user_id=current_user.user_id,
                    )
            else:
                if existing.type != "static":
                    raise HTTPException(status_code=400, detail="Static prompt block overrides must remain static")
                updates = _updates_with_resolved_prompt_block_metadata_or_400(
                    block_name,
                    updates,
                    default_message=existing.message,
                    default_mode=existing.mode,
                    default_scope=existing.scope,
                )
                async with _prompt_block_row_mutation(block_name, current_user):
                    row = await db.update_prompt_block(block_name, updates)
                if row is None:
                    raise HTTPException(status_code=404, detail=f"Prompt block override {block_name!r} not found")
            registry_block = _require_registry_block_dict(block_name, include_body=True)
            return _merge_registry_block_override(
                registry_block,
                prompt_block_data_to_dict(row, include_body=True),
            )
        if updates.get("type") not in (None, "dynamic"):
            raise HTTPException(status_code=400, detail="Code-managed dynamic prompt blocks must remain dynamic")
        metadata_updates = {key: value for key, value in updates.items() if key != "type"}
        if not metadata_updates:
            registry_block = _require_registry_block_dict(block_name, include_body=True)
            override = prompt_block_data_to_dict(existing, include_body=False) if existing is not None else None
            return _merge_registry_block_override(registry_block, override)
        updates = {**metadata_updates, "type": "dynamic"}
        if existing is None:
            message, mode, scope = _resolve_prompt_block_metadata_or_400(
                block_name,
                updates,
                default_message=reg.message,
                default_mode=reg.mode,
                default_scope=reg.scope,
            )
            async with _prompt_block_row_mutation(block_name, current_user):
                row = await db.create_prompt_block(
                    name=block_name,
                    description=updates.get("description", reg.description),
                    message=message,
                    block_type="dynamic",
                    mode=mode,
                    scope=scope,
                    tags=updates.get("tags", reg.tags),
                    order=updates.get("order", reg.order),
                    ttl=updates.get("ttl", reg.ttl),
                    agents=updates.get("agents", reg.agents),
                    body=updates.get("body"),
                    enabled=updates.get("enabled", reg.enabled),
                    created_by_user_id=current_user.user_id,
                )
        else:
            updates = _updates_with_resolved_prompt_block_metadata_or_400(
                block_name,
                updates,
                default_message=existing.message,
                default_mode=existing.mode,
                default_scope=existing.scope,
            )
            async with _prompt_block_row_mutation(block_name, current_user):
                row = await db.update_prompt_block(block_name, updates)
            if row is None:
                raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")
        registry_block = _require_registry_block_dict(block_name, include_body=True)
        return _merge_registry_block_override(
            registry_block,
            prompt_block_data_to_dict(row, include_body=True) if row is not None else None,
        )
    if "type" in updates and updates["type"] != "static":
        raise HTTPException(status_code=400, detail="Only static prompt blocks can be stored through this API")
    if updates.get("body") is None and "body" in updates:
        raise HTTPException(status_code=400, detail="Static prompt blocks require body content")
    db = await get_database()
    existing = await db.get_prompt_block(block_name)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")
    if existing.type != "static":
        raise HTTPException(status_code=400, detail="Dynamic prompt blocks require a local code registration")
    updates = _updates_with_resolved_prompt_block_metadata_or_400(
        block_name,
        updates,
        default_message=existing.message,
        default_mode=existing.mode,
        default_scope=existing.scope,
    )
    async with _prompt_block_row_mutation(block_name, current_user):
        row = await db.update_prompt_block(block_name, updates)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")
    return prompt_block_data_to_dict(row, include_body=True)


@router.post("/prompt-blocks/{name}/override/revert")
async def revert_prompt_block_override(
    name: str,
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_block_admin),
) -> dict[str, Any]:
    """Restore the one previous prompt-block override snapshot."""
    block_name = validate_prompt_block_name(name)
    db = await get_database()
    existing = await db.get_prompt_block(block_name)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Prompt block override {block_name!r} not found")
    if not isinstance(existing.previous, dict):
        raise HTTPException(status_code=409, detail=f"Prompt block override {block_name!r} has no previous snapshot")
    try:
        updates = _validated_update_payload(PromptBlockUpdateRequest.model_validate(existing.previous))
        updates = _updates_with_resolved_prompt_block_metadata(
            block_name,
            updates,
            default_message=existing.message,
            default_mode=existing.mode,
            default_scope=existing.scope,
        )
    except (ValidationError, PromptBlockContractError) as exc:
        raise HTTPException(status_code=409, detail="Previous prompt block snapshot is malformed") from exc
    except HTTPException as exc:
        if exc.status_code == 400:
            raise HTTPException(status_code=409, detail="Previous prompt block snapshot is malformed") from exc
        raise
    _validate_body_payload(block_name, updates)
    if updates.get("type") == "static" and updates.get("body") is None:
        raise HTTPException(status_code=409, detail="Previous static prompt block snapshot is missing body content")
    async with _prompt_block_row_mutation(block_name, current_user):
        row = await db.update_prompt_block(block_name, updates)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Prompt block override {block_name!r} not found")
    registry_block = _registry_block_to_dict(block_name, include_body=True)
    if registry_block is not None:
        return _merge_registry_block_override(registry_block, prompt_block_data_to_dict(row, include_body=True))
    return prompt_block_data_to_dict(row, include_body=True)


@router.delete("/prompt-blocks/{name}")
async def delete_prompt_block(
    name: str,
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_block_admin),
) -> dict[str, Any]:
    """Delete a DB-backed static block or tenant override row."""
    block_name = validate_prompt_block_name(name)
    db = await get_database()
    reg = prompt_block_registry.get_block(block_name)
    db_row = await db.get_prompt_block(block_name)
    if reg is not None and db_row is None:
        raise HTTPException(status_code=400, detail="Code-managed prompt blocks cannot be deleted through the API")
    async with _prompt_block_row_mutation(block_name, _current_user):
        deleted = await db.delete_prompt_block(block_name)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")
    return {"deleted": True, "name": block_name}


@router.post("/prompt-blocks/{name}/preview")
async def preview_prompt_block(
    name: str,
    request: PromptBlockPreviewRequest = Body(default_factory=PromptBlockPreviewRequest),
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_block_admin),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    """Preview one static or local dynamic prompt block."""
    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    block_name = validate_prompt_block_name(name)
    preview_agent_name = request.agent_name
    db = await get_database()
    preview_role = await _bind_preview_agent_context(preview_agent_name, db)
    db_row = await db.get_prompt_block(block_name)
    if db_row is not None and db_row.type == "static":
        body = request.body if request.body is not None else db_row.body
        try:
            wrapped = wrap_prompt_block(block_name, body)
        except ValueError as exc:
            return {"name": block_name, "status": "error", "error": str(exc), "wrapped": ""}
        return {"name": block_name, "status": "ok" if wrapped else "empty", "body": body, "wrapped": wrapped}

    reg = prompt_block_registry.get_block(block_name)
    if reg is None:
        raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")
    if reg.content is not None and reg.builder is None:
        body = request.body if request.body is not None else reg.content
        try:
            wrapped = wrap_prompt_block(block_name, body)
        except ValueError as exc:
            return {"name": block_name, "status": "error", "error": str(exc), "wrapped": ""}
        return {"name": block_name, "status": "ok" if wrapped else "empty", "body": body, "wrapped": wrapped}

    try:
        metadata_overrides = (
            {block_name: prompt_block_data_to_dict(db_row, include_body=True)}
            if db_row is not None and db_row.type == "dynamic"
            else None
        )
        built = await asyncio.wait_for(
            prompt_block_registry.build_blocks(
                preview_agent_name,
                role=preview_role,
                names=[block_name],
                metadata_overrides=metadata_overrides,
                raise_on_error=True,
            ),
            timeout=_PREVIEW_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        return {"name": block_name, "status": "timeout", "wrapped": ""}
    except Exception as exc:  # noqa: BLE001 - preview should expose render status
        return {"name": block_name, "status": "error", "error": str(exc), "wrapped": ""}
    wrapped = built.get(block_name, "")
    return {"name": block_name, "status": "ok" if wrapped else "empty", "wrapped": wrapped}


@router.post("/prompt-blocks/{name}/invalidate-cache")
async def invalidate_prompt_block(
    name: str,
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_block_admin),
) -> dict[str, Any]:
    """Clear cached output for a local dynamic prompt block."""
    block_name = validate_prompt_block_name(name)
    evicted = invalidate_prompt_block_cache(block_name, tenant_id=current_user.tenant_name)
    return {"name": block_name, "evicted": evicted}
