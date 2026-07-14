import asyncio
import json
import re
from typing import Annotated, Any

import httpx
from pydantic import Field

from config.settings import MAIN_AGENT_NAME, settings
from framework import ToolRuntimeContext, tool
from framework.artifacts import ProgressPhrase
from framework.context.tool_context import get_tenant_context
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text, redact_value
from tools.calls.call_state import duration_seconds_from_vapi_data, join_transcript, normalized_messages
from tools.calls.phone import E164_PHONE_PATTERN, normalize_phone_number

logger = get_logger()

VAPI_BASE_URL = "https://api.vapi.ai"
POLL_INTERVAL_SECONDS = 5
POLL_TIMEOUT_SECONDS = 600
TOOL_TIMEOUT_SECONDS = POLL_TIMEOUT_SECONDS + 60
MAX_CALL_OBJECTIVE_CHARS = 1000
MAX_CALL_CONTEXT_CHARS = 4000
MAX_CALL_FIRST_MESSAGE_CHARS = 500
_TOOL_NAME = "make_call"
_PHONE_IN_TEXT_RE = re.compile(r"(?<!\w)\+?[1-9]\d{7,14}(?!\w)")
# Emitted by the framework Tool wrapper; the call body owns Vapi state, not a
# duplicate progress-emitter loop. The first phase is emitted immediately, then
# one phase every interval while the Vapi poll is still active. Calls shorter
# than the full-sequence window intentionally show only the phases they lived
# through.
_CALL_PROGRESS_UPDATES = (
    ProgressPhrase(phase="starting", status="Starting the call..."),
    ProgressPhrase(phase="dialing", status="Dialing the contact..."),
    ProgressPhrase(phase="waiting", status="Waiting for pickup..."),
    ProgressPhrase(phase="monitoring", status="Monitoring the conversation..."),
    ProgressPhrase(phase="finishing", status="Waiting for the call to finish..."),
)
_CALL_PROGRESS_UPDATE_INTERVAL_SECONDS = 10.0
_CALL_PROGRESS_FULL_SEQUENCE_MIN_SECONDS = _CALL_PROGRESS_UPDATE_INTERVAL_SECONDS * (len(_CALL_PROGRESS_UPDATES) - 1)
E164PhoneNumber = Annotated[str, Field(min_length=1, max_length=16, pattern=E164_PHONE_PATTERN)]
CallObjective = Annotated[str, Field(min_length=1, max_length=MAX_CALL_OBJECTIVE_CHARS)]
CallContext = Annotated[str, Field(min_length=1, max_length=MAX_CALL_CONTEXT_CHARS)]
CallFirstMessage = Annotated[str, Field(min_length=1, max_length=MAX_CALL_FIRST_MESSAGE_CHARS)]


def _vapi_headers() -> dict[str, str]:
    if not settings.VAPI_API_KEY:
        raise ToolError(
            "VAPI_API_KEY not configured in settings",
            tool_name=_TOOL_NAME,
            error_type="CONFIGURATION_ERROR",
            is_retryable=False,
        )
    return {
        "Authorization": f"Bearer {settings.VAPI_API_KEY}",
        "Content-Type": "application/json",
    }


def _mask_phone_number(phone_number: str) -> str:
    digits = "".join(ch for ch in phone_number if ch.isdigit())
    if len(digits) <= 4:
        return "[redacted]"
    return f"+***{digits[-4:]}"


def _redacted_vapi_response(response: httpx.Response) -> str:
    """Strip secrets and phone numbers from a Vapi error body before logging.

    ``redact_value``/``redact_text`` already drop secret-bearing keys and bound
    size; the only Vapi-specific gap is the customer phone number, so phone
    digits are masked as a thin post-pass rather than re-walking the structure.
    """
    try:
        body = response.json()
    except ValueError:
        return _PHONE_IN_TEXT_RE.sub("[REDACTED_PHONE]", redact_text(response.text, max_chars=1000))
    redacted = redact_value(body, max_depth=4, max_items=20, max_string=1000)
    serialized = json.dumps(redacted, sort_keys=True, default=str)
    return _PHONE_IN_TEXT_RE.sub("[REDACTED_PHONE]", serialized)


def _build_system_message(objective: str, context: str | None, contact_name: str | None) -> str:
    parts = [
        "You are a voice assistant making an outbound call on behalf of the Syncly team.",
        f"Your objective for this call: {objective}",
    ]
    if contact_name:
        parts.append(f"You are speaking with {contact_name}.")
    if context:
        parts.append(f"Background context:\n{context}")
    parts.append(
        "Be professional, concise, and friendly. "
        "Stay focused on the objective. "
        "If the person is unavailable or asks to be called back, acknowledge and end politely."
    )
    return "\n\n".join(parts)


