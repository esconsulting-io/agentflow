"""Runtime call-id admission shared by the chat, sub-agent and direct-run start paths."""

from app.api_errors import ApiError
from framework.cancellation import is_call_active
from framework.error_codes import ErrorCode


async def ensure_runtime_call_id_available(call_id: str) -> None:
    if await is_call_active(call_id):
        raise ApiError(409, ErrorCode.CALL_ID_IN_USE, f"Active call_id already exists: {call_id}")
