"""Memory API endpoints for viewing and managing user memories."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response, status
from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import CALLER_OWNED, authorize
from agentflow_core.app.endpoints.personal_scope import PersonalResourceContext, get_personal_resource_context
from agentflow_core.database.base import MemoryContentConflict, MemoryData
from agentflow_core.error_codes import ErrorCode
from agentflow_core.memory.listing import (
    MemoryListPosition,
    decode_memory_cursor,
    encode_memory_cursor,
    memory_list_binding,
)
from agentflow_core.memory.memory_service import (
    MAX_MEMORY_CONTENT_CHARS,
    MemoryKind,
    Scope,
    count_memories as count_memories_service,
    create_memory,
    delete_memory,
    format_memory_timestamp,
    get_memory,
    list_memories as list_memories_service,
    parse_memory_version,
    update_memory,
)
from agentflow_core.memory.prompt_memory import MemoryScopePartition
from agentflow_core.memory.provenance import accessible_memory_sources

router = APIRouter(prefix="/memories", tags=["Memory"])

MemoryListScope = Literal["user", "agent", "all"]


class MemoryResponse(BaseModel):
    id: str
    kind: MemoryKind
    content: str
    scope: Scope
    agent_id: str | None = None
    source_conversation_id: str | None = None
    valid_until: str | None = Field(description="Archival expiry, ISO 8601 UTC ending in Z; listed after it passes.")
    created_at: str = Field(description="ISO 8601 UTC ending in Z.")
    updated_at: str = Field(description="ISO 8601 UTC ending in Z; send it back as expected_updated_at to edit.")


class MemoryListResponse(BaseModel):
    memories: list[MemoryResponse]
    total: int
    limit: int
    offset: int
    next_cursor: str | None = Field(
        default=None, description="Continue this exact live listing; null means the last page."
    )


class MemoryCreateRequest(BaseModel):
    """A user-scope memory the user adds; agent-scope memories come only from agents."""

    model_config = ConfigDict(extra="forbid")

    kind: MemoryKind = "core"
    content: str = Field(min_length=1, max_length=MAX_MEMORY_CONTENT_CHARS)
    scope: Literal["user"] = "user"
    valid_until: AwareDatetime | None = None

    @field_validator("content")
    @classmethod
    def _content_required(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content is required")
        return value


class MemoryUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_updated_at: Annotated[
        datetime,
        BeforeValidator(parse_memory_version),
        Field(description="The memory's updated_at exactly as read (ISO 8601 UTC ending in Z)."),
    ]
    kind: MemoryKind | None = None
    content: str | None = Field(default=None, min_length=1, max_length=MAX_MEMORY_CONTENT_CHARS)
    valid_until: AwareDatetime | None = None

    @field_validator("content")
    @classmethod
    def _content_required(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("content is required")
        return value

    @model_validator(mode="after")
    def _requires_patch_field(self) -> "MemoryUpdateRequest":
        if self.kind is None and self.content is None and "valid_until" not in self.model_fields_set:
            raise ValueError("at least one of kind, content, or valid_until is required")
        return self


def _memory_response(memory: MemoryData, accessible_sources: set[str]) -> MemoryResponse:
    return MemoryResponse(
        id=memory.id,
        kind=memory.kind,
        content=memory.content,
        scope=memory.scope,
        agent_id=memory.agent_id,
        source_conversation_id=(
            memory.source_conversation_id if memory.source_conversation_id in accessible_sources else None
        ),
        valid_until=format_memory_timestamp(memory.valid_until) if memory.valid_until is not None else None,
        created_at=format_memory_timestamp(memory.created_at),
        updated_at=format_memory_timestamp(memory.updated_at),
    )


def _memory_not_found(memory_id: UUID) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND, ErrorCode.MEMORY_NOT_FOUND, "Memory not found.", {"memory_id": str(memory_id)}
    )


def _memory_invalid(error: ValueError) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCode.MEMORY_INVALID, str(error))


PersonalContext = Annotated[PersonalResourceContext, Depends(get_personal_resource_context)]
MemoryIdPath = Annotated[UUID, Path(description="The memory id")]


@router.get("", response_model=MemoryListResponse, responses=api_error_responses(422))
async def list_memories(
    context: PersonalContext,
    scope: Annotated[MemoryListScope, Query(description="Memory scope to list: user, agent, or all")] = "user",
    agent_id: Annotated[str | None, Query(description="Required when scope=agent")] = None,
    kind: Annotated[MemoryKind | None, Query(description="Optional memory kind filter")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=0, description="Deprecated; use cursor-based pagination.")] = 0,
    after: Annotated[
        str | None,
        Query(min_length=1, max_length=2048, description="Opaque next_cursor of the previous page."),
    ] = None,
) -> MemoryListResponse:
    """List the caller's memories, including archival rows past their expiry."""
    partition = MemoryScopePartition(context.scope_partition_key)
    binding = memory_list_binding(
        tenant=context.principal.tenant_name,
        owner=context.principal.user_id,
        partition=context.scope_partition_key,
        scope=scope,
        agent_id=agent_id,
        kind=kind,
    )
    try:
        position = decode_memory_cursor(after, binding=binding) if after is not None else None
        memories = await list_memories_service(
            context.principal.user_id,
            scope=scope,
            agent_id=agent_id,
            kind=kind,
            limit=limit + 1,
            after=position,
            partition=partition,
        )
        total = await count_memories_service(
            context.principal.user_id,
            scope=scope,
            agent_id=agent_id,
            kind=kind,
            partition=partition,
        )
    except ValueError as e:
        raise _memory_invalid(e) from e
    more = len(memories) > limit
    memories = memories[:limit]
    next_cursor = None
    if more:
        last = memories[-1]
        next_cursor = encode_memory_cursor(
            MemoryListPosition(last.kind, last.scope, last.updated_at, last.id),
            binding=binding,
        )
    sources = await accessible_memory_sources(
        context.principal.user_id, [memory.source_conversation_id for memory in memories]
    )
    return MemoryListResponse(
        memories=[_memory_response(memory, sources) for memory in memories],
        total=total,
        limit=limit,
        offset=offset,
        next_cursor=next_cursor,
    )


