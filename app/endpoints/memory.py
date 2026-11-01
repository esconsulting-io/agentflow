"""Memory API endpoints for viewing and managing user memories."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NaiveDatetime, field_validator, model_validator

from app.endpoints.personal_scope import PersonalResourceContext, get_personal_resource_context
from framework.database.base import MemoryContentConflict, MemoryData
from framework.memory.memory_service import (
    MAX_MEMORY_CONTENT_CHARS,
    MAX_MEMORY_QUERY_CHARS,
    MemoryKind,
    MemoryScopePartition,
    Scope,
    count_memories as count_memories_service,
    create_memory,
    delete_memory,
    get_memory,
    list_memories as list_memories_service,
    recall_archival_matches,
    update_memory,
)
from framework.models.memory_policy import MemoryPolicy
from framework.utils.datetime_utils import iso_or_none

router = APIRouter(prefix="/memories", tags=["Memory"])

MemoryListScope = Literal["user", "agent", "all"]


class MemoryResponse(BaseModel):
    id: str
    kind: MemoryKind
    content: str
    scope: Scope
    agent_id: str | None = None
    source_conversation_id: str | None = None
    valid_until: str | None = None
    created_at: str
    updated_at: str


class MemoryListResponse(BaseModel):
    memories: list[MemoryResponse]
    total: int
    limit: int
    offset: int


class MemoryCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: MemoryKind = "core"
    content: str = Field(min_length=1, max_length=MAX_MEMORY_CONTENT_CHARS)
    scope: Scope = "user"
    agent_id: str | None = None
    valid_until: AwareDatetime | None = None

    @field_validator("content")
    @classmethod
    def _content_required(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content is required")
        return value


class MemoryUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_updated_at: NaiveDatetime

    @field_validator("expected_updated_at", mode="before")
    @classmethod
    def _exact_read_version(cls, value: object) -> datetime:
        if not isinstance(value, str) or "T" not in value:
            raise ValueError("expected_updated_at must be the timestamp string returned by the memory read")
        return datetime.fromisoformat(value)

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


class MemoryRecallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(max_length=MAX_MEMORY_QUERY_CHARS)
    agent_id: str | None = None
    limit: int = Field(default=10, ge=1, le=50)


class MemoryRecallMatchResponse(BaseModel):
    id: str
    content: str
    score: float
    kind: MemoryKind
    scope: Scope
    agent_id: str | None = None
    source_conversation_id: str | None = None
    valid_until: str | None = None
    updated_at: str


class MemoryDeleteResponse(BaseModel):
    status: Literal["deleted"]


def _memory_response(memory: MemoryData) -> MemoryResponse:
    return MemoryResponse(
        id=memory.id,
        kind=memory.kind,
        content=memory.content,
        scope=memory.scope,
        agent_id=memory.agent_id,
        source_conversation_id=memory.source_conversation_id,
        valid_until=iso_or_none(memory.valid_until, assume_utc=True),
        created_at=memory.created_at.isoformat(),
        updated_at=memory.updated_at.isoformat(),
    )


@router.get("", response_model=MemoryListResponse)
async def list_memories(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    scope: MemoryListScope = Query("user", description="Memory scope to list: user, agent, or all"),
    agent_id: str | None = Query(None, description="Required when scope=agent"),
    kind: MemoryKind | None = Query(None, description="Optional memory kind filter"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> MemoryListResponse:
    partition = MemoryScopePartition(context.scope_partition_key)
    try:
        memories = await list_memories_service(
            context.principal.user_id,
            scope=scope,
            agent_id=agent_id,
            kind=kind,
            limit=limit,
            offset=offset,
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
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return MemoryListResponse(
        memories=[_memory_response(memory) for memory in memories],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("", response_model=MemoryResponse, status_code=status.HTTP_201_CREATED)
async def create_memory_endpoint(
    request: MemoryCreateRequest,
    context: PersonalResourceContext = Depends(get_personal_resource_context),
):
    try:
        created = await create_memory(
            context.principal.user_id,
            request.content,
            request.kind,
            scope=request.scope,
            agent_id=request.agent_id,
            valid_until=request.valid_until,
            partition=MemoryScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _memory_response(created.memory)


@router.get("/{memory_id}", response_model=MemoryResponse)
async def get_memory_endpoint(
    memory_id: UUID = Path(...),
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> MemoryResponse:
    memory = await get_memory(
        context.principal.user_id,
        str(memory_id),
        partition=MemoryScopePartition(context.scope_partition_key),
    )
    if memory is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    return _memory_response(memory)


@router.patch("/{memory_id}", response_model=MemoryResponse)
async def update_memory_endpoint(
    request: MemoryUpdateRequest,
    memory_id: UUID = Path(...),
    context: PersonalResourceContext = Depends(get_personal_resource_context),
):
    try:
        memory = await update_memory(
            context.principal.user_id,
            str(memory_id),
            expected_updated_at=request.expected_updated_at,
            content=request.content,
            kind=request.kind,
            valid_until=request.valid_until,
            set_valid_until="valid_until" in request.model_fields_set,
            partition=MemoryScopePartition(context.scope_partition_key),
        )
    except MemoryContentConflict as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    if memory is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    return _memory_response(memory)


@router.delete("/{memory_id}", response_model=MemoryDeleteResponse)
async def delete_memory_endpoint(
    memory_id: UUID = Path(...),
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> MemoryDeleteResponse:
    deleted = await delete_memory(
        context.principal.user_id,
        str(memory_id),
        partition=MemoryScopePartition(context.scope_partition_key),
    )
    if deleted is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    return MemoryDeleteResponse(status="deleted")


@router.post("/recall", response_model=list[MemoryRecallMatchResponse])
async def recall_memory_endpoint(
    request: MemoryRecallRequest,
    context: PersonalResourceContext = Depends(get_personal_resource_context),
):
    recall = await recall_archival_matches(
        context.principal.user_id,
        request.query,
        agent_id=request.agent_id,
        limit=request.limit,
        min_score=MemoryPolicy().min_score,
        partition=MemoryScopePartition(context.scope_partition_key),
    )
    matches = recall.matches if recall is not None else []
    return [
        MemoryRecallMatchResponse(
            id=match.id,
            content=match.content,
            score=match.score,
            kind=match.kind,
            scope=match.scope,
            agent_id=match.agent_id,
            source_conversation_id=match.source_conversation_id,
            valid_until=iso_or_none(match.valid_until, assume_utc=True),
            updated_at=match.updated_at.isoformat(),
        )
        for match in matches
    ]
