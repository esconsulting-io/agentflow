"""Memory API endpoints for viewing and managing agent memory blocks."""

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel

from framework.database.connection import get_database
from framework.memory.memory_service import delete_user_memory, update_user_memory
from framework.middleware.auth0_middleware import Auth0User, get_current_user

router = APIRouter(prefix="/memory", tags=["Memory"])


class MemoryBlockResponse(BaseModel):
    block_type: str
    content: str
    updated_at: str


class MemoryBlockUpdateRequest(BaseModel):
    content: str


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
async def get_memory_block(
    block_type: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    db = await get_database()
    block = await db.get_memory_block(current_user.auth0_user_id, "user", current_user.auth0_user_id, block_type)
    if not block:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory block not found")
    return MemoryBlockResponse(
        block_type=block.block_type,
        content=block.content,
        updated_at=block.updated_at.isoformat(),
    )


@router.put("/blocks/{block_type}")
async def update_memory_block(
    request: MemoryBlockUpdateRequest,
    block_type: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    if block_type != "core":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only 'core' block type is supported")
    try:
        result = await update_user_memory(current_user.auth0_user_id, request.content)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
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
    if block_type != "core":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only 'core' block type is supported")
    deleted = await delete_user_memory(current_user.auth0_user_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory block not found")
    return {"status": "deleted"}
