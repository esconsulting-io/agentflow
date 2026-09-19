"""Shared reference clock and agent guidance for eval environments."""

from __future__ import annotations

from datetime import datetime, timezone

from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.extensions.eval_environments import (
    EvalEnvironmentError,
    EvalEnvironmentReferenceGuidance,
    eval_environment_registry,
)

CORE_EVAL_REFERENCE_DATETIME = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)
MISDIRECTION_EVAL_REFERENCE_DATETIME = CORE_EVAL_REFERENCE_DATETIME


def _guidance(eval_environment: str | None):
    if eval_environment is None:
        return None
    register_builtin_eval_environments()
    contribution = eval_environment_registry.get(eval_environment)
    if contribution is None or contribution.reference_guidance is None:
        return None
    guidance = contribution.reference_guidance()
    if guidance is not None and not isinstance(guidance, EvalEnvironmentReferenceGuidance):
        raise EvalEnvironmentError(
            "eval environment reference_guidance must return EvalEnvironmentReferenceGuidance or None"
        )
    return guidance


def eval_environment_reference_datetime(eval_environment: str | None) -> datetime | None:
    """Return the frozen wall-clock moment for an eval environment, if any."""
    guidance = _guidance(eval_environment)
    return guidance.reference_datetime if guidance is not None else None


def eval_environment_guidance(eval_environment: str | None) -> str | None:
    """Return turn guidance that steers agents during an eval."""
    guidance = _guidance(eval_environment)
    return guidance.prompt_guidance if guidance is not None else None


__all__ = [
    "CORE_EVAL_REFERENCE_DATETIME",
    "MISDIRECTION_EVAL_REFERENCE_DATETIME",
    "eval_environment_guidance",
    "eval_environment_reference_datetime",
]
