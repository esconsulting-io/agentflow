"""Project persisted guardrail evaluation onto conversation history surfaces."""

from __future__ import annotations

from typing import Any

from framework.database.base import ConversationRunData
from framework.guardrails.constants import GUARDRAIL_BLOCK_STATE, GUARDRAIL_CLEAR_STATE

_REVIEWABLE_STATUSES = frozenset(
    {
        "caution",
        "flagged",
        "failed_open",
        "blocked_not_applied",
        "block_pending",
        "block_applying",
        "blocked",
    }
)
_STATUS_PRIORITY = {
    "caution": 1,
    "flagged": 2,
    "failed_open": 3,
    "blocked_not_applied": 4,
    "block_pending": 5,
    "block_applying": 6,
    "blocked": 7,
}

_REVIEW_KEYS = (
    "status",
    "stage",
    "execution_mode",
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


def guardrail_evaluation_review(evaluation: dict[str, Any]) -> dict[str, Any]:
    """Select the stable fields exposed on conversation review surfaces."""
    review: dict[str, Any] = {}
    for key in _REVIEW_KEYS:
        value = evaluation.get(key)
        if value is not None:
            review[key] = value
    return review


def _status_priority(evaluation: dict[str, Any]) -> int:
    status = evaluation.get("status")
    return _STATUS_PRIORITY.get(status, 0) if isinstance(status, str) else 0


def _review_from_evaluations(evaluations: dict[str, Any]) -> dict[str, Any] | None:
    reviewable: list[tuple[str, dict[str, Any]]] = [
        (key, value)
        for key, value in evaluations.items()
        if isinstance(key, str) and isinstance(value, dict) and is_reviewable_guardrail_evaluation(value)
    ]
    if not reviewable:
        return None
    _, primary = max(
        reviewable,
        key=lambda item: (
            _status_priority(item[1]),
            item[1].get("state") if isinstance(item[1].get("state"), int) else GUARDRAIL_CLEAR_STATE,
            item[1].get("evaluated_at") if isinstance(item[1].get("evaluated_at"), str) else "",
            item[0],
        ),
    )
    review = guardrail_evaluation_review(primary)
    for id_key in ("triggered_guardrail_ids", "guardrail_ids"):
        ids = sorted(
            {
                guardrail_id
                for _, evaluation in reviewable
                for guardrail_id in evaluation.get(id_key, [])
                if isinstance(guardrail_id, str)
            }
        )
        if ids:
            review[id_key] = ids
    return review


def guardrail_review_from_run_metadata(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract a review payload from conversation_runs.metadata, if review-worthy."""
    if not isinstance(metadata, dict):
        return None
    guardrails = metadata.get("guardrails")
    if not isinstance(guardrails, dict):
        return None
    evaluations = guardrails.get("evaluations")
    candidates = dict(evaluations) if isinstance(evaluations, dict) else {}
    settlement = guardrails.get("evaluation")
    if isinstance(settlement, dict):
        candidates["prompt:settlement"] = settlement
    return _review_from_evaluations(candidates)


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