async def _initiate_call(
    phone_number: str,
    system_message: str,
    first_message: str | None,
    contact_name: str | None,
) -> dict[str, Any]:
    if not settings.VAPI_PHONE_NUMBER_ID:
        raise ToolError(
            "VAPI_PHONE_NUMBER_ID not configured in settings",
            tool_name=_TOOL_NAME,
            error_type="CONFIGURATION_ERROR",
            is_retryable=False,
        )
    phone_number_id = settings.VAPI_PHONE_NUMBER_ID

    assistant_config: dict[str, Any] = {
        "transcriber": {"provider": "deepgram", "model": "nova-3"},
        "model": {
            "provider": "openai",
            "model": "gpt-4o",
            "messages": [{"role": "system", "content": system_message}],
        },
        "voice": {"provider": "11labs", "voiceId": "21m00Tcm4TlvDq8ikWAM"},
    }

    webhook_base = settings.VAPI_WEBHOOK_BASE_URL
    if webhook_base:
        assistant_config["serverUrl"] = f"{webhook_base.rstrip('/')}/api/vapi/webhook"
        assistant_config["serverMessages"] = [
            "status-update",
            "transcript",
            "conversation-update",
            "end-of-call-report",
        ]

    payload: dict[str, Any] = {
        "assistant": assistant_config,
        "phoneNumberId": phone_number_id,
        "customer": {"number": phone_number},
    }

    if first_message:
        payload["assistant"]["firstMessage"] = first_message
    if contact_name:
        payload["customer"]["name"] = contact_name

    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            f"{VAPI_BASE_URL}/call",
            headers=_vapi_headers(),
            json=payload,
        )
        if response.status_code not in (200, 201):
            raise ToolError(
                f"Vapi API error (status {response.status_code}): {_redacted_vapi_response(response)}",
                tool_name=_TOOL_NAME,
                error_type="PROVIDER_ERROR",
                is_retryable=True,
            )
        return response.json()


async def _poll_call_status(call_id: str) -> dict[str, Any]:
    """Poll Vapi REST API until the call reaches a terminal state.

    Each poll cycle updates the in-memory call state (status + transcript)
    so the frontend sees live progress via GET /api/v1/calls/{id}. Webhooks
    enrich the same state when reachable; this loop ensures it stays current
    regardless.
    """
    from tools.calls.call_state import get_call, update_from_rest_poll

    elapsed = 0
    async with httpx.AsyncClient(timeout=30.0) as client:
        while elapsed < POLL_TIMEOUT_SECONDS:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            elapsed += POLL_INTERVAL_SECONDS

            local_state = await get_call(call_id)
            if local_state and local_state.status == "ended":
                logger.info(f"Call {call_id} ended (detected via webhook state)")
                try:
                    response = await client.get(
                        f"{VAPI_BASE_URL}/call/{call_id}",
                        headers=_vapi_headers(),
                    )
                    if response.status_code == 200:
                        return response.json()
                except httpx.HTTPError:
                    pass
                return _call_state_to_vapi_data(local_state)

            try:
                response = await client.get(
                    f"{VAPI_BASE_URL}/call/{call_id}",
                    headers=_vapi_headers(),
                )
            except httpx.HTTPError as exc:
                logger.warning(f"Vapi poll request failed for call {call_id}: {exc}")
                continue
            if response.status_code != 200:
                logger.warning(f"Vapi poll returned {response.status_code} for call {call_id}")
                continue

            try:
                data = response.json()
            except (ValueError, KeyError) as exc:
                logger.warning(f"Vapi poll JSON decode failed for call {call_id}: {exc}")
                continue

            await update_from_rest_poll(call_id, data)
            if data.get("status") == "ended":
                return data

    raise ToolError(
        f"Call {call_id} did not complete within {POLL_TIMEOUT_SECONDS}s",
        tool_name=_TOOL_NAME,
        error_type="TIMEOUT",
        is_retryable=True,
    )


def _call_state_to_vapi_data(state: Any) -> dict[str, Any]:
    """Convert in-memory VapiCallState to a dict matching Vapi REST shape."""
    return {
        "id": state.vapi_call_id,
        "status": state.status,
        "endedReason": state.ended_reason,
        "transcript": join_transcript(state.transcript_messages or []),
        "summary": state.summary,
        "recordingUrl": state.recording_url,
        "cost": state.cost,
    }


def _fill_result_from_state(result: dict[str, Any], state: Any | None) -> dict[str, Any]:
    if state is None:
        return result
    state_messages = getattr(state, "transcript_messages", None)
    if not result.get("transcript_messages") and state_messages:
        result["transcript_messages"] = list(state_messages)
    if not result.get("transcript") and state_messages:
        result["transcript"] = join_transcript(state_messages)
    if not result.get("summary") and getattr(state, "summary", None):
        result["summary"] = state.summary
    if not result.get("recording_url") and getattr(state, "recording_url", None):
        result["recording_url"] = state.recording_url
    if result.get("duration_seconds") is None and getattr(state, "duration_seconds", None) is not None:
        result["duration_seconds"] = state.duration_seconds
    if result.get("cost") is None and getattr(state, "cost", None) is not None:
        result["cost"] = state.cost
    if (not result.get("ended_reason") or result.get("ended_reason") == "unknown") and getattr(
        state, "ended_reason", None
    ):
        result["ended_reason"] = state.ended_reason
    if not result.get("phone_number") and getattr(state, "phone_number", None):
        result["phone_number"] = state.phone_number
    if "contact_name" not in result:
        result["contact_name"] = getattr(state, "contact_name", None)
    return result


