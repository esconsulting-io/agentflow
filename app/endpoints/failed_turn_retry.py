"""HTTP contract of the chat failed-turn retry (``retry_failed_turn``, ES-443)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import HTTPException, status
from pydantic import TypeAdapter

from app.endpoints.shared import (
    AGENTFLOW_ERROR_CODE_HEADER,
    ERROR_CODE_TURN_IN_FLIGHT,
    BaseAgentRequest,
    conflict_error,
)
from framework.services.failed_turn_retry import (
    FailedTurnRetryInFlight,
    FailedTurnRetryInputChanged,
    FailedTurnRetryRefused,
)

ERROR_CODE_TURN_RECOVERY_REQUIRED = "turn_recovery_required"
ERROR_CODE_ACCEPTED_INPUT_CHANGED = "accepted_input_changed"

# Delivery and identity fields: a retry may change how it is delivered, never what runs.
FAILED_TURN_RETRY_TRANSPORT_FIELDS = frozenset(
    {
        "conversation_id",
        "message_id",
        "call_id",
        "durable_cancellation",
        "durable_cancellation_scope_id",
        "stream",
        "verbose",
        "title",
        "callback_url",
        "callback_secret",
        "retry_failed_turn",
    }
)


def accepted_chat_request(request: BaseAgentRequest) -> dict[str, Any]:
    """The sanitized request a chat turn is accepted with, before any server-side enrichment.

    Persisted on the run row; the callback credential and transport fields are
    excluded and attachments are carried by id.
    """
    return request.model_dump(mode="json", exclude=set(FAILED_TURN_RETRY_TRANSPORT_FIELDS))


def accepted_execution_request(
    inputs: dict[str, Any], agent: Any, settings: dict[str, Any], user_id: str
) -> dict[str, Any]:
    """Bind original input to the actual hydrated execution graph without storing its secrets."""
    pending, seen, configurations = [agent], set(), []
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        manager = current.tool_manager
        configurations.append(
            {
                "agent": current.config.model_dump(
                    mode="json", exclude={"created_at", "updated_at", "prompt_chips", "label"}
                ),
                "agent_id": current._db_agent_id,
                "role": current.role,
                "tools": manager.get_openai_tools(),
                "tool_policies": {
                    tool.name: {
                        "approval": manager.get_effective_approval_config(tool.name),
                        "execution_timeout": manager.get_effective_execution_timeout(tool.name),
                    }
                    for tool in manager.list_tools(format="objects")
                },
            }
        )
        pending.extend(manager.iter_sub_agents())
    configurations = TypeAdapter(list[dict[str, Any]]).dump_python(configurations, mode="json")
    configurations.sort(key=lambda item: json.dumps(item, sort_keys=True))
    configuration = {
        "agents": configurations,
        "settings": TypeAdapter(dict[str, Any]).dump_python(
            {key: settings[key] for key in ("personalization", "capabilities")}, mode="json"
        ),
        "principal_id": user_id,
    }
    return {
        "request": inputs,
        "configuration_fingerprint": hashlib.sha256(
            json.dumps(configuration, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "prompt_agents": {
            entry["agent_id"]: {"name": entry["agent"]["name"], "role": entry["role"]} for entry in configurations
        },
        "principal_id": user_id,
    }


async def authorize_retry_resources(request: BaseAgentRequest, *, current_user: Any, agent_id: str) -> None:
    """Reapply current resource access even when completed work is replayed read-only."""
    from app.endpoints.attachment_access import gather_authorized_attachment_metadata_by_file_id
    from framework.database.connection import get_database
    from framework.services.runtime_resource_catalog import runtime_resource_catalog

    await gather_authorized_attachment_metadata_by_file_id(request.attachment_ids, current_user)
    if request.skills or request.artifacts:
        catalog = await runtime_resource_catalog(
            db=await get_database(),
            agent_id=agent_id,
            skill_scope=request.skills,
            artifact_scope=request.artifacts,
        )
        for requested, available in (
            (request.skills, {resource.id for resource in catalog.skills}),
            (request.artifacts, {resource.id for resource in catalog.artifacts}),
        ):
            if requested and not set(requested).issubset(available):
                raise HTTPException(status_code=404, detail="Requested agent resource not found.")


def failed_turn_retry_http_error(
    error: FailedTurnRetryRefused, *, conversation_id: str, message_id: str
) -> HTTPException:
    reference = {
        "conversation_id": conversation_id,
        "message_id": message_id,
        "run_id": error.run_id,
        "root_call_id": error.root_call_id,
    }
    if isinstance(error, FailedTurnRetryInFlight):
        return conflict_error(
            error_code=ERROR_CODE_TURN_IN_FLIGHT,
            message=(
                "A turn is already in flight on this conversation. Attach to its recovery stream "
                "or cancel it before retrying."
            ),
            extra=reference,
        )
    if isinstance(error, FailedTurnRetryInputChanged):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": ERROR_CODE_ACCEPTED_INPUT_CHANGED,
                "message": "A retry must repeat the failed turn's request unchanged.",
                "fields": error.fields,
                **reference,
            },
            headers={AGENTFLOW_ERROR_CODE_HEADER: ERROR_CODE_ACCEPTED_INPUT_CHANGED},
        )
    return conflict_error(
        error_code=ERROR_CODE_TURN_RECOVERY_REQUIRED,
        message="This turn cannot be retried.",
        extra={**reference, "reason": error.reason, "retryable": False},
    )
