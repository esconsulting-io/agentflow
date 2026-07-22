"""Memory API endpoints for viewing and managing user memories."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.base import MemoryData
from framework.memory.memory_service import (
    MAX_MEMORY_CONTENT_CHARS,
    MAX_MEMORY_QUERY_CHARS,
    MemoryKind,
    Scope,
    count_memories as count_memories_service,
    create_memory,
    delete_memory,
    get_memory,
    list_memories as list_memories_service,
    recall_archival_matches,
    update_memory,
)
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    scope: MemoryListScope = Query("user", description="Memory scope to list: user, agent, or all"),
    agent_id: str | None = Query(None, description="Required when scope=agent"),
    kind: MemoryKind | None = Query(None, description="Optional memory kind filter"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> MemoryListResponse:
    try:
        memories = await list_memories_service(
            current_user.user_id,
            scope=scope,
            agent_id=agent_id,
            kind=kind,
            limit=limit,
            offset=offset,
        )
        total = await count_memories_service(
            current_user.user_id,
            scope=scope,
            agent_id=agent_id,
            kind=kind,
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    try:
        memory = await create_memory(
            current_user.user_id,
            request.content,
            request.kind,
            scope=request.scope,
            agent_id=request.agent_id,
            valid_until=request.valid_until,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _memory_response(memory)


@router.get("/{memory_id}", response_model=MemoryResponse)
async def get_memory_endpoint(
    memory_id: UUID = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> MemoryResponse:
    memory = await get_memory(current_user.user_id, str(memory_id))
    if memory is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    return _memory_response(memory)


@router.patch("/{memory_id}", response_model=MemoryResponse)
async def update_memory_endpoint(
    request: MemoryUpdateRequest,
    memory_id: UUID = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    try:
        memory = await update_memory(
            current_user.user_id,
            str(memory_id),
            content=request.content,
            kind=request.kind,
            valid_until=request.valid_until,
            set_valid_until="valid_until" in request.model_fields_set,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    if memory is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    return _memory_response(memory)


@router.delete("/{memory_id}", response_model=MemoryDeleteResponse)
async def delete_memory_endpoint(
    memory_id: UUID = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> MemoryDeleteResponse:
    deleted = await delete_memory(current_user.user_id, str(memory_id))
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    return MemoryDeleteResponse(status="deleted")


@router.post("/recall", response_model=list[MemoryRecallMatchResponse])
async def recall_memory_endpoint(
    request: MemoryRecallRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    matches = (
        await recall_archival_matches(
            current_user.user_id,
            request.query,
            agent_id=request.agent_id,
            limit=request.limit,
        )
        or []
    )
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
