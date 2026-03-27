import asyncio
import os
from typing import Any

import httpx

from config.settings import MASTER_AGENT_NAME
from framework import tool
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

VAPI_BASE_URL = "https://api.vapi.ai"
POLL_INTERVAL_SECONDS = 5
POLL_TIMEOUT_SECONDS = 600
TOOL_TIMEOUT_SECONDS = POLL_TIMEOUT_SECONDS + 60


def _vapi_headers() -> dict[str, str]:
    api_key = os.getenv("VAPI_API_KEY")
    if not api_key:
        raise ValueError("VAPI_API_KEY not found in environment variables")
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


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
    phone_number_id = os.getenv("VAPI_PHONE_NUMBER_ID")
    if not phone_number_id:
        raise ValueError("VAPI_PHONE_NUMBER_ID not found in environment variables")

    assistant_config: dict[str, Any] = {
        "transcriber": {"provider": "deepgram", "model": "nova-3"},
        "model": {
            "provider": "openai",
            "model": "gpt-4o",
            "messages": [{"role": "system", "content": system_message}],
        },
        "voice": {"provider": "11labs", "voiceId": "21m00Tcm4TlvDq8ikWAM"},
    }

    webhook_base = os.getenv("VAPI_WEBHOOK_BASE_URL")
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
            raise Exception(f"Vapi API error (status {response.status_code}): {response.text}")
        return response.json()


async def _poll_call_status(call_id: str) -> dict[str, Any]:
    """Poll Vapi until the call reaches a terminal state.

    Uses the in-memory call state (populated by webhooks) as primary source when
    available, falling back to the Vapi REST API. The webhook path receives
    end-of-call-report with full transcript/summary, so it produces richer data
    than the REST endpoint alone.
    """
    from tools.calls.call_state import get_call, update_status

    elapsed = 0
    async with httpx.AsyncClient(timeout=30.0) as client:
        while elapsed < POLL_TIMEOUT_SECONDS:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            elapsed += POLL_INTERVAL_SECONDS

            # Check in-memory state first — webhook finalizes with full
            # transcript/summary data which the REST endpoint may lack.
            local_state = await get_call(call_id)
            if local_state and local_state.status == "ended":
                logger.info("Call %s ended (detected via webhook state)", call_id)
                # Fetch final REST data to merge any fields webhooks didn't cover
                try:
                    response = await client.get(
                        f"{VAPI_BASE_URL}/call/{call_id}",
                        headers=_vapi_headers(),
                    )
                    if response.status_code == 200:
                        return response.json()
                except Exception:
                    pass
                # Webhook data is authoritative — build result from it
                return _call_state_to_vapi_data(local_state)

            try:
                response = await client.get(
                    f"{VAPI_BASE_URL}/call/{call_id}",
                    headers=_vapi_headers(),
                )
            except Exception as exc:
                logger.warning("Vapi poll request failed for call %s: %s", call_id, exc)
                continue
            if response.status_code != 200:
                logger.warning("Vapi poll returned %d for call %s", response.status_code, call_id)
                continue

            try:
                data = response.json()
            except Exception as exc:
                logger.warning("Vapi poll JSON decode failed for call %s: %s", call_id, exc)
                continue

            status = data.get("status")
            if status:
                await update_status(call_id, status)
            if status == "ended":
                return data

    raise TimeoutError(f"Call {call_id} did not complete within {POLL_TIMEOUT_SECONDS}s")


def _call_state_to_vapi_data(state: Any) -> dict[str, Any]:
    """Convert in-memory VapiCallState to a dict matching Vapi REST shape."""
    return {
        "id": state.vapi_call_id,
        "status": state.status,
        "endedReason": state.ended_reason,
        "transcript": "\n".join(
            f"{m['role']}: {m['content']}" for m in (state.transcript_messages or [])
        ),
        "summary": state.summary,
        "recordingUrl": state.recording_url,
        "cost": state.cost,
    }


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

    started_at = call_data.get("startedAt")
    ended_at = call_data.get("endedAt")
    duration = None
    if started_at and ended_at:
        from datetime import datetime

        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(ended_at.replace("Z", "+00:00"))
        duration = int((end - start).total_seconds())

    return {
        "call_id": call_data.get("id"),
        "status": resolved_status,
        "ended_reason": ended_reason,
        "duration_seconds": duration,
        "transcript": transcript,
        "summary": call_data.get("summary", ""),
        "recording_url": call_data.get("recordingUrl"),
        "cost": call_data.get("cost"),
    }


@tool(
    agent=MASTER_AGENT_NAME,
    name="make_call",
    label="Make Call",
    description=(
        "Place an outbound voice call to a phone number. "
        "A voice agent will conduct the conversation based on the objective you provide. "
        "Returns the call transcript and outcome when the call ends. "
        "This tool is long-running — use blocking=false for calls expected to last more than a few seconds."
    ),
    tags=["voice", "call", "phone", "outbound"],
    group="Voice",
    icon="phone",
    icon_type="heroicon",
    require_approval=True,
    show_in_panel=True,
)
async def make_call(
    phone_number: str,
    objective: str,
    context: str | None = None,
    first_message: str | None = None,
    contact_name: str | None = None,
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
    system_message = _build_system_message(objective, context, contact_name)

    logger.info("Initiating voice call to %s", phone_number)
    call_data = await _initiate_call(phone_number, system_message, first_message, contact_name)
    call_id = call_data["id"]
    logger.info("Call initiated: %s, polling for completion", call_id)

    from tools.calls.call_state import register_call as register_call_state

    await register_call_state(
        call_id,
        phone_number=phone_number,
        contact_name=contact_name,
        objective=objective,
    )

    completed = await _poll_call_status(call_id)
    result = _extract_result(completed)
    logger.info("Call %s finished: status=%s, duration=%ss", call_id, result["status"], result["duration_seconds"])
    return result


make_call.get().timeout = TOOL_TIMEOUT_SECONDS
