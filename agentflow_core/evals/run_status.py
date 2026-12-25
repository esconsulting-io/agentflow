"""The evaluation run lifecycle vocabulary, and the narrowing of a stored run row's status into it."""

from __future__ import annotations

from typing import Literal

EvaluationRunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]


def stored_run_status(status: str) -> EvaluationRunStatus:
    """A run row's status; ``check_evaluation_run_status`` admits only these values."""
    if status == "queued" or status == "running" or status == "completed":
        return status
    if status == "failed" or status == "cancelled":
        return status
    raise ValueError(f"Evaluation run has unsupported status {status!r}")
