"""First-class prompt block management endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.prompt_block_scope import bind_prompt_block_scope
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from config.settings import MAIN_AGENT_NAME
from framework.agents.agent_factory import AgentFactory
from framework.context.tool_context import set_agent_id, set_agent_name
from framework.database.base import PromptBlockData, PromptBlockReferenced, PromptRevisionConflict
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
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
from framework.prompts.scope_policy import can_manage_prompt_block, can_read_prompt_block, selected_block_owner
from framework.prompts.user_templates import validate_user_prompt_template
from framework.services.admin_audit_log_service import record_audit_event

logger = get_logger()
router = APIRouter(tags=["prompt-blocks"])

_PREVIEW_TIMEOUT_SEC = 8.0
_NULLABLE_UPDATE_FIELDS = frozenset({"order", "ttl", "body", "content"})
_ADMIN_DETAIL = "This endpoint requires a tenant admin principal."
_ERROR_CODE_HEADER = "x-agentflow-error-code"
_PROMPT_BLOCK_ALREADY_EXISTS_CODE = "prompt_block_already_exists"


def _parse_revision_query(value: Any) -> Any:
    # URL query values are text. Decode only canonical positive integer text,
    # then retain strict integer validation for all other input types.
    if isinstance(value, str) and value.isascii() and value.isdecimal() and not value.startswith("0"):
        return int(value)
    return value


PromptBlockRevisionQuery = Annotated[int, Query(ge=1, strict=True), BeforeValidator(_parse_revision_query)]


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
    type: Literal["static", "dynamic"] = "static"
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
    expected_revision: int | None = Field(default=None, ge=1, strict=True)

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
        "revision",
        "owner_scope",
        "id",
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
    updates.pop("expected_revision", None)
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


def _validate_body_payload(block_name: str, updates: dict[str, Any], *, block_type: str | None = None) -> None:
    body = updates.get("body")
    if isinstance(body, str):
        try:
            wrap_prompt_block(block_name, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if block_type == "dynamic":
            try:
                validate_user_prompt_template(body)
            except PromptBlockContractError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc


def _prompt_block_already_exists(name: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=f"Prompt block {name!r} already exists",
        headers={_ERROR_CODE_HEADER: _PROMPT_BLOCK_ALREADY_EXISTS_CODE},
    )


def _require_first_override_expected_revision(block_name: str, expected_revision: int | None) -> None:
    """CAS for creating the first override row of a code-managed block.

    The registry-merged catalog view is the implicit revision-1 baseline and
    the created row is persisted at revision 1, so a client that CASes on
    what it sees sends 1; any other revision is stale.
    """
    if expected_revision is not None and expected_revision != 1:
        raise _prompt_block_revision_conflict(block_name, None)


def _prompt_block_revision_conflict(
    name: str,
    current_revision: int | None,
    *,
    last_updated: Any = None,
    updated_by: str | None = None,
) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "prompt_block_revision_conflict",
            "message": "Prompt block revision conflict",
            "resource_id": name,
            "current_revision": current_revision,
            "last_updated": last_updated.isoformat() if last_updated is not None else None,
            "updated_by": updated_by,
        },
    )


async def _update_prompt_block_or_conflict(
    db: Any,
    block_name: str,
    updates: dict[str, Any],
    *,
    expected_revision: int | None,
) -> Any:
    """Run a CAS block update; a conflict or a concurrently deleted row maps to 409."""
    try:
        row = await db.update_prompt_block(
            block_name,
            updates,
            expected_revision=expected_revision,
            require_revision_on_update=True,
        )
    except PromptRevisionConflict as exc:
        raise _prompt_block_revision_conflict(
            block_name,
            exc.current_revision,
            last_updated=exc.last_updated,
            updated_by=exc.updated_by,
        ) from exc
    if row is None:
        raise _prompt_block_revision_conflict(block_name, None)
    return row


def _create_prompt_block_payload(request: PromptBlockCreateRequest, reg: Any | None) -> dict[str, Any]:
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


async def _db_prompt_block(name: str, owner_agent_id: str | None = None):
    db = await get_database()
    return (
        await db.get_prompt_block(name, owner_agent_id=owner_agent_id)
        if owner_agent_id is not None
        else await db.get_prompt_block(name)
    )


async def _bind_preview_agent_context(agent_name: str, db: Any) -> None:
    agent = await db.get_agent_by_name(agent_name)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_name!r} not found")
    agent_id = getattr(agent, "id", None)
    if agent_id:
        set_agent_id(str(agent_id))
    set_agent_name(agent_name)


async def _require_prompt_block_admin(
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    await require_tenant_admin_principal(current_principal, detail=_ADMIN_DETAIL)
    return current_principal


async def _require_scoped_prompt_block_admin(
    request: Request,
    current_user: Annotated[AuthenticatedPrincipal, Depends(_require_prompt_block_admin)],
) -> AuthenticatedPrincipal:
    return await bind_prompt_block_scope(request, current_user)


async def _invalidate_prompt_block_row_state(block_name: str, current_user: AuthenticatedPrincipal) -> None:
    await invalidate_db_prompt_block_rows_cache(current_user.tenant_name)
    invalidate_prompt_block_cache(block_name, tenant_id=current_user.tenant_name)


@asynccontextmanager
async def _prompt_block_row_mutation(block_name: str, current_user: AuthenticatedPrincipal) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await _invalidate_prompt_block_row_state(block_name, current_user)


def _require_block_management(row: Any, principal: AuthenticatedPrincipal) -> None:
    block = {"owner_scope": row.owner_scope if row is not None else None}
    if not can_read_prompt_block(block, principal):
        raise HTTPException(status_code=404, detail="Prompt block not found")
    if not can_manage_prompt_block(block, principal):
        raise HTTPException(status_code=403, detail="Edit this shared block at its creation scope")


class PromptBlockImpactAgent(BaseModel):
    id: str
    name: str
    has_override: bool


class PromptBlockImpactResponse(BaseModel):
    name: str
    revision: int
    owner_scope: dict[str, str] | None
    agents: list[PromptBlockImpactAgent]
    can_delete: bool
    can_manage: bool


@router.get("/prompt-blocks/{name}/impact", response_model=PromptBlockImpactResponse)
async def get_prompt_block_impact(
    name: Annotated[str, Path()],
    current_user: Annotated[AuthenticatedPrincipal, Depends(_require_scoped_prompt_block_admin)],
    owner_agent_id: Annotated[str | None, Query(min_length=1)] = None,
) -> dict[str, Any]:
    block_name = validate_prompt_block_name(name)

    def authorize(row: PromptBlockData | None) -> None:
        if row is None and prompt_block_registry.get_block(block_name) is None:
            raise HTTPException(status_code=404, detail="Prompt block not found")
        _require_block_management(row, current_user)

    db = await get_database()
    row, agents = await db.read_prompt_block_impact(block_name, owner_agent_id=owner_agent_id, authorize=authorize)
    return {
        "name": block_name,
        "revision": row.revision if row is not None else 1,
        "owner_scope": row.owner_scope if row is not None else None,
        "agents": agents,
        "can_delete": row is not None and prompt_block_registry.get_block(block_name) is None and not agents,
        "can_manage": True,
    }


class PromptBlockLibraryCatalogResponse(BaseModel):
    blocks: list[dict[str, Any]]
    ownership_scoped: Literal[True] = True


@router.get("/prompt-blocks", response_model=PromptBlockLibraryCatalogResponse)
async def list_prompt_blocks(
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_block_admin),
) -> dict[str, Any]:
    """List code-registered and DB-backed prompt blocks."""
    db = await get_database()
    db_rows = await db.list_prompt_blocks(include_body=False)
    db_by_name = {
        row.name: prompt_block_data_to_dict(row, include_body=False)
        for row in db_rows
        if can_read_prompt_block({"owner_scope": row.owner_scope}, _current_user)
    }
    registry_blocks = [
        _merge_registry_block_override(block, db_by_name.get(block["name"])) for block in _all_registry_block_dicts()
    ]
    seen = {block["name"] for block in registry_blocks}
    db_blocks = [
        prompt_block_data_to_dict(row, include_body=False)
        for row in db_rows
        if row.name not in seen and row.name in db_by_name
    ]
    blocks = sorted(
        [*registry_blocks, *db_blocks],
        key=lambda block: (block.get("order") if block.get("order") is not None else 10_000, block["name"]),
    )
    for block in blocks:
        block["is_custom"] = prompt_block_registry.get_block(block["name"]) is None
        block["can_manage"] = can_manage_prompt_block(block, _current_user)
    return {"blocks": blocks, "ownership_scoped": True}


@router.post("/prompt-blocks", status_code=201)
async def create_prompt_block(
    request: PromptBlockCreateRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_block_admin),
) -> dict[str, Any]:
    """Create a scoped fixed-text block or template, or a tenant static override."""
    owner_scope = selected_block_owner(current_user)
    reg = prompt_block_registry.get_block(request.name)
    if reg is not None and owner_scope is not None:
        raise HTTPException(status_code=403, detail="Built-in shared blocks can only be changed at tenant scope")
    if reg is not None and not (reg.block_type == "static" and request.type == "static"):
        raise HTTPException(status_code=409, detail=f"Prompt block {request.name!r} is code-managed")
    db = await get_database()
    existing = await db.get_prompt_block(request.name)
    if existing is not None:
        raise _prompt_block_already_exists(request.name)
    payload = _create_prompt_block_payload(request, reg)
    _validate_body_payload(request.name, {"body": payload["body"]}, block_type=payload["block_type"])
    try:
        async with _prompt_block_row_mutation(request.name, current_user):
            row = await db.create_prompt_block(
                name=request.name,
                owner_scope=owner_scope,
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
    response = prompt_block_data_to_dict(row, include_body=True)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="prompt_block.create",
        resource_type="prompt_block",
        resource_id=request.name,
        before=None,
        after=response,
    )
    return response


@router.get("/prompt-blocks/{name}")
async def get_prompt_block(
    name: str = Path(...),
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_block_admin),
    owner_agent_id: Annotated[str | None, Query(min_length=1)] = None,
) -> dict[str, Any]:
    """Fetch prompt block metadata and static body when available."""
    block_name = validate_prompt_block_name(name)
    db_row = await _db_prompt_block(block_name, owner_agent_id)
    if db_row is not None and not can_read_prompt_block({"owner_scope": db_row.owner_scope}, _current_user):
        raise HTTPException(status_code=404, detail="Prompt block not found")
    registry_block = _registry_block_to_dict(block_name, include_body=True)
    if registry_block is not None:
        override = prompt_block_data_to_dict(db_row, include_body=True) if db_row is not None else None
        return _merge_registry_block_override(registry_block, override)
    if db_row is not None:
        return prompt_block_data_to_dict(db_row, include_body=True)
    raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")


async def _update_prompt_block_impl(
    name: str,
    request: PromptBlockUpdateRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_block_admin),
) -> dict[str, Any]:
    """Update a stored block/template, static override, or code-managed dynamic metadata."""
    block_name = validate_prompt_block_name(name)
    updates = _validated_update_payload(request)
    expected_revision = request.expected_revision
    _validate_body_payload(block_name, updates)
    reg = prompt_block_registry.get_block(block_name)
    if reg is not None:
        _validate_body_payload(block_name, updates, block_type=reg.block_type)
        db = await get_database()
        existing = await db.get_prompt_block(block_name)
        if existing is not None and (expected_revision is None or existing.revision != expected_revision):
            raise _prompt_block_revision_conflict(block_name, existing.revision)
        if reg.block_type == "static":
            if updates.get("type") not in (None, "static"):
                raise HTTPException(status_code=400, detail="Code-managed static prompt block overrides must be static")
            if updates.get("body") is None and "body" in updates:
                raise HTTPException(status_code=400, detail="Static prompt block overrides require body content")
            if not updates and existing is None:
                return _require_registry_block_dict(block_name, include_body=True)
            if existing is None:
                _require_first_override_expected_revision(block_name, expected_revision)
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
                    row = await _update_prompt_block_or_conflict(
                        db,
                        block_name,
                        updates,
                        expected_revision=expected_revision,
                    )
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
            _require_first_override_expected_revision(block_name, expected_revision)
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
                row = await _update_prompt_block_or_conflict(
                    db,
                    block_name,
                    updates,
                    expected_revision=expected_revision,
                )
        registry_block = _require_registry_block_dict(block_name, include_body=True)
        return _merge_registry_block_override(
            registry_block,
            prompt_block_data_to_dict(row, include_body=True) if row is not None else None,
        )
    if updates.get("body") is None and "body" in updates:
        raise HTTPException(status_code=400, detail="Prompt blocks require body content")
    db = await get_database()
    existing = await db.get_prompt_block(block_name)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")
    if expected_revision is None or existing.revision != expected_revision:
        raise _prompt_block_revision_conflict(block_name, existing.revision)
    if "type" in updates and updates["type"] != existing.type:
        raise HTTPException(status_code=400, detail="Prompt block type cannot be changed")
    if existing.type == "dynamic" and existing.body is None:
        raise HTTPException(status_code=400, detail="Dynamic prompt blocks require a local code registration")
    _validate_body_payload(block_name, updates, block_type=existing.type)
    updates = _updates_with_resolved_prompt_block_metadata_or_400(
        block_name,
        updates,
        default_message=existing.message,
        default_mode=existing.mode,
        default_scope=existing.scope,
    )
    async with _prompt_block_row_mutation(block_name, current_user):
        row = await _update_prompt_block_or_conflict(
            db,
            block_name,
            updates,
            expected_revision=expected_revision,
        )
    return prompt_block_data_to_dict(row, include_body=True)


@router.patch("/prompt-blocks/{name}")
async def update_prompt_block(
    name: str,
    request: PromptBlockUpdateRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_block_admin),
) -> dict[str, Any]:
    block_name = validate_prompt_block_name(name)
    before_row = await _db_prompt_block(block_name)
    _require_block_management(before_row, current_user)
    if not _validated_update_payload(request):
        if before_row is not None:
            if request.expected_revision != before_row.revision:
                raise _prompt_block_revision_conflict(block_name, before_row.revision)
            registry_block = _registry_block_to_dict(block_name, include_body=True)
            row_payload = prompt_block_data_to_dict(before_row, include_body=True)
            return _merge_registry_block_override(registry_block, row_payload) if registry_block else row_payload
        _require_first_override_expected_revision(block_name, request.expected_revision)
        registry_block = _registry_block_to_dict(block_name, include_body=True)
        if registry_block is None:
            raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")
        return registry_block
    response = await _update_prompt_block_impl(block_name, request, current_user)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="prompt_block.update",
        resource_type="prompt_block",
        resource_id=block_name,
        before=prompt_block_data_to_dict(before_row, include_body=True) if before_row is not None else None,
        after=response,
    )
    return response


@router.post("/prompt-blocks/{name}/override/revert")
async def revert_prompt_block_override(
    name: str,
    expected_revision: PromptBlockRevisionQuery,
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_block_admin),
) -> dict[str, Any]:
    """Restore the one previous prompt-block override snapshot."""
    block_name = validate_prompt_block_name(name)
    db = await get_database()
    existing = await db.get_prompt_block(block_name)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Prompt block override {block_name!r} not found")
    _require_block_management(existing, current_user)
    if existing.revision != expected_revision:
        raise _prompt_block_revision_conflict(block_name, existing.revision)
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
        row = await _update_prompt_block_or_conflict(
            db,
            block_name,
            updates,
            expected_revision=expected_revision,
        )
    registry_block = _registry_block_to_dict(block_name, include_body=True)
    response = (
        _merge_registry_block_override(registry_block, prompt_block_data_to_dict(row, include_body=True))
        if registry_block is not None
        else prompt_block_data_to_dict(row, include_body=True)
    )
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="prompt_block.revert",
        resource_type="prompt_block",
        resource_id=block_name,
        before=prompt_block_data_to_dict(existing, include_body=True),
        after=response,
    )
    return response


@router.delete("/prompt-blocks/{name}")
async def delete_prompt_block(
    name: str,
    expected_revision: PromptBlockRevisionQuery,
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_block_admin),
    owner_agent_id: Annotated[str | None, Query(min_length=1)] = None,
) -> dict[str, Any]:
    """Delete a DB-backed static block or tenant override row."""
    block_name = validate_prompt_block_name(name)
    db = await get_database()
    reg = prompt_block_registry.get_block(block_name)
    db_row = await _db_prompt_block(block_name, owner_agent_id)
    if reg is not None and db_row is None:
        raise HTTPException(status_code=400, detail="Code-managed prompt blocks cannot be deleted through the API")
    if db_row is None:
        raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")
    _require_block_management(db_row, current_user)
    try:
        async with _prompt_block_row_mutation(block_name, current_user):
            deleted = await db.delete_prompt_block(
                block_name,
                expected_revision=expected_revision,
                **({"owner_agent_id": owner_agent_id} if owner_agent_id is not None else {}),
            )
    except PromptRevisionConflict as exc:
        raise _prompt_block_revision_conflict(
            block_name,
            exc.current_revision,
            last_updated=exc.last_updated,
            updated_by=exc.updated_by,
        ) from exc
    except PromptBlockReferenced as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Prompt block is selected by active agent configurations",
                "resource_id": block_name,
                "agent_ids": exc.agent_ids,
            },
        ) from exc
    if not deleted:
        raise _prompt_block_revision_conflict(block_name, None)
    response = {"deleted": True, "name": block_name}
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="prompt_block.delete",
        resource_type="prompt_block",
        resource_id=block_name,
        before=prompt_block_data_to_dict(db_row, include_body=True),
        after=response,
    )
    return response


@router.post("/prompt-blocks/{name}/preview")
async def preview_prompt_block(
    name: str,
    request: PromptBlockPreviewRequest = Body(default_factory=PromptBlockPreviewRequest),
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_block_admin),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    """Preview one static or local dynamic prompt block."""
    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    block_name = validate_prompt_block_name(name)
    preview_agent_name = request.agent_name
    db = await get_database()
    await _bind_preview_agent_context(preview_agent_name, db)
    db_row = await db.get_prompt_block(block_name)
    if db_row is not None and not can_read_prompt_block({"owner_scope": db_row.owner_scope}, current_user):
        raise HTTPException(status_code=404, detail="Prompt block not found")
    if db_row is not None and db_row.type == "static":
        body = request.body if request.body is not None else db_row.body
        try:
            wrapped = wrap_prompt_block(block_name, body)
        except ValueError:
            return {
                "name": block_name,
                "status": "error",
                "error": "Prompt block content is invalid",
                "wrapped": "",
            }
        return {"name": block_name, "status": "ok" if wrapped else "empty", "body": body, "wrapped": wrapped}

    reg = prompt_block_registry.get_block(block_name)
    if reg is None:
        raise HTTPException(status_code=404, detail=f"Prompt block {block_name!r} not found")
    if reg.content is not None and reg.builder is None:
        body = request.body if request.body is not None else reg.content
        try:
            wrapped = wrap_prompt_block(block_name, body)
        except ValueError:
            return {
                "name": block_name,
                "status": "error",
                "error": "Prompt block content is invalid",
                "wrapped": "",
            }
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
                names=[block_name],
                metadata_overrides=metadata_overrides,
                raise_on_error=True,
            ),
            timeout=_PREVIEW_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        return {"name": block_name, "status": "timeout", "wrapped": ""}
    except Exception:  # noqa: BLE001 - preview should expose render status
        return {"name": block_name, "status": "error", "error": "Prompt block preview failed", "wrapped": ""}
    wrapped = built.get(block_name, "")
    return {"name": block_name, "status": "ok" if wrapped else "empty", "wrapped": wrapped}


@router.post("/prompt-blocks/{name}/invalidate-cache")
async def invalidate_prompt_block(
    name: str,
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_block_admin),
) -> dict[str, Any]:
    """Clear cached output for a local dynamic prompt block."""
    block_name = validate_prompt_block_name(name)
    _require_block_management(await _db_prompt_block(block_name), current_user)
    evicted = invalidate_prompt_block_cache(block_name, tenant_id=current_user.tenant_name)
    return {"name": block_name, "evicted": evicted}
