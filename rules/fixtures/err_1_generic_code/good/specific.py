from app.api_errors import ApiError
from framework.error_codes import ErrorCode


def missing(agent_id: str) -> None:
    raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, f"Agent '{agent_id}' not found.")
