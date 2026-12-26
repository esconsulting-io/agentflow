"""Public Slack HTTP callbacks for AgentFlow Slack Agent."""

from __future__ import annotations

import asyncio
from typing import Any, Literal
import uuid

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from agentflow_core.app.api_errors import ApiError
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import validate_tenant_name
from agentflow_core.error_codes import ErrorCode
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.slack.commands import parse_slack_command
from agentflow_core.slack.http_dispatcher import SlackHttpDispatcher, get_slack_http_dispatcher
from agentflow_core.slack.http_events import (
    SlackHttpRequestError,
    parse_slack_interactivity_body,
    parse_slack_json_body,
    verify_slack_http_signature,
)
from agentflow_core.slack.slack_integration_service import (
    DEFAULT_SLACK_BOT_ID,
    SlackIntegrationError,
    get_slack_integration_service,
)
from agentflow_core.slack.turn_job import SlackTurnJob, queue_slack_turn

logger = get_logger()
router = APIRouter(prefix="/slack", tags=["slack"])


@router.post("/tenants/{tenant_id}/commands", name="receive_tenant_slack_command")
async def receive_tenant_slack_command(
    tenant_id: str,
    request: Request,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> dict[str, str]:
    tenant = _validated_tenant_path(tenant_id)
    try:
        async with asyncio.timeout(2.5):
            service = get_slack_integration_service(bot_id)
            secret = await service.get_app_signing_secret(tenant_id=tenant)
            body = await _verified_slack_body(request, signing_secret=secret, tenant_id=tenant)
            if len(body) > 65536:
                raise ApiError(413, ErrorCode.REQUEST_TOO_LARGE, "Slack command body is too large.")
            try:
                command = parse_slack_command(body)
            except SlackHttpRequestError as exc:
                raise ApiError(400, ErrorCode.SLACK_COMMAND_INVALID, str(exc)) from exc
            bot = await service.require_bot(tenant_id=tenant)
            if command.command not in bot.commands:
                raise ApiError(400, ErrorCode.SLACK_COMMAND_MISSING, "This command is not configured for this bot.")
            installation = await service.require_enabled_installation(tenant_id=tenant, slack_team_id=command.team_id)
            if str(installation.app_id) != command.api_app_id:
                raise ApiError(403, ErrorCode.SLACK_APP_MISMATCH, "Slack app identity does not match this bot.")
            if not command.text.strip():
                return {"response_type": "ephemeral", "text": "Add a message after the command."}
            await queue_slack_turn(
                tenant_id=tenant,
                request=SlackTurnJob(bot_id=bot_id, kind="command", payload=command.model_dump(mode="json")),
                delivery_id=str(command.invocation_id),
            )
    except SlackIntegrationError as exc:
        raise ApiError(403, ErrorCode.SLACK_WORKSPACE_DENIED, "Slack bot is not available for this workspace.") from exc
    except TimeoutError as exc:
        raise ApiError(503, ErrorCode.SLACK_ACCEPT_TIMEOUT, "The Slack request could not be accepted in time.") from exc
    return {"response_type": "ephemeral", "text": "Your request has been queued."}


class SlackChallengeResponse(BaseModel):
    challenge: str


class SlackEventAcknowledgement(BaseModel):
    ok: Literal[True]


@router.post("/events", response_model=SlackChallengeResponse | SlackEventAcknowledgement)
async def receive_slack_event(request: Request) -> SlackChallengeResponse | SlackEventAcknowledgement:
    body = await _verified_slack_body(request, signing_secret=_signing_secret())
    payload = parse_slack_json_body(body)

    callback_type = payload.get("type")
    if callback_type == "url_verification":
        challenge = payload.get("challenge")
        if not isinstance(challenge, str) or not challenge:
            raise ApiError(400, ErrorCode.SLACK_CHALLENGE_MISSING, "Slack URL verification challenge is missing.")
        return SlackChallengeResponse(challenge=challenge)
    if callback_type != "event_callback":
        return SlackEventAcknowledgement(ok=True)

    await get_slack_http_dispatcher().enqueue_event_callback(payload)
    return SlackEventAcknowledgement(ok=True)


@router.post("/interactivity", response_model=dict[str, bool])
async def receive_slack_interactivity(request: Request) -> Response:
    body = await _verified_slack_body(request, signing_secret=_signing_secret())
    payload = parse_slack_interactivity_body(body)
    return await _accept_interactivity(get_slack_http_dispatcher(), payload, tenant_id=None)


@router.post(
    "/tenants/{tenant_id}/events",
    name="receive_tenant_slack_event",
    response_model=SlackChallengeResponse | SlackEventAcknowledgement,
)
async def receive_tenant_slack_event(
    tenant_id: str,
    request: Request,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackChallengeResponse | SlackEventAcknowledgement:
    tenant = _validated_tenant_path(tenant_id)
    signing_secret = await get_slack_integration_service(bot_id).get_app_signing_secret(tenant_id=tenant)
    body = await _verified_slack_body(request, signing_secret=signing_secret, tenant_id=tenant)
    payload = parse_slack_json_body(body)

    callback_type = payload.get("type")
    if callback_type == "url_verification":
        challenge = payload.get("challenge")
        if not isinstance(challenge, str) or not challenge:
            raise ApiError(400, ErrorCode.SLACK_CHALLENGE_MISSING, "Slack URL verification challenge is missing.")
        return SlackChallengeResponse(challenge=challenge)
    if callback_type != "event_callback":
        return SlackEventAcknowledgement(ok=True)

    await get_slack_http_dispatcher(bot_id).enqueue_event_callback(payload, tenant)
    return SlackEventAcknowledgement(ok=True)


@router.post(
    "/tenants/{tenant_id}/interactivity", name="receive_tenant_slack_interactivity", response_model=dict[str, bool]
)
async def receive_tenant_slack_interactivity(
    tenant_id: str,
    request: Request,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> Response:
    tenant = _validated_tenant_path(tenant_id)
    signing_secret = await get_slack_integration_service(bot_id).get_app_signing_secret(tenant_id=tenant)
    body = await _verified_slack_body(request, signing_secret=signing_secret, tenant_id=tenant)
    payload = parse_slack_interactivity_body(body)
    return await _accept_interactivity(get_slack_http_dispatcher(bot_id), payload, tenant_id=tenant)


async def _accept_interactivity(
    dispatcher: SlackHttpDispatcher, payload: dict[str, Any], *, tenant_id: str | None
) -> Response:
    """Answer a modal interaction inline in Slack's 3-second window; queue every other interaction durably."""
    try:
        inline = await dispatcher.respond_interactivity(payload, tenant_id)
    except TimeoutError as exc:
        raise ApiError(503, ErrorCode.SLACK_ACCEPT_TIMEOUT, "The Slack request could not be answered in time.") from exc
    if inline is None:
        await dispatcher.enqueue_interactivity(payload, tenant_id)
        return JSONResponse({"ok": True})
    # Slack closes a submitted modal on an empty 200; any body must be a response_action.
    return JSONResponse(inline) if inline else Response(status_code=200)


def _signing_secret() -> str | None:
    configured = settings.SLACK_SIGNING_SECRET
    return configured.get_secret_value() if configured else None


def _validated_tenant_path(tenant_id: str) -> str:
    try:
        return validate_tenant_name(tenant_id)
    except ValueError as exc:
        raise ApiError(404, ErrorCode.SLACK_CALLBACK_NOT_FOUND, "Slack tenant callback route not found.") from exc


async def _verified_slack_body(request: Request, *, signing_secret: str | None, tenant_id: str | None = None) -> bytes:
    body = await request.body()
    try:
        verify_slack_http_signature(
            signing_secret=signing_secret,
            timestamp=request.headers.get("x-slack-request-timestamp"),
            signature=request.headers.get("x-slack-signature"),
            body=body,
            max_age_seconds=settings.SLACK_EVENT_MAX_AGE_SECONDS,
        )
    except SlackHttpRequestError as exc:
        logger.warning(
            "Rejected Slack HTTP callback",
            event="slack_http_rejected",
            data={"reason": str(exc), "tenant_id": tenant_id},
        )
        # A missing signing secret is our outage (503); anything else is a request Slack must re-sign (401).
        status_code = 401 if signing_secret else 503
        response_detail = "Slack request verification failed." if signing_secret else "Slack integration not available."
        raise ApiError(status_code, ErrorCode.SLACK_VERIFICATION_FAILED, response_detail) from exc
    return body
