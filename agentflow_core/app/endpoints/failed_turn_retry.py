"""HTTP contract of the chat failed-turn retry (``retry_failed_turn``)."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.conversations.failed_turn_retry import (
    AcceptedChatTurnTarget,
    FailedTurnRetryInFlight,
    FailedTurnRetryInputChanged,
    FailedTurnRetryRefused,
)
from agentflow_core.app.endpoints.shared import (
    ERROR_CODE_TURN_IN_FLIGHT,
    BaseAgentRequest,
    conflict_error,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.utils.json_types import JsonObject

ERROR_CODE_TURN_RECOVERY_REQUIRED = "turn_recovery_required"
ERROR_CODE_ACCEPTED_INPUT_CHANGED = "accepted_input_changed"

# Delivery fields may change; explicit execution inputs remain identical under current authorized configuration.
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


class FailedTurnRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    stream: bool = True
    verbose: bool = False


def restore_failed_turn_request(
    target: AcceptedChatTurnTarget, *, conversation_id: str, message_id: str, delivery: FailedTurnRetryRequest
) -> BaseAgentRequest:
    """Validate only the recorded explicit execution fields, never infer old field presence."""
    return BaseAgentRequest.model_validate(
        {
            **restore_accepted_chat_input(target, conversation_id=conversation_id, message_id=message_id),
            "conversation_id": conversation_id,
            "message_id": message_id,
            "retry_failed_turn": True,
            **delivery.model_dump(),
        }
    )


def restore_accepted_chat_input(target: AcceptedChatTurnTarget, *, conversation_id: str, message_id: str) -> JsonObject:
    """Restore only explicit accepted execution values, preserving omitted defaults."""
    fields = set(target.request_fields_set)
    if fields & FAILED_TURN_RETRY_TRANSPORT_FIELDS or not fields <= BaseAgentRequest.model_fields.keys():
        raise FailedTurnRetryRefused(
            "accepted_input_unavailable", run_id=target.run_id, root_call_id=target.root_call_id
        )
    try:
        restored = BaseAgentRequest.model_validate(
            {
                **{field: target.request[field] for field in fields},
                "message_id": message_id,
                "conversation_id": conversation_id,
            }
        )
    except ValidationError as exc:
        raise FailedTurnRetryRefused(
            "accepted_input_unavailable", run_id=target.run_id, root_call_id=target.root_call_id
        ) from exc
    return restored.model_dump(include=fields)


def accepted_chat_request(request: BaseAgentRequest) -> JsonObject:
    """The sanitized request a chat turn is accepted with, before any server-side enrichment.

    Persisted on the run row; the callback credential and transport fields are
    excluded and attachments are carried by id.
    """
    return request.model_dump(mode="json", exclude=set(FAILED_TURN_RETRY_TRANSPORT_FIELDS))


_DICT_STR_ANY_ADAPTER = TypeAdapter(dict[str, Any])
_LIST_DICT_STR_ANY_ADAPTER = TypeAdapter(list[dict[str, Any]])


def accepted_execution_request(
    inputs: JsonObject,
    agent: Any,
    settings: Mapping[str, object],
    user_id: str,
    *,
    request_fields_set: set[str] | None = None,
) -> JsonObject:
    """Audit the hydrated execution graph without freezing its configuration for future retries."""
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
    configurations = _LIST_DICT_STR_ANY_ADAPTER.dump_python(configurations, mode="json")
    configurations.sort(key=lambda item: json.dumps(item, sort_keys=True))
    configuration = {
        "agents": configurations,
        "settings": _DICT_STR_ANY_ADAPTER.dump_python(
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
        **(
            {"request_fields_set": sorted(request_fields_set - FAILED_TURN_RETRY_TRANSPORT_FIELDS)}
            if request_fields_set is not None
            else {}
        ),
    }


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
        error_detail = {
            "error_code": ERROR_CODE_ACCEPTED_INPUT_CHANGED,
            "message": "A retry must repeat the failed turn's request unchanged.",
            "fields": error.fields,
            **reference,
        }
        return ApiError(
            422,
            ErrorCode.ACCEPTED_INPUT_CHANGED,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        )
    return conflict_error(
        error_code=ERROR_CODE_TURN_RECOVERY_REQUIRED,
        message="This turn cannot be retried.",
        extra={**reference, "reason": error.reason, "retryable": False},
    )
