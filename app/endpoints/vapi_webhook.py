"""
Vapi voice call webhook receiver and call status polling endpoint.

- POST /api/vapi/webhook — receives real-time events from Vapi during calls
- GET  /api/v1/calls/{vapi_call_id} — returns current call state for frontend polling
- GET  /api/calls/{vapi_call_id} — compatibility path for the current SPA call display
"""

import hmac
import os
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.endpoints.principal_guards import is_tenant_admin_user_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import local_development_features_enabled, settings
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from tools.calls.call_state import (
    VapiCallState,
    append_transcript,
    duration_seconds_from_vapi_data,
    finalize_call,
    find_active_by_phone,
    get_call,
    set_conversation,
    update_status,
)

logger = get_logger()
router = APIRouter(tags=["vapi"])


_VAPI_SECRET_LOGGED = False
_VAPI_SECRET_DEV_SKIP_ENVIRONMENTS = frozenset({"dev", "development", "test", "testing", "local"})


def _can_skip_vapi_secret() -> bool:
    environment = os.getenv("ENVIRONMENT", "dev").strip().lower()
    return environment in _VAPI_SECRET_DEV_SKIP_ENVIRONMENTS and local_development_features_enabled()


async def _is_tenant_admin(current_user: AuthenticatedPrincipal) -> bool:
    return await is_tenant_admin_user_principal(
        current_user, detail="Tenant admin permission required for this call lookup."
    )


async def _caller_can_access_call(state: VapiCallState, current_user: AuthenticatedPrincipal) -> bool:
    if state.tenant_id != current_user.tenant_name:
        return False
    if state.user_id == current_user.user_id:
        return True
    return await _is_tenant_admin(current_user)


def _verify_vapi_secret(request: Request) -> bool:
    """Verify the x-vapi-secret header matches the configured webhook secret.

    In local/dev/test environments, including when ENVIRONMENT is unset,
    verification is skipped when VAPI_WEBHOOK_SECRET is not configured. In
    all other environments, a missing secret causes rejection so
    misconfiguration cannot silently disable authentication.
    """
    global _VAPI_SECRET_LOGGED  # noqa: PLW0603
    secret = os.getenv("VAPI_WEBHOOK_SECRET")
    if not secret:
        is_dev = _can_skip_vapi_secret()
        if not _VAPI_SECRET_LOGGED:
            if is_dev:
                logger.warning("VAPI_WEBHOOK_SECRET not set — webhook accepts all requests (dev only)")
            else:
                logger.error(
                    f"VAPI_WEBHOOK_SECRET not set — rejecting all webhook requests environment={settings.ENVIRONMENT!r}"
                )
            _VAPI_SECRET_LOGGED = True
        return is_dev
    return hmac.compare_digest(
        request.headers.get("x-vapi-secret", ""),
        secret,
    )


@router.post("/api/vapi/webhook")
async def vapi_webhook(request: Request) -> JSONResponse:
    """Receive Vapi server events. Returns 200 immediately for all informational events."""
    if not _verify_vapi_secret(request):
        return JSONResponse(status_code=401, content={"error": "Invalid webhook secret"})

    body: dict[str, Any] = await request.json()
    message = body.get("message", {})
    event_type = message.get("type", "")
    call_obj = message.get("call", {})
    vapi_call_id = call_obj.get("id") or message.get("callId") or ""

    if not vapi_call_id:
        logger.warning(f"Vapi webhook received {event_type or 'unknown'} event with no call ID; dropping")
        return JSONResponse(status_code=200, content={})

    if event_type == "status-update":
        status = message.get("status", "")
        logger.info(f"Vapi status-update for {vapi_call_id}: {status}")
        await update_status(vapi_call_id, status)

    elif event_type == "transcript":
        role = message.get("role", "unknown")
        transcript_type = message.get("transcriptType", "partial")
        text = message.get("transcript", "")
        await append_transcript(
            vapi_call_id,
            role=role,
            text=text,
            is_final=(transcript_type == "final"),
        )

    elif event_type == "conversation-update":
        messages = message.get("messagesOpenAIFormatted") or message.get("messages") or []
        await set_conversation(vapi_call_id, messages)

    elif event_type == "end-of-call-report":
        artifact = message.get("artifact", {})
        ended_reason = message.get("endedReason", call_obj.get("endedReason"))
        raw_messages = artifact.get("messages") or []

        duration = duration_seconds_from_vapi_data(call_obj)

        recording = artifact.get("recording") or {}
        recording_url = recording.get("url") or call_obj.get("recordingUrl")

        logger.info(f"Vapi end-of-call-report for {vapi_call_id}: reason={ended_reason}")
        await finalize_call(
            vapi_call_id,
            ended_reason=ended_reason,
            summary=artifact.get("summary") or call_obj.get("summary"),
            recording_url=recording_url,
            messages=raw_messages,
            duration_seconds=duration,
            cost=call_obj.get("cost"),
        )

    return JSONResponse(status_code=200, content={})


@router.get("/api/v1/calls/lookup/by-phone")
@router.get("/api/calls/lookup/by-phone")
async def lookup_call_by_phone(
    phone_number: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> JSONResponse:
    """Find the most recent call to a phone number. Used by the frontend before vapi_call_id is known."""
    is_tenant_admin = await _is_tenant_admin(current_user)
    try:
        state = await find_active_by_phone(
            phone_number,
            tenant_id=current_user.tenant_name,
            user_id=None if is_tenant_admin else current_user.user_id,
        )
    except ToolError as exc:
        return JSONResponse(status_code=400, content={"error": exc.message})
    if not state:
        return JSONResponse(status_code=404, content={"error": "No call found for this number"})
    return JSONResponse(status_code=200, content=state.to_dict())


@router.get("/api/v1/calls/{vapi_call_id}")
@router.get("/api/calls/{vapi_call_id}")
async def get_call_status(
    vapi_call_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> JSONResponse:
    """Return current call state for frontend polling."""
    state = await get_call(vapi_call_id)
    if not state or not await _caller_can_access_call(state, current_user):
        return JSONResponse(status_code=404, content={"error": "Call not found"})
    return JSONResponse(status_code=200, content=state.to_dict())
