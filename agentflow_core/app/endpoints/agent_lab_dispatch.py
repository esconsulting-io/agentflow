"""Verify ordinary dispatch against the persisted Lab lane before admitting a run."""

import hashlib
import json
from typing import Literal

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

from agentflow_core.agent_lab.conversations import (
    AGENT_LAB_CANDIDATE_ID_KEY,
    AGENT_LAB_METADATA_KEY,
    agent_lab_candidate_experiment_id,
    agent_lab_lane_job_id,
    is_agent_lab_session_conversation,
)
from agentflow_core.agent_lab.tool_behavior import lab_tool_needs_live_credentials
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import AGENT_LAB_ORIGIN_TYPE, ConversationData
from agentflow_core.database.connection import get_database
from agentflow_core.database.job_control.job_claim import current_job_claim, lock_processing_claim_in_session
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.tool_behavior import ToolBehavior
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.db_session import session_scope

# These fields affect transport or diagnostics, rather than the compared configuration.
_TRANSPORT_FIELDS = {
    "title",
    "stream",
    "verbose",
    "debug",
    "client_timezone",
    "call_id",
    "durable_cancellation",
    "durable_cancellation_scope_id",
    "callback_url",
    "callback_secret",
}


def _conflict(detail: str) -> HTTPException:
    return ApiError(409, ErrorCode.AGENT_LAB_DISPATCH_CONFLICT, f"Agent Lab {detail}")


def build_stored_dispatch_request(
    candidate, response, *, prompt: str, attachment_ids: list[str], stream: bool
) -> BaseAgentRequest:
    runtime = response.runtime_overrides if response.runtime_overrides is not None else candidate.runtime_overrides
    config = runtime.model_dump(exclude_none=True) if runtime is not None else {}
    if response.effective_config is not None:
        config.update(response.effective_config.runtime_values())
        config.update(
            response.effective_config.model_dump(exclude={"runtime_overrides", "resource_changes"}, exclude_none=True)
        )
    if not isinstance(prompt, str):
        raise ValueError("Missing stored prompt")
    return BaseAgentRequest.model_validate(
        {
            **config,
            "conversation_id": candidate.conversation_id,
            "message_id": response.message_id,
            "message": prompt,
            "attachment_ids": attachment_ids,
            "stream": stream,
            "debug": True,
            "verbose": True,
            "automated": False,
            "origin_type": AGENT_LAB_ORIGIN_TYPE,
        }
    )


def stored_dispatch_fingerprint(
    candidate, response, *, prompt: str, attachment_ids: list[str], tool_behavior: ToolBehavior | None = None
) -> str:
    request = build_stored_dispatch_request(
        candidate, response, prompt=prompt, attachment_ids=attachment_ids, stream=False
    )
    payload = {
        "kind": candidate.kind,
        "agent_id": candidate.agent_id,
        "parent_agent_id": candidate.parent_agent_id,
        "request": request.model_dump(mode="json", exclude=_TRANSPORT_FIELDS),
    }
    if tool_behavior is not None:
        payload["tool_behavior"] = tool_behavior.model_dump(mode="json")
    if response.setup is not None:
        payload["setup"] = response.setup.model_dump(mode="json")
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def require_agent_lab_credentials(
    request: BaseAgentRequest, agent, credentials: HTTPAuthorizationCredentials | None
) -> None:
    """A recovered run cannot turn a request credential into durable or synthetic authority."""
    if request.origin_type != AGENT_LAB_ORIGIN_TYPE or credentials is not None:
        return

    pending = [
        (agent, None if request.selected_tools is None else agent.resolve_selected_tool_names(request.selected_tools))
    ]
    seen = set()
    while pending:
        current, selected = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        for executable in current.tool_manager.list_tools(format="objects"):
            if selected is not None and executable.name not in selected:
                continue
            if (
                isinstance(executable, Tool)
                and executable.auth == "user"
                and lab_tool_needs_live_credentials(executable)
            ):
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_REAUTHORIZATION_REQUIRED,
                    "This saved run needs an active sign-in. Use Retry to authorize it.",
                )
            if executable.role == ExecutionType.SUB_AGENT:
                pending.append((executable, None))


