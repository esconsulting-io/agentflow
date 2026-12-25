"""Pure steps of ``complete_execution_part_atomic``: completion timing and the new response row."""

from __future__ import annotations

from collections.abc import MutableMapping
from datetime import datetime
from typing import Any, cast as typing_cast

from agentflow_core.database.migration_models import ConversationPart
from agentflow_core.execution_contract import response_part_type_for_request
from agentflow_core.utils.datetime_utils import utc_now_aware


def stamp_completion_timing(
    request_values: MutableMapping[str, object], response_values: MutableMapping[str, object], started_at: object
) -> datetime:
    """Give both rows the same ``completed_at`` and ``duration_ms``; returns the completion time."""
    completed_at = response_values.get("completed_at") or request_values.get("completed_at")
    if completed_at is None:
        completed_at = utc_now_aware()
    elif not isinstance(completed_at, datetime):
        raise ValueError("Execution completion completed_at must be a datetime")

    if "completed_at" not in request_values:
        request_values["completed_at"] = completed_at
    if "completed_at" not in response_values:
        response_values["completed_at"] = completed_at

    duration_ms = response_values.get("duration_ms", request_values.get("duration_ms"))
    if duration_ms is None and isinstance(started_at, datetime):
        duration_ms = int((completed_at - started_at).total_seconds() * 1000)
    if duration_ms is not None:
        request_values["duration_ms"] = duration_ms
        response_values["duration_ms"] = duration_ms
    return completed_at


def new_execution_response_row(
    request_row: ConversationPart,
    *,
    response_part_id: str,
    response_seq: Any,
    status: Any,
    completed_at: datetime,
) -> ConversationPart:
    """The response row for a request that has none yet, before the caller's updates are applied."""
    if not isinstance(response_seq, int):
        raise ValueError("Execution response seq must be an int")
    return ConversationPart(
        id=response_part_id,
        conversation_id=request_row.conversation_id,
        part_type=response_part_type_for_request(typing_cast(str, request_row.part_type)),
        seq=response_seq,
        content=None,
        enrichment_data=None,
        call_id=request_row.call_id,
        parent_call_id=request_row.parent_call_id,
        root_call_id=request_row.root_call_id,
        tool_name=request_row.tool_name,
        input_data=None,
        output_data=None,
        error_info=None,
        status=status,
        started_at=completed_at,
        completed_at=None,
        duration_ms=None,
        replaced_at=request_row.replaced_at,
        display_metadata={},
        extra_metadata={},
        feedback=None,
        feedback_updated_at=None,
    )
