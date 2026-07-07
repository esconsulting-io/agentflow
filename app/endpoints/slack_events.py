"""Public Slack HTTP callbacks for AgentFlow Slack Agent."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from config.settings import settings
from framework.database.connection import validate_tenant_name
from framework.logging.enhanced_logger import get_logger
from framework.services.slack_integration_service import get_slack_integration_service
from framework.slack.http_dispatcher import get_slack_http_dispatcher
from framework.slack.http_events import (
    SlackHttpRequestError,
    parse_slack_interactivity_body,
    parse_slack_json_body,
    verify_slack_http_signature,
)

logger = get_logger()
router = APIRouter(prefix="/slack", tags=["slack"])


@router.post("/events")
async def receive_slack_event(request: Request) -> dict[str, Any]:
    body = await _verified_slack_body(request, signing_secret=settings.SLACK_SIGNING_SECRET)
    payload = parse_slack_json_body(body)

    callback_type = payload.get("type")
    if callback_type == "url_verification":
        challenge = payload.get("challenge")
        if not isinstance(challenge, str) or not challenge:
            raise HTTPException(status_code=400, detail="Slack URL verification challenge is missing.")
        return {"challenge": challenge}
    if callback_type != "event_callback":
        return {"ok": True}

    await get_slack_http_dispatcher().enqueue_event_callback(payload)
    return {"ok": True}


@router.post("/interactivity")
async def receive_slack_interactivity(request: Request) -> dict[str, bool]:
    body = await _verified_slack_body(request, signing_secret=settings.SLACK_SIGNING_SECRET)
    payload = parse_slack_interactivity_body(body)
    await get_slack_http_dispatcher().enqueue_interactivity(payload)
    return {"ok": True}


@router.post("/tenants/{tenant_id}/events", name="receive_tenant_slack_event")
async def receive_tenant_slack_event(
    tenant_id: str,
    request: Request,
) -> dict[str, Any]:
    tenant = _validated_tenant_path(tenant_id)
    signing_secret = await get_slack_integration_service().get_app_signing_secret(tenant_id=tenant)
    body = await _verified_slack_body(request, signing_secret=signing_secret, tenant_id=tenant)
    payload = parse_slack_json_body(body)

    callback_type = payload.get("type")
    if callback_type == "url_verification":
        challenge = payload.get("challenge")
        if not isinstance(challenge, str) or not challenge:
            raise HTTPException(status_code=400, detail="Slack URL verification challenge is missing.")
        return {"challenge": challenge}
    if callback_type != "event_callback":
        return {"ok": True}

    await get_slack_http_dispatcher().enqueue_event_callback(payload, tenant)
    return {"ok": True}


@router.post("/tenants/{tenant_id}/interactivity", name="receive_tenant_slack_interactivity")
async def receive_tenant_slack_interactivity(
    tenant_id: str,
    request: Request,
) -> dict[str, bool]:
    tenant = _validated_tenant_path(tenant_id)
    signing_secret = await get_slack_integration_service().get_app_signing_secret(tenant_id=tenant)
    body = await _verified_slack_body(request, signing_secret=signing_secret, tenant_id=tenant)
    payload = parse_slack_interactivity_body(body)
    await get_slack_http_dispatcher().enqueue_interactivity(payload, tenant)
    return {"ok": True}


def _validated_tenant_path(tenant_id: str) -> str:
    try:
        return validate_tenant_name(tenant_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Slack tenant callback route not found.") from exc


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
        detail = str(exc)
        signing_secret_missing = detail == "SLACK_SIGNING_SECRET must be configured."
        status_code = 503 if signing_secret_missing else 401
        response_detail = "Slack integration not available." if signing_secret_missing else detail
        logger.warning(
            "Rejected Slack HTTP callback",
            event="slack_http_rejected",
            data={"reason": detail, "tenant_id": tenant_id},
        )
        raise HTTPException(status_code=status_code, detail=response_detail) from exc
    return body