async def require_agent_lab_dispatch(
    conversation: ConversationData,
    request: BaseAgentRequest | None,
    *,
    agent_id: str,
    kind: Literal["agent", "sub_agent", "tool"],
    parent_agent_id: str | None = None,
) -> None:
    """The caller has already authorized editor access to the candidate conversation."""
    if conversation.origin_type != AGENT_LAB_ORIGIN_TYPE:
        return
    if request is not None and request.retry_failed_turn:
        raise _conflict("retries must use the recorded response retry action.")
    session_id = agent_lab_candidate_experiment_id(conversation)
    if session_id is None or request is None or kind == "tool":
        raise _conflict("lanes must dispatch their configured agent or sub-agent.")

    parent = await ConversationService.get_conversation(session_id)
    if parent is None or not is_agent_lab_session_conversation(parent):
        raise _conflict("lane's parent session is unavailable.")
    candidate_id = conversation.metadata[AGENT_LAB_METADATA_KEY][AGENT_LAB_CANDIDATE_ID_KEY]
    try:
        candidates = [
            candidate for candidate in agent_lab_sessions.stored_candidates(parent) if candidate.id == candidate_id
        ]
    except ValidationError as exc:
        raise _conflict("stored candidate configuration is invalid; refresh the session.") from exc
    if len(candidates) != 1:
        raise _conflict("lane is no longer configured in its parent session.")
    candidate = candidates[0]
    if (
        candidate.conversation_id != conversation.id
        or candidate.agent_id != agent_id
        or conversation.agent_id != agent_id
        or candidate.kind != kind
        or candidate.parent_agent_id != parent_agent_id
    ):
        raise _conflict("lane does not match its configured agent, parent or conversation.")

    parts = await ConversationService.get_conversation_parts(
        session_id,
        part_type="system_event",
        parent_call_id=None,
        limit=2,
        extra_metadata_contains={
            agent_lab_sessions.AGENT_LAB_EVENT_KEY: agent_lab_sessions.AGENT_LAB_MESSAGE_EVENT,
            "responses": [{"candidate_id": candidate_id, "message_id": request.message_id}],
        },
    )
    if len(parts) != 1:
        raise _conflict("message does not identify exactly one stored response in this session.")
    part = parts[0]
    try:
        responses = [
            response
            for response in agent_lab_sessions.stored_message_responses(part)
            if response.candidate_id == candidate_id and response.message_id == request.message_id
        ]
    except ValidationError as exc:
        raise _conflict("stored response configuration is invalid; refresh the session.") from exc
    if len(responses) != 1 or responses[0].observed:
        raise _conflict("message is not a dispatchable candidate response.")
    response = responses[0]
    claim = current_job_claim()
    if claim is None or claim.job_id != agent_lab_lane_job_id(conversation.id, response.message_id):
        raise _conflict("runs must use the session's durable Start or Retry action.")
    async with session_scope(await get_database(), None) as session:
        await lock_processing_claim_in_session(session, claim)
    if (
        request.origin_type not in (None, AGENT_LAB_ORIGIN_TYPE)
        or request.origin_id not in (None, conversation.origin_id)
        or request.automated is True
    ):
        raise _conflict("dispatch origin does not match its stored lane.")
    try:
        if not isinstance(part.content, str):
            raise ValueError("Missing stored prompt")
        expected_payload = build_stored_dispatch_request(
            candidate,
            response,
            prompt=part.content,
            attachment_ids=agent_lab_sessions.stored_attachment_ids(part),
            stream=request.stream,
        ).model_dump(exclude_none=True)
        if not expected_payload["attachment_ids"] and request.attachment_ids is None:
            expected_payload["attachment_ids"] = None
        expected = BaseAgentRequest.model_validate(
            {
                **expected_payload,
                **request.model_dump(include=_TRANSPORT_FIELDS),
                "origin_type": request.origin_type,
                "origin_id": request.origin_id,
                "automated": request.automated,
            }
        )
    except (ValidationError, ValueError, TypeError, KeyError) as exc:
        raise _conflict("stored response configuration is invalid; refresh the session.") from exc
    actual_values = request.model_dump(mode="json", exclude=_TRANSPORT_FIELDS)
    expected_values = expected.model_dump(mode="json", exclude=_TRANSPORT_FIELDS)
    changed_fields = sorted(key for key in expected_values if actual_values[key] != expected_values[key])
    if changed_fields:
        raise _conflict(
            "request differs from its stored prompt, attachments or configuration; refresh the session "
            f"(fields: {', '.join(changed_fields)})."
        )
