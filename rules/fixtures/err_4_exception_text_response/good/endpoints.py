# path: agentflow_core/app/endpoints/example.py
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from agentflow_core.app.api_errors import ApiError
from agentflow_core.domain_errors import DomainOperationError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.logging import get_logger
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.streaming.event_json import create_error_event

logger = get_logger(__name__)


async def authored_message_redacted_details(runner):
    try:
        return await runner.run()
    except RuntimeError as exc:
        logger.error("Sandbox run failed", event="sandbox.run_failed", exc_info=True)
        raise ApiError(
            503,
            ErrorCode.UNAVAILABLE,
            "The sandbox is unavailable. Try again shortly.",
            {"error_type": type(exc).__name__, "error": redact_text(str(exc), max_chars=500)},
        ) from exc


async def redacted_value_details(client):
    try:
        return await client.fetch()
    except ConnectionError as exc:
        raise ApiError(502, ErrorCode.UPSTREAM, "The provider did not answer.", details=redact_value(exc.args)) from exc


async def domain_error_message_is_authored(service):
    try:
        return await service.run()
    except DomainOperationError as exc:
        raise ApiError(409, ErrorCode.CONFLICT, str(exc)) from exc


async def domain_subclass_in_this_file(service):
    try:
        return await service.run()
    except QuotaReached as exc:
        raise ApiError(503, ErrorCode.UNAVAILABLE, str(exc)) from exc


async def client_errors_are_out_of_scope(parser, payload):
    try:
        return parser.parse(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def http_exception_passed_on(handler):
    try:
        return await handler()
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


async def structured_fields_are_not_text(client):
    try:
        return await client.fetch()
    except ProviderError as exc:
        raise HTTPException(exc.response.status_code, f"Provider failed ({type(exc).__name__}).") from exc


def sanctioned_frame_builder(error):
    try:
        return error.render()
    except KeyError as exc:
        return create_error_event(exc)


class QuotaReached(DomainOperationError):
    pass


class ProviderError(Exception):
    response = None
