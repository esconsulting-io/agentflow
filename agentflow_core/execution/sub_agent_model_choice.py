"""Read model and reasoning metadata from existing execution results."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

REQUESTED_MODEL_KEY = "requested_model"
REQUESTED_REASONING_EFFORT_KEY = "requested_reasoning_effort"


def end_event_run_metadata(content: Mapping[str, Any]) -> dict[str, Any]:
    """The ``extra_metadata`` entries a call's own END content gives: the models it ran on, the primary reasoning
    effort, and for a sub-agent call what it asked for."""
    metadata: dict[str, Any] = {}
    models_used = content.get("models_used")
    if models_used:
        metadata["models_used"] = list(models_used)
        custom_metrics = content.get("custom_metrics")
        effort = custom_metrics.get("primary_reasoning_effort") if isinstance(custom_metrics, Mapping) else None
        if effort is not None:
            metadata["primary_reasoning_effort"] = effort
    metadata.update(recorded_requested_arguments(content))
    return metadata


def recorded_requested_arguments(extra_metadata: Mapping[str, Any]) -> dict[str, str]:
    """The requested-model entries a sub-agent call's ``tool_response`` ``extra_metadata`` recorded."""
    return {
        key: extra_metadata[key]
        for key in (REQUESTED_MODEL_KEY, REQUESTED_REASONING_EFFORT_KEY)
        if key in extra_metadata
    }
