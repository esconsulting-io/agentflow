"""Shared reference clock and agent guidance for eval environments."""

from __future__ import annotations

from datetime import datetime, timezone

from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.extensions.eval_environments import (
    EvalEnvironmentError,
    EvalEnvironmentReferenceGuidance,
    eval_environment_registry,
)
from framework.utils.datetime_utils import utc_now_aware

CORE_EVAL_REFERENCE_DATETIME = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)
CORE_EVAL_TIMEZONE = "America/New_York"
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


def eval_environment_timezone(eval_environment: str | None) -> str | None:
    """Return the environment's fixed business timezone, independent of its initiator."""
    guidance = _guidance(eval_environment)
    return guidance.timezone if guidance is not None else None


def eval_environment_now(eval_environment: str | None) -> datetime:
    """Return "now" as a conversation running under ``eval_environment`` sees it.

    This is the one clock for every persisted message whose ``started_at``
    becomes a ``<sent_at/>`` anchor (the root user turn, a delegated sub-agent
    query at any depth, a parent message to a running sub-agent): the
    environment's frozen reference moment when it declares one, else the wall
    clock. A second rule at any of those sites would show a delegated agent the
    real date right beside guidance that says the anchor is the frozen date.
    """
    return eval_environment_reference_datetime(eval_environment) or utc_now_aware()


def eval_environment_guidance(eval_environment: str | None) -> str | None:
    """Return turn guidance that steers agents during an eval."""
    guidance = _guidance(eval_environment)
    return guidance.prompt_guidance if guidance is not None else None


__all__ = [
    "CORE_EVAL_REFERENCE_DATETIME",
    "CORE_EVAL_TIMEZONE",
    "MISDIRECTION_EVAL_REFERENCE_DATETIME",
    "eval_environment_guidance",
    "eval_environment_now",
    "eval_environment_reference_datetime",
    "eval_environment_timezone",
]
