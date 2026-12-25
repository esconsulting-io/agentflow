"""The prompt block library (``API-STANDARD.md`` §2): ``/prompt-blocks``.

A prompt block's id is its stable slug, the value agents list in ``prompt_block_ids``. Code-registered blocks are
``source: system``; a tenant row with the same slug overrides one. Errors are ``ApiError`` bodies. An agent's ordered
composition is ``app/endpoints/prompts.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Path, Query, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.prompt_block_scope import bind_prompt_block_scope, prompt_block_scope_write_errors
from agentflow_core.app.endpoints.request_context import set_request_tool_context
from agentflow_core.app.endpoints.shared import get_agent_by_id
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.catalog_scope_policy import (
    can_manage_catalog_owner,
    can_read_catalog_owner,
    catalog_creation_owner,
    catalog_owner_reader,
)
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.context.tool_context import set_memory_policy, set_tools
from agentflow_core.database.base import PromptBlockData, PromptBlockReferenced, PromptRevisionConflict
from agentflow_core.database.connection import get_database
from agentflow_core.database.errors import ConstraintViolation
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.scoped_runtime import effective_memory_policy
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import set_agent_id, set_agent_name
from agentflow_core.prompts.block_registry import (
    PromptBlockRegistration,
    invalidate_prompt_block_cache,
    prompt_block_registry,
    resolve_prompt_block_placement,
    validate_prompt_block_agents,
    wrap_prompt_block,
)
from agentflow_core.prompts.metadata_overrides import UNORDERED_PROMPT_BLOCK_ORDER
from agentflow_core.prompts.user_templates import validate_user_prompt_template
from agentflow_core.settings.run_preferences import load_run_memory_capabilities
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.prompt_errors import PromptBlockContractError
from agentflow_core.utils.prompt_validation import (
    default_prompt_block_message,
    default_prompt_block_mode,
    validate_prompt_block_name,
    validate_prompt_block_placement,
    validate_prompt_mode,
    validate_prompt_tags,
)
from agentflow_core.utils.validation import is_unpadded_str

logger = get_logger()
router = APIRouter(tags=["prompt-blocks"])

_PREVIEW_TIMEOUT_SEC = 8.0
_NULLABLE_UPDATE_FIELDS = frozenset({"order", "ttl", "body"})
_ADMIN_MESSAGE = "Tenant admin permission required."


def _parse_revision_query(value: Any) -> Any:
    # URL query values are text. Decode only canonical positive integer text,
    # then retain strict integer validation for all other input types.
    if isinstance(value, str) and value.isascii() and value.isdecimal() and not value.startswith("0"):
        return int(value)
    return value


PromptBlockRevisionQuery = Annotated[int, Query(ge=1, strict=True), BeforeValidator(_parse_revision_query)]
PromptBlockIdPath = Annotated[
    str, Path(description="The prompt block's stable slug"), AfterValidator(validate_prompt_block_name)
]
OwnerAgentIdQuery = Annotated[
    str | None, Query(min_length=1, description="Read the row owned by this agent instead of the shared row")
]


def _invalid(message: str) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.PROMPT_BLOCK_INVALID, message)


def _not_found(block_name: str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.PROMPT_BLOCK_NOT_FOUND,
        f"Prompt block '{block_name}' not found.",
        {"prompt_block_id": block_name},
    )


def _not_editable(message: str) -> ApiError:
    return ApiError(status.HTTP_409_CONFLICT, ErrorCode.PROMPT_BLOCK_NOT_EDITABLE, message)


def _validate_agent_names(value: Any, *, allow_empty: bool = False) -> list[str]:
    return validate_prompt_block_agents(value, allow_empty=allow_empty)


async def _validate_tenant_agent_targets(names: list[str] | None, *, session: DbSession | None = None) -> None:
    if not names:
        return
    db = await get_database()
    identities = await AgentCatalogStore(db).list_agent_identities(session=session)
    try:
        validate_prompt_block_agents(names, known_agent_names={name for _, name in identities})
    except PromptBlockContractError as exc:
        raise _invalid(str(exc)) from exc


class PromptBlockCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="Lowercase letters, digits and underscores; must not start with a digit.")
    description: str = ""
    message: Literal["system", "user"] | None = None
    type: Literal["static", "dynamic"] = "static"
    mode: Literal["cached", "real_time"] | None = None
    scope: Literal["conversation", "turn"] | None = None
    tags: list[str] = Field(default_factory=list)
    order: int | None = None
    ttl: int | None = Field(default=None, ge=1, le=3600)
    agents: list[str] | None = Field(
        default=None,
        description=(
            "Exact active agent names, including tenant-created agents. "
            "Omit to target all agents; empty is invalid on creation."
        ),
    )
    body: str
    available: bool = True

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
    body: str | None = None
    available: bool | None = None
    expected_revision: int | None = Field(default=None, ge=1, strict=True)

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, value: list[str] | None) -> list[str] | None:
        return validate_prompt_tags(value) if value is not None else None

    @field_validator("agents", mode="before")
    @classmethod
    def validate_agents(cls, value: Any) -> list[str] | None:
        return _validate_agent_names(value, allow_empty=True) if value is not None else None

    @field_validator("description", "body")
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
        if not is_unpadded_str(value):
            raise ValueError("agent_name cannot contain leading or trailing whitespace")
        return value


def _require_registration(name: str) -> PromptBlockRegistration:
    registration = prompt_block_registry.get_block(name)
    if registration is None:
        raise RuntimeError(f"Code-managed prompt block {name!r} is no longer registered")
    return registration


def _validated_update_payload(request: PromptBlockUpdateRequest) -> dict[str, Any]:
    updates = request.model_dump(exclude_unset=True)
    updates.pop("expected_revision", None)
    for key, value in updates.items():
        if value is None and key not in _NULLABLE_UPDATE_FIELDS:
            raise _invalid(f"Prompt block field '{key}' cannot be null.")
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
        raise _invalid(str(exc)) from exc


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
        raise _invalid(str(exc)) from exc


def _validate_body_payload(block_name: str, updates: dict[str, Any], *, block_type: str | None = None) -> None:
    body = updates.get("body")
    if isinstance(body, str):
        try:
            wrap_prompt_block(block_name, body)
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        if block_type == "dynamic":
            try:
                validate_user_prompt_template(body)
            except PromptBlockContractError as exc:
                raise _invalid(str(exc)) from exc


def _prompt_block_already_exists(name: str) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.PROMPT_BLOCK_ALREADY_EXISTS,
        f"Prompt block '{name}' already exists.",
        {"prompt_block_id": name},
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
) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.PROMPT_BLOCK_REVISION_CONFLICT,
        "The prompt block changed since it was read.",
        {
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
    session: DbSession | None = None,
    actor_user_id: str | None = None,
    owner_agent_id: str | None = None,
) -> Any:
    """Run a CAS block update; a conflict or a concurrently deleted row maps to 409."""
    try:
        row = await PromptStore(db).update_prompt_block(
            block_name,
            updates,
            expected_revision=expected_revision,
            session=session,
            actor_user_id=actor_user_id,
            owner_agent_id=owner_agent_id,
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
            "available": request.available,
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
        "available": field_value("available", True),
    }


async def _db_prompt_block(name: str, owner_agent_id: str | None = None):
    db = await get_database()
    return (
        await PromptStore(db).get_prompt_block(name, owner_agent_id=owner_agent_id)
        if owner_agent_id is not None
        else await PromptStore(db).get_prompt_block(name)
    )


async def _bind_preview_agent_context(agent_name: str, db: Any) -> AgentConfig:
    agent = await AgentDefinitionStore(db).get_agent_by_name(agent_name)
    if agent is None:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.AGENT_NOT_FOUND,
            f"Agent '{agent_name}' not found.",
            {"agent_name": agent_name},
        )
    agent_id = getattr(agent, "id", None)
    if agent_id:
        set_agent_id(str(agent_id))
    set_agent_name(agent_name)
    return agent


async def _require_scoped_prompt_block_admin(
    request: Request,
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(TENANT_ADMIN, detail=_ADMIN_MESSAGE, principal=Depends(get_current_principal)),
    ],
) -> AuthenticatedPrincipal:
    return await bind_prompt_block_scope(request, current_user)


PromptBlockAdmin = Annotated[AuthenticatedPrincipal, Depends(_require_scoped_prompt_block_admin)]


@asynccontextmanager
async def _prompt_block_row_mutation(
    block_name: str, current_user: AuthenticatedPrincipal, *, invalidate: bool = True
) -> AsyncIterator[None]:
    try:
        with prompt_block_scope_write_errors():
            yield
    finally:
        if invalidate:
            invalidate_prompt_block_cache(block_name, tenant_id=current_user.tenant_name)


def _require_block_management(row: Any, principal: AuthenticatedPrincipal) -> None:
    owner_scope = row.owner_scope if row is not None else None
    # A missing row (a code-registered block) has no owner, which every caller reads.
    if row is not None and not can_read_catalog_owner(owner_scope, principal):
        raise _not_found(row.name)
    if not can_manage_catalog_owner(owner_scope, principal):
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            ErrorCode.PROMPT_BLOCK_SCOPE_MISMATCH,
            "Edit this shared block at its creation scope.",
        )


class PromptBlockSummary(BaseModel):
    """A prompt block in the library."""

    id: str = Field(description="The stable slug agents list in prompt_block_ids.")
    name: str
    description: str
    source: Literal["system", "custom"] = Field(description="Registered in code, or created by the tenant.")
    editable: bool = Field(description="Whether the caller may change the block at its creation scope.")
    type: Literal["static", "dynamic"]
    message: Literal["system", "user"]
    mode: Literal["cached", "real_time"]
    scope: Literal["conversation", "turn"]
    tags: list[str]
    order: int | None
    ttl: int | None
    agents: list[str] = Field(description="Agent names the block targets; empty targets every agent.")
    available: bool
    owner_agent_id: str | None = Field(description="The agent that owns this row, or null for a shared block.")
    owner_scope: dict[str, str] | None
    revision: int = Field(ge=1, description="A code-registered block without a tenant row is revision 1.")
    created_by: str | None
    created_at: datetime | None = Field(description="Null only for a code-registered block without a tenant row.")
    updated_at: datetime | None = Field(description="Null only for a code-registered block without a tenant row.")


class PromptBlockDetail(PromptBlockSummary):
    """A prompt block with its body."""

    body: str | None = Field(description="Null for a code-managed dynamic block, whose content is built per request.")


def _block_fields(name: str, row: PromptBlockData | None, principal: AuthenticatedPrincipal) -> dict[str, Any]:
    """The API fields of one block: its tenant row when one exists, else its code registration."""
    if row is not None:
        fields: dict[str, Any] = {
            "description": row.description,
            "type": row.type,
            "message": row.message,
            "mode": row.mode,
            "scope": row.scope,
            "tags": row.tags,
            "order": row.order,
            "ttl": row.ttl,
            "agents": row.agents,
            "available": row.available,
            "owner_agent_id": row.owner_agent_id,
            "owner_scope": row.owner_scope,
            "revision": row.revision,
            "created_by": row.created_by_user_id,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    else:
        registration = _require_registration(name)
        fields = {
            "description": registration.description,
            "type": registration.block_type,
            "message": registration.message,
            "mode": registration.mode,
            "scope": registration.scope,
            "tags": registration.tags,
            "order": registration.order,
            "ttl": registration.ttl,
            "agents": registration.agents,
            "available": True,
            "owner_agent_id": None,
            "owner_scope": None,
            "revision": 1,
            "created_by": None,
            "created_at": None,
            "updated_at": None,
        }
    return {
        "id": name,
        "name": name,
        "source": "custom" if prompt_block_registry.get_block(name) is None else "system",
        "editable": can_manage_catalog_owner(fields["owner_scope"], principal),
        **fields,
    }


def _detail(name: str, row: PromptBlockData | None, principal: AuthenticatedPrincipal) -> PromptBlockDetail:
    body = row.body if row is not None else _require_registration(name).content
    return PromptBlockDetail(**_block_fields(name, row, principal), body=body)


class PromptBlockImpactAgent(BaseModel):
    id: str
    name: str
    has_override: bool


class PromptBlockImpactResponse(BaseModel):
    """The agents whose compositions select the block, and whether the caller may delete it."""

    id: str
    revision: int
    owner_scope: dict[str, str] | None
    agents: list[PromptBlockImpactAgent]
    can_delete: bool
    can_manage: bool


class PromptBlockPreviewResponse(BaseModel):
    id: str
    status: Literal["ok", "empty", "error", "timeout"]
    body: str | None = Field(default=None, description="The previewed static body, when the block is static.")
    wrapped: str = Field(description="The block as it renders into the prompt; empty unless status is ok.")
    error: str | None = None


class PromptBlockCacheInvalidationResponse(BaseModel):
    id: str
    evicted: int = Field(description="Cached entries removed.")


# Prompt blocks are code-registered plus tenant-created blocks; the cap bounds the response, not today's catalogs.
PROMPT_BLOCK_LIST_LIMIT = 200


@router.get(
    "/prompt-blocks",
    summary="List prompt blocks",
    response_model=list[PromptBlockSummary],
    responses=api_error_responses(403),
)
async def list_prompt_blocks(
    current_user: PromptBlockAdmin,
    limit: Annotated[
        int, Query(ge=1, le=PROMPT_BLOCK_LIST_LIMIT, description="Most prompt blocks to return, in prompt order")
    ] = PROMPT_BLOCK_LIST_LIMIT,
) -> list[PromptBlockSummary]:
    """Code-registered blocks (with any tenant override merged in) and tenant-created blocks the caller can read."""
    db = await get_database()
    db_rows = await PromptStore(db).list_prompt_blocks(include_body=False)
    can_read = catalog_owner_reader(current_user)
    readable_rows = {row.name: row for row in db_rows if can_read(row.owner_scope)}
    registered_names = [registration.name for registration in prompt_block_registry.get_all_blocks()]
    blocks = [
        *(_block_fields(name, readable_rows.get(name), current_user) for name in registered_names),
        *(
            _block_fields(name, row, current_user)
            for name, row in readable_rows.items()
            if prompt_block_registry.get_block(name) is None
        ),
    ]
    blocks.sort(
        key=lambda block: (
            block["order"] if block["order"] is not None else UNORDERED_PROMPT_BLOCK_ORDER,
            block["name"],
        )
    )
    # Registered blocks merge with readable tenant rows and sort by prompt order, so the cap applies to the result.
    return [PromptBlockSummary(**block) for block in blocks[:limit]]


@router.post(
    "/prompt-blocks",
    summary="Create a prompt block",
    status_code=status.HTTP_201_CREATED,
    response_model=PromptBlockDetail,
    responses=api_error_responses(403, 409, 422, 503),
)
async def create_prompt_block(request: PromptBlockCreateRequest, current_user: PromptBlockAdmin) -> PromptBlockDetail:
    """Create a scoped fixed-text block or template, or a tenant override of a code-registered static block."""
    await _validate_tenant_agent_targets(request.agents)
    owner_scope = catalog_creation_owner(current_user)
    reg = prompt_block_registry.get_block(request.name)
    if reg is not None and owner_scope is not None:
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            ErrorCode.PROMPT_BLOCK_TENANT_REQUIRED,
            "Built-in shared blocks can only be changed at tenant scope.",
        )
    db = await get_database()
    existing = await PromptStore(db).get_prompt_block(request.name)
    if existing is not None:
        raise _prompt_block_already_exists(request.name)
    if reg is not None and not (reg.block_type == "static" and request.type == "static"):
        raise _not_editable(f"Prompt block '{request.name}' is code-managed.")
    payload = _create_prompt_block_payload(request, reg)
    _validate_body_payload(request.name, {"body": payload["body"]}, block_type=payload["block_type"])
    async with (
        write_scope(db, None) as session,
        _prompt_block_row_mutation(request.name, current_user, invalidate=False),
    ):
        try:
            row = await PromptStore(db).create_prompt_block(
                session=session,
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
                available=payload["available"],
                created_by_user_id=current_user.user_id,
            )
        except ConstraintViolation as exc:
            raise _prompt_block_already_exists(request.name) from exc
        response = _detail(request.name, row, current_user)
        await record_catalog_mutation(
            session,
            current_user,
            action="prompt_block.create",
            kind="prompt_block",
            resource_id=request.name,
            before=None,
            after=response.model_dump(mode="json"),
        )
    invalidate_prompt_block_cache(request.name, tenant_id=current_user.tenant_name)
    return response


@router.get(
    "/prompt-blocks/{prompt_block_id}",
    summary="Get a prompt block",
    response_model=PromptBlockDetail,
    responses=api_error_responses(403, 404),
)
async def get_prompt_block(
    prompt_block_id: PromptBlockIdPath,
    current_user: PromptBlockAdmin,
    owner_agent_id: OwnerAgentIdQuery = None,
) -> PromptBlockDetail:
    """The block's metadata and body; a tenant override is merged over its code registration."""
    db_row = await _db_prompt_block(prompt_block_id, owner_agent_id)
    if db_row is not None and not can_read_catalog_owner(db_row.owner_scope, current_user):
        raise _not_found(prompt_block_id)
    if db_row is None and prompt_block_registry.get_block(prompt_block_id) is None:
        raise _not_found(prompt_block_id)
    return _detail(prompt_block_id, db_row, current_user)


