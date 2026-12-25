"""Teams configuration and Microsoft-authenticated channel callbacks."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
import jwt
from pydantic import ValidationError

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import HUMAN_USER, TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.app.teams_operations import current_user_email, enroll_current_user, get_bot, save_bot
from agentflow_core.database.connection import tenant_context, validate_tenant_name
from agentflow_core.database.errors import ConstraintViolation
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.teams.client import require_connector_url, validate_activity_token
from agentflow_core.teams.events import normalize_teams_channel_message
from agentflow_core.teams.jobs import TeamsTurnJob, queue_teams_turn
from agentflow_core.teams.models import TeamsAccountConnection, TeamsBotSettings, TeamsBotView
from agentflow_core.teams.service import list_bots

router = APIRouter(prefix="/teams", tags=["teams"])


async def teams_admin(
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> AuthenticatedPrincipal:
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission is required to configure Teams bots."
    )
    return current_user


# Teams bots of one agent (a handful per agent).
TEAMS_BOT_LIST_LIMIT = 100


@router.get("/bots", response_model=list[TeamsBotView])
async def get_bots(
    request: Request,
    agent_id: Annotated[str, Query(min_length=1, max_length=255)],
    current_user: Annotated[AuthenticatedPrincipal, Depends(teams_admin)],
    limit: Annotated[
        int, Query(ge=1, le=TEAMS_BOT_LIST_LIMIT, description="Most bots to return, by name")
    ] = TEAMS_BOT_LIST_LIMIT,
) -> list[TeamsBotView]:
    bots = await list_bots(agent_id=agent_id, principal_id=current_user.user_id, limit=limit)
    for bot in bots:
        bot.account_email = bot.account_email or current_user.email
        bot.messaging_endpoint = str(
            request.url_for("receive_activity", tenant_id=current_user.tenant_name, bot_id=bot.id)
        )
    return bots


@router.post("/bots", response_model=TeamsBotView)
async def put_bot(
    request: Request,
    payload: TeamsBotSettings,
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            TENANT_ADMIN,
            detail="Tenant admin permission is required to configure Teams bots.",
            principal=Depends(get_current_principal),
        ),
    ],
) -> TeamsBotView:
    try:
        bot_id = await save_bot(payload)
    except ConstraintViolation as exc:
        raise ApiError(
            409, ErrorCode.TEAMS_APP_ASSIGNED, "This Microsoft app is already assigned to another agent."
        ) from exc
    bots = await list_bots(agent_id=payload.agent_id, principal_id=current_user.user_id)
    bot = next(bot for bot in bots if bot.id == bot_id)
    bot.account_email = bot.account_email or current_user.email
    bot.messaging_endpoint = str(request.url_for("receive_activity", tenant_id=current_user.tenant_name, bot_id=bot.id))
    return bot


@router.post("/bots/{bot_id}/connect-account", status_code=204)
async def connect_account(
    bot_id: UUID,
    payload: TeamsAccountConnection,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            HUMAN_USER,
            detail="Connecting Teams requires a human account.",
            principal=Depends(get_current_principal),
        ),
    ],
) -> Response:
    if payload.teams_email is not None:
        await require_tenant_admin_principal(
            current_user,
            detail="Tenant admin permission is required to link a different Teams identity.",
        )
        email = payload.teams_email
    else:
        email = await current_user_email(current_user, credentials.credentials if credentials else None)
    try:
        await enroll_current_user(bot_id=bot_id, principal_id=current_user.user_id, email=email)
    except ConstraintViolation as exc:
        raise ApiError(409, ErrorCode.TEAMS_EMAIL_TAKEN, "This email is already connected to another account.") from exc
    return Response(status_code=204)


@router.post("/tenants/{tenant_id}/bots/{bot_id}/messages", status_code=202, include_in_schema=False)
async def receive_activity(tenant_id: str, bot_id: UUID, request: Request) -> Response:
    try:
        tenant = validate_tenant_name(tenant_id)
    except ValueError as exc:
        raise ApiError(400, ErrorCode.TEAMS_TENANT_INVALID, "Invalid tenant") from exc
    body = await request.body()
    if len(body) > 256_000:
        raise ApiError(413, ErrorCode.REQUEST_TOO_LARGE, "Teams activity is too large")
    try:
        payload = await request.json()
    except ValueError as exc:
        raise ApiError(400, ErrorCode.TEAMS_ACTIVITY_INVALID, "Expected a Teams activity object") from exc
    if not isinstance(payload, dict):
        raise ApiError(400, ErrorCode.TEAMS_ACTIVITY_INVALID, "Expected a Teams activity object")
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not bearer:
        raise ApiError(401, ErrorCode.TEAMS_AUTH_REQUIRED, "Microsoft authentication is required")
    async with tenant_context(tenant):
        bot = await get_bot(bot_id)
        try:
            service_url = require_connector_url(payload.get("serviceUrl", ""))
            await validate_activity_token(bot.client_id, bearer, payload["serviceUrl"])
        except (jwt.InvalidTokenError, ValueError, TypeError) as exc:
            raise ApiError(401, ErrorCode.TEAMS_AUTH_FAILED, "Microsoft activity authentication failed") from exc
        if payload.get("type") != "message":
            return Response(status_code=202)
        from microsoft_teams.api import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: the Teams SDK loads when the first message from a Teams bot arrives
            MessageActivity,
        )

        try:
            activity = MessageActivity.model_validate(payload).model_dump(mode="json", by_alias=True, exclude_none=True)
        except ValidationError as exc:
            raise ApiError(400, ErrorCode.TEAMS_MESSAGE_INVALID, "Invalid Teams message activity") from exc
        message = normalize_teams_channel_message(
            activity,
            tenant_id=bot.microsoft_tenant_id,
            bot_account_id=f"28:{bot.client_id}",
        )
        if message is None:
            raise ApiError(
                403, ErrorCode.TEAMS_TARGET_MISMATCH, "The message does not belong to this Teams bot and tenant"
            )
        if not message.mentions_bot and not bot.thread_replies_enabled:
            return Response(status_code=202)
        activity["serviceUrl"] = service_url
        await queue_teams_turn(tenant_id=tenant, request=TeamsTurnJob(bot_id=bot_id, activity=activity))
    return Response(status_code=202)
