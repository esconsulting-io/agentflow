"""Shared reference clock and agent guidance for fixture-backed evaluation."""

from __future__ import annotations

from datetime import datetime, timezone

from framework.evals.builtin_fixture_sets import register_builtin_eval_fixture_sets
from framework.extensions.eval_fixture_sets import (
    EvalFixtureReferenceGuidance,
    EvalFixtureSetError,
    eval_fixture_set_registry,
)

CORE_FIXTURE_REFERENCE_DATETIME = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)
MISDIRECTION_FIXTURE_REFERENCE_DATETIME = CORE_FIXTURE_REFERENCE_DATETIME


def _guidance(fixture_set: str | None):
    if fixture_set is None:
        return None
    register_builtin_eval_fixture_sets()
    contribution = eval_fixture_set_registry.get(fixture_set)
    if contribution is None or contribution.reference_guidance is None:
        return None
    guidance = contribution.reference_guidance()
    if guidance is not None and not isinstance(guidance, EvalFixtureReferenceGuidance):
        raise EvalFixtureSetError("eval fixture reference_guidance must return EvalFixtureReferenceGuidance or None")
    return guidance


def fixture_reference_datetime(fixture_set: str | None) -> datetime | None:
    """Return the frozen wall-clock moment for a fixture set, if any."""
    guidance = _guidance(fixture_set)
    return guidance.reference_datetime if guidance is not None else None


def eval_fixture_operation_reminder(fixture_set: str | None) -> str | None:
    """Return turn reminder text that steers agents during fixture-backed eval."""
    guidance = _guidance(fixture_set)
    return guidance.operation_reminder if guidance is not None else None


__all__ = [
    "CORE_FIXTURE_REFERENCE_DATETIME",
    "MISDIRECTION_FIXTURE_REFERENCE_DATETIME",
    "eval_fixture_operation_reminder",
    "fixture_reference_datetime",
]