@router.get(
    "/prompt-blocks/{prompt_block_id}/export",
    summary="Export a custom prompt block as a create document",
    response_model=PromptBlockCreateRequest,
    response_model_exclude_none=True,
    responses=api_error_responses(403, 404, 409),
)
async def export_prompt_block(
    prompt_block_id: PromptBlockIdPath,
    current_user: PromptBlockAdmin,
    owner_agent_id: OwnerAgentIdQuery = None,
) -> PromptBlockCreateRequest:
    block = await get_prompt_block(prompt_block_id, current_user, owner_agent_id)
    if block.source != "custom" or block.body is None:
        raise _not_editable("Only authored prompt block definitions can be exported.")
    fields = block.model_dump(include=set(PromptBlockCreateRequest.model_fields))
    if not fields["agents"]:
        # Create expresses unrestricted applicability by omitting the field.
        del fields["agents"]
    return PromptBlockCreateRequest.model_validate(fields)


async def _update_prompt_block_impl(
    block_name: str,
    request: PromptBlockUpdateRequest,
    current_user: AuthenticatedPrincipal,
    *,
    session: DbSession | None = None,
) -> PromptBlockData | None:
    """Update a stored block/template, static override, or code-managed dynamic metadata.

    Returns the block's row afterwards; ``None`` when a code-registered block has no row and the update was empty.
    """
    await _validate_tenant_agent_targets(request.agents, session=session)
    updates = _validated_update_payload(request)
    expected_revision = request.expected_revision
    _validate_body_payload(block_name, updates)
    reg = prompt_block_registry.get_block(block_name)
    if reg is not None:
        _validate_body_payload(block_name, updates, block_type=reg.block_type)
        db = await get_database()
        existing = await PromptStore(db).get_prompt_block(block_name, session=session)
        if existing is not None and (expected_revision is None or existing.revision != expected_revision):
            raise _prompt_block_revision_conflict(block_name, existing.revision)
        if reg.block_type == "static":
            if updates.get("type") not in (None, "static"):
                raise _invalid("Code-managed static prompt block overrides must be static.")
            if updates.get("body") is None and "body" in updates:
                raise _invalid("Static prompt block overrides require body content.")
            if not updates and existing is None:
                return None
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
                    raise _invalid("Static prompt block overrides require body content.")
                async with _prompt_block_row_mutation(block_name, current_user, invalidate=session is None):
                    row = await PromptStore(db).create_prompt_block(
                        session=session,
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
                        available=updates.get("available", True),
                        created_by_user_id=current_user.user_id,
                    )
            else:
                if existing.type != "static":
                    raise _invalid("Static prompt block overrides must remain static.")
                updates = _updates_with_resolved_prompt_block_metadata_or_400(
                    block_name,
                    updates,
                    default_message=existing.message,
                    default_mode=existing.mode,
                    default_scope=existing.scope,
                )
                async with _prompt_block_row_mutation(block_name, current_user, invalidate=session is None):
                    row = await _update_prompt_block_or_conflict(
                        db,
                        block_name,
                        updates,
                        expected_revision=expected_revision,
                        session=session,
                        actor_user_id=current_user.user_id,
                    )
            return row
        if updates.get("type") not in (None, "dynamic"):
            raise _invalid("Code-managed dynamic prompt blocks must remain dynamic.")
        metadata_updates = {key: value for key, value in updates.items() if key != "type"}
        if not metadata_updates:
            return existing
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
            async with _prompt_block_row_mutation(block_name, current_user, invalidate=session is None):
                row = await PromptStore(db).create_prompt_block(
                    session=session,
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
                    available=updates.get("available", True),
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
            async with _prompt_block_row_mutation(block_name, current_user, invalidate=session is None):
                row = await _update_prompt_block_or_conflict(
                    db,
                    block_name,
                    updates,
                    expected_revision=expected_revision,
                    session=session,
                    actor_user_id=current_user.user_id,
                )
        return row
    if updates.get("body") is None and "body" in updates:
        raise _invalid("Prompt blocks require body content.")
    db = await get_database()
    existing = await PromptStore(db).get_prompt_block(block_name, session=session)
    if existing is None:
        raise _not_found(block_name)
    if expected_revision is None or existing.revision != expected_revision:
        raise _prompt_block_revision_conflict(block_name, existing.revision)
    if "type" in updates and updates["type"] != existing.type:
        raise _invalid("Prompt block type cannot be changed.")
    if existing.type == "dynamic" and existing.body is None:
        raise _invalid("Dynamic prompt blocks require a local code registration.")
    _validate_body_payload(block_name, updates, block_type=existing.type)
    updates = _updates_with_resolved_prompt_block_metadata_or_400(
        block_name,
        updates,
        default_message=existing.message,
        default_mode=existing.mode,
        default_scope=existing.scope,
    )
    async with _prompt_block_row_mutation(block_name, current_user, invalidate=session is None):
        row = await _update_prompt_block_or_conflict(
            db,
            block_name,
            updates,
            expected_revision=expected_revision,
            session=session,
            actor_user_id=current_user.user_id,
        )
    return row


@router.patch(
    "/prompt-blocks/{prompt_block_id}",
    summary="Update a prompt block",
    response_model=PromptBlockDetail,
    responses=api_error_responses(403, 404, 409, 422, 503),
)
async def update_prompt_block(
    prompt_block_id: PromptBlockIdPath,
    request: PromptBlockUpdateRequest,
    current_user: PromptBlockAdmin,
) -> PromptBlockDetail:
    """Partial update; ``expected_revision`` locks the stored row (a code-registered block without one is 1)."""
    return await _update_saved_prompt_block(prompt_block_id, request, current_user)


async def _update_saved_prompt_block(
    block_name: str,
    request: PromptBlockUpdateRequest,
    current_user: AuthenticatedPrincipal,
    *,
    restored_from_revision: int | None = None,
    action: str = "prompt_block.update",
) -> PromptBlockDetail:
    db = await get_database()
    # Boundary: the prompt-block cache is invalidated after this function's own commit.
    async with write_scope(db, None) as session:
        before_row = await PromptStore(db).get_prompt_block(block_name, session=session, for_update=True)
        _require_block_management(before_row, current_user)
        if not _validated_update_payload(request):
            if before_row is not None:
                if request.expected_revision != before_row.revision:
                    raise _prompt_block_revision_conflict(block_name, before_row.revision)
                return _detail(block_name, before_row, current_user)
            if prompt_block_registry.get_block(block_name) is None:
                raise _not_found(block_name)
            _require_first_override_expected_revision(block_name, request.expected_revision)
            return _detail(block_name, None, current_user)
        row = await _update_prompt_block_impl(block_name, request, current_user, session=session)
        response = _detail(block_name, row, current_user)
        await record_catalog_mutation(
            session,
            current_user,
            action=action,
            kind="prompt_block",
            resource_id=block_name,
            before=before_row.model_dump(mode="json") if before_row is not None else None,
            after=response.model_dump(mode="json"),
            restored_from_revision=restored_from_revision,
        )
    invalidate_prompt_block_cache(block_name, tenant_id=current_user.tenant_name)
    return response


@router.delete(
    "/prompt-blocks/{prompt_block_id}",
    summary="Delete a prompt block",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409),
)
async def delete_prompt_block(
    prompt_block_id: PromptBlockIdPath,
    expected_revision: PromptBlockRevisionQuery,
    current_user: PromptBlockAdmin,
    owner_agent_id: OwnerAgentIdQuery = None,
) -> Response:
    """Delete a tenant-created block or a tenant override row; code-registered blocks cannot be deleted."""
    block_name = prompt_block_id
    db = await get_database()
    reg = prompt_block_registry.get_block(block_name)
    try:
        async with write_scope(db, None) as session:
            db_row = await PromptStore(db).get_prompt_block(
                block_name,
                owner_agent_id=owner_agent_id,
                session=session,
                for_update=True,
            )
            if db_row is None:
                if reg is not None:
                    raise _not_editable("Code-registered prompt blocks cannot be deleted.")
                raise _not_found(block_name)
            _require_block_management(db_row, current_user)
            async with _prompt_block_row_mutation(block_name, current_user, invalidate=False):
                deleted = await PromptStore(db).delete_prompt_block(
                    block_name,
                    expected_revision=expected_revision,
                    session=session,
                    **({"owner_agent_id": owner_agent_id} if owner_agent_id is not None else {}),
                )
                if not deleted:
                    raise _prompt_block_revision_conflict(block_name, None)
                await record_catalog_mutation(
                    session,
                    current_user,
                    action="prompt_block.delete",
                    kind="prompt_block",
                    resource_id=block_name,
                    before=db_row.model_dump(mode="json"),
                    after=None,
                )
    except PromptRevisionConflict as exc:
        raise _prompt_block_revision_conflict(
            block_name,
            exc.current_revision,
            last_updated=exc.last_updated,
            updated_by=exc.updated_by,
        ) from exc
    except PromptBlockReferenced as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.PROMPT_BLOCK_REFERENCED,
            "Prompt block is selected by active agent configurations.",
            {"prompt_block_id": block_name, "agent_ids": list(exc.agent_ids)},
        ) from exc
    invalidate_prompt_block_cache(block_name, tenant_id=current_user.tenant_name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/prompt-blocks/{prompt_block_id}/impact",
    summary="Get the agents a prompt block affects",
    response_model=PromptBlockImpactResponse,
    responses=api_error_responses(403, 404),
)
async def get_prompt_block_impact(
    prompt_block_id: PromptBlockIdPath,
    current_user: PromptBlockAdmin,
    owner_agent_id: OwnerAgentIdQuery = None,
) -> PromptBlockImpactResponse:
    block_name = prompt_block_id

    def authorize(row: PromptBlockData | None) -> None:
        if row is None and prompt_block_registry.get_block(block_name) is None:
            raise _not_found(block_name)
        _require_block_management(row, current_user)

    db = await get_database()
    row, agents = await PromptStore(db).read_prompt_block_impact(
        block_name, owner_agent_id=owner_agent_id, authorize=authorize
    )
    return PromptBlockImpactResponse(
        id=block_name,
        revision=row.revision if row is not None else 1,
        owner_scope=row.owner_scope if row is not None else None,
        agents=[PromptBlockImpactAgent.model_validate(agent) for agent in agents],
        can_delete=row is not None and prompt_block_registry.get_block(block_name) is None and not agents,
        can_manage=True,
    )


