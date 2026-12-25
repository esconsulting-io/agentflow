"""Frozen evaluation dispatch settings and capacity-bounded durable work pages."""

from dataclasses import dataclass
from typing import Any

from agentflow_core.batch.job_store import PendingJobItem, get_pending_items
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService


@dataclass(frozen=True, slots=True)
class EvaluationRunSetup:
    judge_request_overrides: dict[str, Any] | None
    lab_dispatch: dict[str, Any] | None
    saved_configuration: dict[str, Any] | None
    # Whose prompt settings the run's configuration and candidate setups were fingerprinted with.
    owner_user_id: str


async def load_evaluation_run_setup(run_id: str) -> EvaluationRunSetup:
    judge_overrides = await EvaluationRunService.get_judge_request_overrides(run_id=run_id)
    lab_dispatch, saved_configuration, owner_user_id = await EvaluationRunService.get_dispatch_configuration(
        run_id=run_id
    )
    return EvaluationRunSetup(judge_overrides, lab_dispatch, saved_configuration, owner_user_id)


EvaluationWorkContexts = tuple[dict[str, tuple[Any, Any, list[Any]]], dict[str, tuple[Any, Any, Any]]]


def evaluation_work_item(item: PendingJobItem) -> tuple[str, str]:
    if not isinstance(item.data, dict) or len(item.data) != 1:
        raise ValueError("Evaluation job contains an invalid work item")
    kind, attempt_id = next(iter(item.data.items()))
    if kind not in {"candidate_attempt_id", "judge_attempt_id"} or not isinstance(attempt_id, str) or not attempt_id:
        raise ValueError("Evaluation job contains an invalid work item")
    return kind, attempt_id


async def read_evaluation_work_page(
    *,
    job_id: str,
    run_id: str,
    limit: int,
    after_index: int | None,
) -> tuple[list[PendingJobItem], EvaluationWorkContexts]:
    """Read one capacity-bounded page and its attempt matrix in two round trips."""
    items = await get_pending_items(job_id, limit=limit, after_index=after_index)
    candidate_ids, judge_ids = [], []
    for item in items:
        kind, attempt_id = evaluation_work_item(item)
        (candidate_ids if kind == "candidate_attempt_id" else judge_ids).append(attempt_id)
    contexts = (
        await EvaluationRunService.get_work_item_contexts(
            run_id=run_id,
            candidate_attempt_ids=candidate_ids,
            judge_attempt_ids=judge_ids,
        )
        if items
        else ({}, {})
    )
    return items, contexts
