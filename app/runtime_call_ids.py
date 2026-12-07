"""Runtime call-id admission shared by the chat, sub-agent and direct-run start paths."""

from fastapi import HTTPException

from framework.cancellation import is_call_active


async def ensure_runtime_call_id_available(call_id: str) -> None:
    if await is_call_active(call_id):
        raise HTTPException(status_code=409, detail=f"Active call_id already exists: {call_id}")
