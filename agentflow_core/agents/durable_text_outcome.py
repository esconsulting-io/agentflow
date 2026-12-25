"""Terminal state of a durable assistant text segment whose stream ended before completing."""

from collections.abc import Callable
from typing import Any

from agentflow_core.cancellation import OperationCancelled
from agentflow_core.database.job_control.root_turn_authority import stopped_by_claim_cancellation


def early_exit_terminal_state(
    exc: BaseException,
    *,
    segment_open: bool,
    error_fields: Callable[[BaseException], tuple[str, str]],
) -> tuple[str, dict[str, Any]] | None:
    """The ``(stream_state, error_info)`` to checkpoint the segment with, or ``None`` to leave it.

    ``OperationCancelled``, and a failure caused by a Stop ending the producer's job claim, are a user stop:
    ``cancelled_partial``. Any other ``Exception`` is a ``failed_partial`` with its fields. The ``aclose()``
    signals (``CancelledError`` / ``GeneratorExit``) close an open segment as ``cancelled_partial``.
    """
    if isinstance(exc, OperationCancelled) or (isinstance(exc, Exception) and stopped_by_claim_cancellation(exc)):
        return "cancelled_partial", {
            "error_message": "Operation cancelled by user request",
            "error_type": "OperationCancelled",
        }
    if isinstance(exc, Exception):
        error_type, error_message = error_fields(exc)
        return "failed_partial", {"error_message": error_message, "error_type": error_type}
    if segment_open:
        return "cancelled_partial", {"error_message": "Stream closed before completion", "error_type": "StreamClosed"}
    return None
