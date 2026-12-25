# path: agentflow_core/app/endpoints/example.py
from fastapi import HTTPException, status
from fastapi.responses import JSONResponse

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode


async def sandbox(runner):
    try:
        return await runner.run()
    except RuntimeError as exc:
        raise ApiError(503, ErrorCode.UNAVAILABLE, str(exc)) from exc  # expect: ERR-4/exception-text-response


async def upload(parser, payload):
    try:
        return parser.parse(payload)
    except ValueError as exc:
        raise ApiError(500, ErrorCode.INTERNAL, message=f"Bad: {exc}") from exc  # expect: ERR-4/exception-text-response


async def redacted_message_is_not_authored(client):
    try:
        return await client.fetch()
    except ConnectionError as exc:
        raise ApiError(502, ErrorCode.UPSTREAM, redact_text(str(exc))) from exc  # expect: ERR-4/exception-text-response


async def raw_details(client):
    try:
        return await client.fetch()
    except ConnectionError as exc:
        raise ApiError(502, ErrorCode.UPSTREAM, "No.", {"error": str(exc)})  # expect: ERR-4/exception-text-response


async def http_exception(client):
    try:
        return await client.fetch()
    except OSError as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))  # expect: ERR-4/exception-text-response


async def unknown_status(client):
    try:
        return await client.fetch()
    except ProviderError as e:
        raise HTTPException(e.status_code, e.response.text) from e  # expect: ERR-4/exception-text-response


async def through_a_local(client):
    try:
        return await client.fetch()
    except OSError as e:
        message = "Fetch failed: " + repr(e)
        raise HTTPException(status_code=500, detail=message) from e  # expect: ERR-4/exception-text-response


async def json_body(validator, body):
    try:
        return validator.validate(body)
    except ValidationError as e:
        return JSONResponse(status_code=500, content={"errors": e.errors()})  # expect: ERR-4/exception-text-response


def stream_frame(error):
    try:
        return error.render()
    except KeyError as exc:
        return {"type": "error", "content": {"error_message": f"{exc}"}}  # expect: ERR-4/exception-text-response


async def domain_and_runtime(service):
    try:
        return await service.run()
    except (DomainOperationError, RuntimeError) as exc:
        raise ApiError(500, ErrorCode.INTERNAL, exc.args[0]) from exc  # expect: ERR-4/exception-text-response


def redact_text(value: str) -> str:
    return value


class ProviderError(Exception):
    status_code = 502


class ValidationError(Exception):
    def errors(self) -> list[dict]:
        return []


class DomainOperationError(Exception):
    pass
