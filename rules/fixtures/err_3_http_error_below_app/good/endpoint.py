# path: app/endpoints/things.py
from app.api_errors import ApiError
from framework.error_codes import ErrorCode


def get_thing(thing_id: str) -> None:
    raise ApiError(404, ErrorCode.NOT_FOUND, "missing")