@router.post(
    "/prompt-blocks/{prompt_block_id}/revert",
    summary="Revert a prompt block override",
    response_model=PromptBlockDetail,
    responses=api_error_responses(403, 404, 409),
)
async def revert_prompt_block_override(
    prompt_block_id: PromptBlockIdPath,
    expected_revision: PromptBlockRevisionQuery,
    current_user: PromptBlockAdmin,
) -> PromptBlockDetail:
    """Restore the stored row's one previous snapshot."""
    block_name = prompt_block_id
    db = await get_database()
    existing = await PromptStore(db).get_prompt_block(block_name)
    if existing is None:
        raise _not_found(block_name)
    _require_block_management(existing, current_user)
    if existing.revision != expected_revision:
        raise _prompt_block_revision_conflict(block_name, existing.revision)
    if not isinstance(existing.previous, dict):
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.PROMPT_BLOCK_SNAPSHOT_MISSING,
            f"Prompt block '{block_name}' has no previous snapshot.",
        )
    snapshot_malformed = ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.PROMPT_BLOCK_SNAPSHOT_MALFORMED,
        "Previous prompt block snapshot is malformed.",
    )
    try:
        updates = _validated_update_payload(PromptBlockUpdateRequest.model_validate(existing.previous))
        updates = _updates_with_resolved_prompt_block_metadata(
            block_name,
            updates,
            default_message=existing.message,
            default_mode=existing.mode,
            default_scope=existing.scope,
        )
        _validate_body_payload(block_name, updates)
    except (ValidationError, PromptBlockContractError) as exc:
        raise snapshot_malformed from exc
    except ApiError as exc:
        if exc.code != "prompt_block_invalid":
            raise
        raise snapshot_malformed from exc
    if updates.get("type") == "static" and updates.get("body") is None:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.PROMPT_BLOCK_SNAPSHOT_MALFORMED,
            "Previous static prompt block snapshot is missing body content.",
        )
    return await _update_saved_prompt_block(
        block_name,
        PromptBlockUpdateRequest.model_validate({**updates, "expected_revision": expected_revision}),
        current_user,
        restored_from_revision=expected_revision - 1,
        action="prompt_block.revert",
    )


