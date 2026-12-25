"""Classify results recovered from expired processing leases."""

from __future__ import annotations

import json
from typing import Any

from agentflow_core.execution_contract import (
    TERMINAL_OUTCOME_USER_STOPPED,
)

STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR = (
    "Stale async recovery exhausted; automatic replay stopped to avoid repeated side effects"
)


def _decode_json_column(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _recovered_background_result(status: str, item_rows: list[Any], error: str | None) -> Any:
    if status == "completed":
        results = [_decode_json_column(getattr(item_row, "result", None)) for item_row in item_rows]
        if len(results) == 1:
            return results[0]
        return {"results": results}
    if status == "cancelled":
        result = next(
            (
                _decode_json_column(getattr(item_row, "result", None))
                for item_row in item_rows
                if getattr(item_row, "result", None) is not None
            ),
            None,
        )
        if isinstance(result, dict):
            return result
        return {"cancelled": True, "status": "cancelled", "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}

    item_error = next(
        (
            str(item_row.error)
            for item_row in item_rows
            if getattr(item_row, "error", None) is not None and str(item_row.error)
        ),
        None,
    )
    message = item_error or error or "Recovered stale async job with terminal item state"
    return {"error_message": message, "error_type": "RecoveredStaleAsyncJob"}


def _classify_stale_async_items(
    *, item_count: int, all_completed: bool | None, any_failed: bool | None, any_cancelled: bool | None
) -> tuple[str | None, str | None]:
    """Classify persisted item state without loading every row into memory."""
    if item_count and all_completed:
        return "completed", None
    if any_failed:
        return "failed", "Recovered stale async job with failed item state"
    if any_cancelled:
        return "cancelled", "Recovered stale async job with cancelled item state"
    return None, None
