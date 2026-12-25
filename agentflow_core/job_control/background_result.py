"""Encode a background result for both settlement and follow-up delivery."""

from __future__ import annotations

from typing import Any

from agentflow_core.execution_contract import (
    TERMINAL_DETAIL_KEYS,
    TERMINAL_OUTCOMES,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_value
from agentflow_core.stored_tool_results import tool_result_storage_metadata, tool_result_to_storage

logger = get_logger()


def background_result_output_data(result: Any) -> dict[str, Any] | None:
    return tool_result_to_storage(result)


def background_result_extra_metadata(result: Any) -> dict[str, Any] | None:
    """Lift a contract terminal outcome from a background result body into part metadata.

    Result bodies are tool-controlled, so a non-contract ``terminal_outcome``
    value is ignored rather than raised: the event/part metadata channel is the
    validated contract surface, and a stray key in a tool's own payload must
    not strand job finalization or stale-job recovery.
    """
    metadata = tool_result_storage_metadata(result)
    if not isinstance(result, dict):
        return metadata or None
    raw_terminal_outcome = result.get("terminal_outcome")
    if raw_terminal_outcome is None:
        return metadata or None
    if not isinstance(raw_terminal_outcome, str) or raw_terminal_outcome not in TERMINAL_OUTCOMES:
        logger.warning(
            "Ignoring non-contract terminal_outcome in background result body",
            data={"terminal_outcome": redact_value(raw_terminal_outcome)},
            event="background_job.terminal_outcome_ignored",
        )
        return metadata or None
    return {
        **metadata,
        "terminal_outcome": raw_terminal_outcome,
        **{key: result[key] for key in TERMINAL_DETAIL_KEYS if key in result},
    }
