"""Memory API endpoints for viewing and managing agent memory blocks."""

from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel

from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.database.base import MemoryBlockData
from framework.memory.memory_service import (
    BLOCK_SIZE_LIMITS,
    MemoryBlockConflict,
    Scope,
    delete_memory_block,
    get_memory_block,
    list_memory_blocks as list_memory_blocks_service,
    recall_archival_entries,
    update_memory_block_with_expected,
)
from framework.prompts.block_registry import invalidate_user_prompt_block_cache

router = APIRouter(prefix="/memory", tags=["Memory"])

MemoryListScope = Literal["user", "agent", "all"]


class MemoryBlockResponse(BaseModel):
    id: str | None = None
    block_type: str
    content: str
    scope: Literal["user", "agent"]
    agent_id: str | None = None
    created_at: str | None = None
    updated_at: str


class MemoryBlockUpdateRequest(BaseModel):
    content: str
    expected_updated_at: str | None


class MemoryRecallRequest(BaseModel):
    query: str
    agent_id: str | None = None
    limit: int = 10


class MemoryRecallResultResponse(BaseModel):
    content: str
    score: float
    block_type: str
    scope: Literal["user", "agent"]
    agent_id: str | None = None
    line_number: int
    updated_at: str


class MemoryDeleteResponse(BaseModel):
    status: Literal["deleted"]


def _invalidate_user_memory_prompt_cache(current_user: Auth0User, block_type: str) -> None:
    if block_type != "core":
        return
    invalidate_user_prompt_block_cache(
        tenant_id=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )


def _parse_expected_updated_at(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid expected_updated_at") from e
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _memory_scope_from_block(block: MemoryBlockData) -> tuple[Literal["user", "agent"], str | None]:
    subject_type = getattr(block, "subject_type", "user")
    subject_id = getattr(block, "subject_id", "")
    owner_user_id = getattr(block, "owner_user_id", "")
    if subject_type == "agent":
        prefix = f"{owner_user_id}:"
        if subject_id.startswith(prefix):
            return "agent", subject_id[len(prefix) :]
        return "agent", subject_id or None
    return "user", None


def _memory_block_response(block: MemoryBlockData) -> MemoryBlockResponse:
    scope, agent_id = _memory_scope_from_block(block)
    return MemoryBlockResponse(
        id=getattr(block, "id", None),
        block_type=block.block_type,
        content=block.content,
        scope=scope,
        agent_id=agent_id,
        created_at=block.created_at.isoformat() if getattr(block, "created_at", None) else None,
        updated_at=block.updated_at.isoformat(),
    )


@router.get("/blocks", response_model=list[MemoryBlockResponse])
async def list_memory_blocks(
    current_user: Auth0User = Depends(get_current_user),
    scope: MemoryListScope = Query("user", description="Memory scope to list: user, agent, or all"),
    agent_id: str | None = Query(None, description="Required when scope=agent"),
):
    try:
        blocks = await list_memory_blocks_service(
            current_user.auth0_user_id,
            scope=scope,
            agent_id=agent_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return [_memory_block_response(block) for block in blocks]


@router.get("/blocks/{block_type}", response_model=MemoryBlockResponse)
async def get_memory_block_endpoint(
    block_type: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
    scope: Scope = Query("user", description="Memory scope: user or agent"),
    agent_id: str | None = Query(None, description="Required when scope=agent"),
):
    try:
        block = await get_memory_block(current_user.auth0_user_id, block_type, scope=scope, agent_id=agent_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    if not block:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory block not found")
    return _memory_block_response(block)


@router.put("/blocks/{block_type}", response_model=MemoryBlockResponse)
async def update_memory_block_endpoint(
    request: MemoryBlockUpdateRequest,
    block_type: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
    scope: Scope = Query("user", description="Memory scope: user or agent"),
    agent_id: str | None = Query(None, description="Required when scope=agent"),
):
    if block_type not in BLOCK_SIZE_LIMITS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid block type. Must be one of: {', '.join(sorted(BLOCK_SIZE_LIMITS))}",
        )
    try:
        result = await update_memory_block_with_expected(
            current_user.auth0_user_id,
            request.content,
            block_type,
            expected_updated_at=_parse_expected_updated_at(request.expected_updated_at),
            scope=scope,
            agent_id=agent_id,
        )
    except MemoryBlockConflict as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    _invalidate_user_memory_prompt_cache(current_user, block_type)
    return _memory_block_response(result)


@router.delete("/blocks/{block_type}", response_model=MemoryDeleteResponse)
async def delete_memory_block_endpoint(
    block_type: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
    scope: Scope = Query("user", description="Memory scope: user or agent"),
    agent_id: str | None = Query(None, description="Required when scope=agent"),
) -> MemoryDeleteResponse:
    if block_type not in BLOCK_SIZE_LIMITS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid block type. Must be one of: {', '.join(sorted(BLOCK_SIZE_LIMITS))}",
        )
    try:
        deleted = await delete_memory_block(current_user.auth0_user_id, block_type, scope=scope, agent_id=agent_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory block not found")
    _invalidate_user_memory_prompt_cache(current_user, block_type)
    return MemoryDeleteResponse(status="deleted")


@router.post("/recall", response_model=list[MemoryRecallResultResponse])
async def recall_memory_endpoint(
    request: MemoryRecallRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    if request.limit < 1 or request.limit > 50:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="limit must be between 1 and 50")
    results = (
        await recall_archival_entries(
            current_user.auth0_user_id,
            request.query,
            agent_id=request.agent_id,
            limit=request.limit,
        )
        or []
    )
    return [
        MemoryRecallResultResponse(
            content=result.content,
            score=result.score,
            block_type=result.block_type,
            scope=result.scope,
            agent_id=result.agent_id,
            line_number=result.line_number,
            updated_at=result.updated_at.isoformat(),
        )
        for result in results
    ]