@router.post(
    "",
    response_model=MemoryResponse,
    status_code=status.HTTP_201_CREATED,
    responses={status.HTTP_200_OK: {"model": MemoryResponse}, **api_error_responses(422)},
    dependencies=[authorize(CALLER_OWNED)],
)
async def create_memory_endpoint(
    request: MemoryCreateRequest,
    context: PersonalContext,
    response: Response,
) -> MemoryResponse:
    """Create a user-scope memory: 201 with the new row, or 200 with the identical active row already saved."""
    try:
        created = await create_memory(
            context.principal.user_id,
            request.content,
            request.kind,
            valid_until=request.valid_until,
            partition=MemoryScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise _memory_invalid(e) from e
    if created.outcome == "unchanged_duplicate":
        response.status_code = status.HTTP_200_OK
    return _memory_response(
        created.memory,
        await accessible_memory_sources(context.principal.user_id, [created.memory.source_conversation_id]),
    )


@router.get("/{memory_id}", response_model=MemoryResponse, responses=api_error_responses(404))
async def get_memory_endpoint(memory_id: MemoryIdPath, context: PersonalContext) -> MemoryResponse:
    memory = await get_memory(
        context.principal.user_id,
        str(memory_id),
        partition=MemoryScopePartition(context.scope_partition_key),
    )
    if memory is None:
        raise _memory_not_found(memory_id)
    return _memory_response(
        memory, await accessible_memory_sources(context.principal.user_id, [memory.source_conversation_id])
    )


@router.patch(
    "/{memory_id}",
    response_model=MemoryResponse,
    responses=api_error_responses(404, 409, 422),
    dependencies=[authorize(CALLER_OWNED)],
)
async def update_memory_endpoint(
    request: MemoryUpdateRequest,
    memory_id: MemoryIdPath,
    context: PersonalContext,
) -> MemoryResponse:
    """Edit a memory read at ``expected_updated_at``.

    409 ``memory_conflict`` means only that the row changed since that read (re-read it). Any other refusal of the
    edit itself, including content another core memory already holds, is 422 ``memory_invalid``: the client must
    change its input, and re-reading would not help.
    """
    try:
        memory = await update_memory(
            context.principal.user_id,
            str(memory_id),
            expected_updated_at=request.expected_updated_at,
            content=request.content,
            clear_source_on_content_change=request.content is not None,
            kind=request.kind,
            valid_until=request.valid_until,
            set_valid_until="valid_until" in request.model_fields_set,
            partition=MemoryScopePartition(context.scope_partition_key),
        )
    except MemoryContentConflict as e:
        raise ApiError(
            status.HTTP_409_CONFLICT, ErrorCode.MEMORY_CONFLICT, str(e), {"memory_id": str(memory_id)}
        ) from e
    except ValueError as e:
        raise _memory_invalid(e) from e
    if memory is None:
        raise _memory_not_found(memory_id)
    return _memory_response(
        memory, await accessible_memory_sources(context.principal.user_id, [memory.source_conversation_id])
    )


@router.delete(
    "/{memory_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(404),
    dependencies=[authorize(CALLER_OWNED)],
)
async def delete_memory_endpoint(memory_id: MemoryIdPath, context: PersonalContext) -> Response:
    """Delete a memory and its embedding permanently."""
    deleted = await delete_memory(
        context.principal.user_id,
        str(memory_id),
        partition=MemoryScopePartition(context.scope_partition_key),
    )
    if deleted is None:
        raise _memory_not_found(memory_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
