"""HTTP contract of the chat failed-turn retry (``retry_failed_turn``, ES-443)."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, status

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