@router.post(
    "/prompt-blocks/{prompt_block_id}/preview",
    summary="Preview a prompt block",
    response_model=PromptBlockPreviewResponse,
    responses=api_error_responses(403, 404),
)
async def preview_prompt_block(
    prompt_block_id: PromptBlockIdPath,
    request: Annotated[PromptBlockPreviewRequest, Body(default_factory=PromptBlockPreviewRequest)],
    current_user: PromptBlockAdmin,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> PromptBlockPreviewResponse:
    """Render one static or local dynamic block for an agent, or a draft static body."""
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    block_name = prompt_block_id
    preview_agent_name = request.agent_name
    db = await get_database()
    preview_agent = await _bind_preview_agent_context(preview_agent_name, db)
    db_row = await PromptStore(db).get_prompt_block(block_name)
    if db_row is not None and not can_read_catalog_owner(db_row.owner_scope, current_user):
        raise _not_found(block_name)
    reg = prompt_block_registry.get_block(block_name)
    static_body: str | None = None
    if db_row is not None and db_row.type == "static":
        static_body = request.body if request.body is not None else db_row.body
    elif reg is not None and reg.content is not None and reg.builder is None:
        static_body = request.body if request.body is not None else reg.content
    elif reg is None:
        raise _not_found(block_name)
    if static_body is not None:
        try:
            wrapped = wrap_prompt_block(block_name, static_body)
        except ValueError:
            return PromptBlockPreviewResponse(
                id=block_name, status="error", error="Prompt block content is invalid", wrapped=""
            )
        return PromptBlockPreviewResponse(
            id=block_name, status="ok" if wrapped else "empty", body=static_body, wrapped=wrapped
        )
    # A dynamic block renders with the memory policy a run of this agent resolves for the previewing user.
    memory_capabilities = await load_run_memory_capabilities(current_user.user_id, current_user)
    runtime_agent = await get_agent_by_id(str(preview_agent.id))
    set_tools(runtime_agent.resolve_selected_tool_names(None, request_context=RuntimeContext(**memory_capabilities)))
    set_memory_policy(
        effective_memory_policy(preview_agent.memory_policy, None, current_user, **memory_capabilities),
        memory_enabled=memory_capabilities["memory_enabled"],
    )
    try:
        metadata_overrides = {block_name: db_row} if db_row is not None and db_row.type == "dynamic" else None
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
        return PromptBlockPreviewResponse(id=block_name, status="timeout", wrapped="")
    except Exception:  # noqa: BLE001 - preview should expose render status
        logger.warning(
            "Prompt block preview failed",
            event="prompt_blocks.preview_failed",
            data={"block_name": block_name},
            exc_info=True,
        )
        return PromptBlockPreviewResponse(
            id=block_name, status="error", error="Prompt block preview failed", wrapped=""
        )
    wrapped = built.get(block_name, "")
    return PromptBlockPreviewResponse(id=block_name, status="ok" if wrapped else "empty", wrapped=wrapped)


@router.post(
    "/prompt-blocks/{prompt_block_id}/invalidate-cache",
    summary="Clear a prompt block's cached output",
    response_model=PromptBlockCacheInvalidationResponse,
    responses=api_error_responses(403, 404),
)
async def invalidate_prompt_block(
    prompt_block_id: PromptBlockIdPath,
    current_user: PromptBlockAdmin,
) -> PromptBlockCacheInvalidationResponse:
    """Clear cached output for a local dynamic prompt block."""
    _require_block_management(await _db_prompt_block(prompt_block_id), current_user)
    evicted = invalidate_prompt_block_cache(prompt_block_id, tenant_id=current_user.tenant_name)
    return PromptBlockCacheInvalidationResponse(id=prompt_block_id, evicted=evicted)
