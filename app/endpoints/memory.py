"""Memory API endpoints for viewing and managing agent memory blocks."""

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel

from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.database.connection import get_database
from framework.memory.memory_service import (
    BLOCK_SIZE_LIMITS,
    delete_memory_block,
    get_memory_block,
    update_memory_block,
)
from framework.prompts.block_registry import invalidate_user_prompt_block_cache

router = APIRouter(prefix="/memory", tags=["Memory"])


class MemoryBlockResponse(BaseModel):
    block_type: str
    content: str
    updated_at: str


class MemoryBlockUpdateRequest(BaseModel):
    content: str


def _invalidate_user_memory_prompt_cache(current_user: Auth0User, block_type: str) -> None:
    if block_type != "core":
        return
    invalidate_user_prompt_block_cache(
        tenant_id=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )


@router.get("/blocks")
async def list_memory_blocks(current_user: Auth0User = Depends(get_current_user)):
    db = await get_database()
    blocks = await db.list_memory_blocks(current_user.auth0_user_id, subject_type="user")
    return [
        MemoryBlockResponse(
            block_type=b.block_type,
            content=b.content,
            updated_at=b.updated_at.isoformat(),
        )
        for b in blocks
    ]


@router.get("/blocks/{block_type}")
async def get_memory_block_endpoint(
    block_type: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    block = await get_memory_block(current_user.auth0_user_id, block_type)
    if not block:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory block not found")
    return MemoryBlockResponse(
        block_type=block.block_type,
        content=block.content,
        updated_at=block.updated_at.isoformat(),
    )


@router.put("/blocks/{block_type}")
async def update_memory_block_endpoint(
    request: MemoryBlockUpdateRequest,
    block_type: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    if block_type not in BLOCK_SIZE_LIMITS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid block type. Must be one of: {', '.join(sorted(BLOCK_SIZE_LIMITS))}",
        )
    try:
        result = await update_memory_block(current_user.auth0_user_id, request.content, block_type)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    _invalidate_user_memory_prompt_cache(current_user, block_type)
    return MemoryBlockResponse(
        block_type=result.block_type,
        content=result.content,
        updated_at=result.updated_at.isoformat(),
    )


@router.delete("/blocks/{block_type}")
async def delete_memory_block_endpoint(
    block_type: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    if block_type not in BLOCK_SIZE_LIMITS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid block type. Must be one of: {', '.join(sorted(BLOCK_SIZE_LIMITS))}",
        )
    deleted = await delete_memory_block(current_user.auth0_user_id, block_type)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory block not found")
    _invalidate_user_memory_prompt_cache(current_user, block_type)
    return {"status": "deleted"}