def _extract_result(call_data: dict[str, Any]) -> dict[str, Any]:
    ended_reason = call_data.get("endedReason", "unknown")
    transcript = call_data.get("transcript", "")

    # Only map to "failed" for reasons that clearly indicate no conversation
    # occurred. If there's transcript content, the call connected and should
    # be treated as completed regardless of Vapi's endedReason.
    hard_fail_reasons = {
        "phone-call-provider-bypass-enabled-but-no-call-received": "failed",
        "customer-did-not-give-microphone-permission": "failed",
    }
    soft_fail_reasons = {
        "assistant-error": "failed",
        "pipeline-error-openai-llm-failed": "failed",
    }
    outcome_reasons = {
        "customer-busy": "busy",
        "customer-did-not-answer": "no_answer",
    }

    if ended_reason in hard_fail_reasons:
        resolved_status = hard_fail_reasons[ended_reason]
    elif ended_reason in outcome_reasons:
        resolved_status = outcome_reasons[ended_reason]
    elif ended_reason in soft_fail_reasons and not transcript:
        resolved_status = soft_fail_reasons[ended_reason]
    else:
        resolved_status = "completed"

    messages = call_data.get("messages")
    transcript_messages = normalized_messages(messages) if isinstance(messages, list) else []

    return {
        "call_id": call_data.get("id"),
        "status": resolved_status,
        "ended_reason": ended_reason,
        "duration_seconds": duration_seconds_from_vapi_data(call_data),
        "transcript": transcript,
        "transcript_messages": transcript_messages,
        "summary": call_data.get("summary", ""),
        "recording_url": call_data.get("recordingUrl"),
        "cost": call_data.get("cost"),
    }


@tool(
    agent=[MAIN_AGENT_NAME],
    name=_TOOL_NAME,
    label="Make Call",
    description=(
        "Place an outbound voice call to a phone number. "
        "A voice agent will conduct the conversation based on the objective you provide. "
        "Returns the normalized phone_number, contact_name, call_id, transcript, and outcome when the call ends. "
        "This tool is long-running — use blocking=false for calls expected to last more than a few seconds."
    ),
    tags=["voice", "call", "phone", "outbound"],
    group="Voice",
    icon="phone",
    require_approval=True,
    show_in_panel=True,
    auth="service",
    supports_async=True,
    progress_updates=_CALL_PROGRESS_UPDATES,
    progress_update_interval_seconds=_CALL_PROGRESS_UPDATE_INTERVAL_SECONDS,
)
async def make_call(
    phone_number: E164PhoneNumber,
    objective: CallObjective,
    context: CallContext | None = None,
    first_message: CallFirstMessage | None = None,
    contact_name: str | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """
    Place an outbound voice call via Vapi.

    Args:
        phone_number: Target phone number in E.164 format (e.g. +14155551234)
        objective: What the call should accomplish — used to instruct the voice agent
        context: Background information the voice agent should know (account details, prior interactions, etc.)
        first_message: Specific opening line for the voice agent to say when the call connects
        contact_name: Name of the person being called, for personalization

    Returns:
        dict: Call outcome including status, transcript, summary, duration, and recording URL
    """
    normalized_phone = normalize_phone_number(phone_number, tool_name=_TOOL_NAME)
    system_message = _build_system_message(objective, context, contact_name)
    tenant_id, user_id = get_tenant_context()
    if not tenant_id or not user_id:
        raise ToolError(
            "Voice calls require tenant and user execution context",
            tool_name=_TOOL_NAME,
            error_type="CONFIGURATION_ERROR",
            is_retryable=False,
        )

    logger.info(f"Initiating voice call to {_mask_phone_number(normalized_phone)}")
    call_data = await _initiate_call(normalized_phone, system_message, first_message, contact_name)
    vapi_call_id = call_data["id"]
    logger.info(f"Call initiated: {vapi_call_id}, polling for completion")

    from tools.calls.call_state import get_call, register_call as register_call_state

    await register_call_state(
        vapi_call_id,
        phone_number=normalized_phone,
        tenant_id=tenant_id,
        user_id=user_id,
        contact_name=contact_name,
        objective=objective,
        tool_call_id=runtime.execution.call_id,
        conversation_id=runtime.conversation.conversation_id,
        root_call_id=runtime.execution.root_call_id,
    )

    completed = await _poll_call_status(vapi_call_id)
    state = await get_call(vapi_call_id)
    # REST data takes precedence: _extract_result builds the result from the Vapi REST
    # response, and _fill_result_from_state only backfills fields the REST response left empty.
    result = _fill_result_from_state(_extract_result(completed), state)
    result.setdefault("phone_number", normalized_phone)
    result.setdefault("contact_name", contact_name)
    logger.info(f"Call {vapi_call_id} finished: status={result['status']}, duration={result['duration_seconds']}s")
    return result


make_call.get().timeout = TOOL_TIMEOUT_SECONDS
make_call.get().inferred_content_type = "json"
