# path: agentflow_core/app/endpoints/things.py
from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode


def get_thing(thing_id: str) -> None:
    raise ApiError(404, ErrorCode.NOT_FOUND, "missing")
