"""Project persisted guardrail evaluation onto conversation history surfaces."""

from __future__ import annotations

from typing import Any

from framework.database.base import ConversationRunData
from framework.guardrails.constants import GUARDRAIL_BLOCK_STATE, GUARDRAIL_CLEAR_STATE

_REVIEWABLE_STATUSES = frozenset(
    {"caution", "block_pending", "block_applying", "blocked", "failed_open", "blocked_not_applied"}
)

_REVIEW_KEYS = (
    "status",
    "state",
    "label",
    "evidence",
    "triggered_guardrail_ids",
    "guardrail_ids",
    "latency_ms",
    "evaluated_at",
    "apply_started_at",
    "apply_heartbeat_at",
    "error_type",
    "error_message",
)


def is_reviewable_guardrail_evaluation(evaluation: dict[str, Any]) -> bool:
    """Return True when a guardrail evaluation is worth surfacing for review."""
    status = evaluation.get("status")
    if isinstance(status, str) and status in _REVIEWABLE_STATUSES:
        return True

    state = evaluation.get("state")
    if isinstance(state, int) and not isinstance(state, bool) and state != GUARDRAIL_CLEAR_STATE:
        return True

    triggered = evaluation.get("triggered_guardrail_ids")
    return isinstance(triggered, list) and bool(triggered)


def normalize_guardrail_evaluation_review(evaluation: dict[str, Any]) -> dict[str, Any]:
    """Return a stable review payload from run-level guardrails.evaluation metadata."""
    review: dict[str, Any] = {}
    for key in _REVIEW_KEYS:
        value = evaluation.get(key)
        if value is not None:
            review[key] = value
    return review


def guardrail_review_from_run_metadata(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract a review payload from conversation_runs.metadata, if review-worthy."""
    if not isinstance(metadata, dict):
        return None
    guardrails = metadata.get("guardrails")
    if not isinstance(guardrails, dict):
        return None
    evaluation = guardrails.get("evaluation")
    if not isinstance(evaluation, dict) or not is_reviewable_guardrail_evaluation(evaluation):
        return None
    return normalize_guardrail_evaluation_review(evaluation)


def guardrail_review_from_assistant_extra(extra_metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract a review payload from a guardrail replacement assistant part."""
    if not isinstance(extra_metadata, dict) or not extra_metadata.get("guardrail_block"):
        return None

    review: dict[str, Any] = {
        "status": "blocked",
        "state": GUARDRAIL_BLOCK_STATE,
        "source": "assistant_replacement",
    }
    label = extra_metadata.get("guardrail_label")
    if isinstance(label, str) and label:
        review["label"] = label
    evidence = extra_metadata.get("guardrail_evidence")
    if isinstance(evidence, str) and evidence:
        review["evidence"] = evidence
    triggered = extra_metadata.get("guardrail_triggered_ids")
    if isinstance(triggered, list):
        review["triggered_guardrail_ids"] = triggered
    return review


def index_runs_by_message_id(runs: list[ConversationRunData]) -> dict[str, ConversationRunData]:
    """Map user message ids to their newest conversation run (runs are newest-first)."""
    indexed: dict[str, ConversationRunData] = {}
    for run in runs:
        message_id = run.message_id
        if message_id and message_id not in indexed:
            indexed[message_id] = run
    return indexed
