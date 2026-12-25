from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode


def missing(agent_id: str) -> None:
    raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, f"Agent '{agent_id}' not found.")
