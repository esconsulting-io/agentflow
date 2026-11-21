"""Build persisted guardrail evaluation records and project them onto conversation history surfaces."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

from framework.database.base import ConversationRunData
from framework.guardrails.constants import GUARDRAIL_BLOCK_STATE, GUARDRAIL_CLEAR_STATE, GuardrailEvaluationStatus
from framework.utils.datetime_utils import utc_now_naive

_STATUS_PRIORITY: dict[str, int] = {
    GuardrailEvaluationStatus.CAUTION: 1,
    GuardrailEvaluationStatus.FLAGGED: 2,
    GuardrailEvaluationStatus.FAILED_OPEN: 3,
    GuardrailEvaluationStatus.FAILED_CLOSED: 4,
    GuardrailEvaluationStatus.SUPERSEDED: 5,
    GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED: 6,
    GuardrailEvaluationStatus.BLOCK_PENDING: 7,
    GuardrailEvaluationStatus.BLOCK_APPLYING: 8,
    GuardrailEvaluationStatus.BLOCKED: 9,
}
_REVIEWABLE_STATUSES = frozenset(_STATUS_PRIORITY)
_PROMPT_BACKGROUND_EVALUATION_KEY = "prompt:background"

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


class GuardrailVerdictFields(Protocol):
    """The verdict fields every guardrail evaluation record carries."""

    @property
    def state(self) -> int: ...

    @property
    def label(self) -> str: ...

    @property
    def evidence(self) -> str | None: ...

    @property
    def triggered_guardrail_ids(self) -> tuple[str, ...]: ...


def build_guardrail_evaluation_record(
    *,
    status: GuardrailEvaluationStatus,
    guardrail_ids: Sequence[str],
    latency_ms: int,
    verdict: GuardrailVerdictFields | None,
    stage: str | None = None,
    execution_mode: str | None = None,
    attempt: int | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    """Build one evaluation record for ``conversation_runs.metadata.guardrails``; ``None`` fields are omitted."""
    record: dict[str, Any] = {
        "status": status,
        "guardrail_ids": list(guardrail_ids),
        "latency_ms": latency_ms,
        "evaluated_at": utc_now_naive().isoformat(),
    }
    if stage is not None:
        record["stage"] = stage
    if execution_mode is not None:
        record["execution_mode"] = execution_mode
    if verdict is not None:
        record["state"] = verdict.state
        record["label"] = verdict.label
        record["triggered_guardrail_ids"] = list(verdict.triggered_guardrail_ids)
        if verdict.evidence is not None:
            record["evidence"] = verdict.evidence
    if attempt is not None:
        record["attempt"] = attempt
    if error_type is not None:
        record["error_type"] = error_type
    if error_message is not None:
        record["error_message"] = error_message
    return record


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
    """Extract a review payload from conversation_runs.metadata, if review-worthy.

    A positive background prompt verdict is stored as ``evaluations["prompt:background"]`` and then settled in
    ``evaluation`` (``block_pending`` → ``blocked`` | ``superseded`` | ``blocked_not_applied``). The settlement is the
    later state of that same verdict, so its fields replace the verdict's and the review reports how the block settled.
    """
    if not isinstance(metadata, dict):
        return None
    guardrails = metadata.get("guardrails")
    if not isinstance(guardrails, dict):
        return None
    evaluations = guardrails.get("evaluations")
    candidates = dict(evaluations) if isinstance(evaluations, dict) else {}
    settlement = guardrails.get("evaluation")
    if isinstance(settlement, dict):
        verdict = candidates.get(_PROMPT_BACKGROUND_EVALUATION_KEY)
        candidates[_PROMPT_BACKGROUND_EVALUATION_KEY] = (
            {**verdict, **settlement} if isinstance(verdict, dict) else settlement
        )
    return _review_from_evaluations(candidates)


def guardrail_review_from_assistant_extra(extra_metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract a review payload from a guardrail replacement assistant part."""
    if not isinstance(extra_metadata, dict) or not extra_metadata.get("guardrail_block"):
        return None

    review: dict[str, Any] = {
        "status": GuardrailEvaluationStatus.BLOCKED,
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
