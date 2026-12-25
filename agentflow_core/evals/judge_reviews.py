"""Tenant-scoped, revision-checked human calibration labels for exact judge attempts."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.evals.calibration import JudgeConfusionMatrix, JudgeReview
from agentflow_core.evals.judge_contract import EvaluationJudgeContract


class JudgeReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["pass", "fail"]
    expected_revision: int = Field(strict=True, ge=0)


class RunJudgeReviews(BaseModel):
    labels: list[JudgeReview]


class JudgeReviewNotFound(LookupError):
    pass


class JudgeReviewConflict(ValueError):
    pass


async def record_judge_review(
    run_id: str, attempt_id: str, reviewer: str, review: JudgeReviewInput, *, session: AsyncSession | None = None
) -> JudgeReview:
    """Save a revision-checked label. A caller passing ``session`` joins its open transaction and owns the commit."""
    async with tenant_write_scope(session) as scoped:
        judge = (
            (
                await scoped.execute(
                    text("""
            SELECT j.status, j.verdict, j.judge_contract FROM evaluation_judge_attempts j
            JOIN evaluation_candidate_attempts c ON c.id=j.candidate_attempt_id
            JOIN evaluation_questions q ON q.id=c.question_id
            WHERE q.run_id=:run AND j.id=:attempt FOR UPDATE OF j
        """),
                    {"run": run_id, "attempt": attempt_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if judge is None:
            raise JudgeReviewNotFound("Judge attempt not found in this run")
        if judge["status"] != "completed" or judge["verdict"] is None or judge["judge_contract"] is None:
            raise JudgeReviewConflict("Only completed judge attempts with a recorded rubric can be reviewed")
        EvaluationJudgeContract.model_validate(judge["judge_contract"])
        previous = (
            (
                await scoped.execute(
                    text("""
            SELECT revision, annotator_id, verdict, reviewed_at FROM evaluation_judge_reviews
            WHERE judge_attempt_id=:id ORDER BY revision DESC LIMIT 1
        """),
                    {"id": attempt_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        current = previous["revision"] if previous is not None else 0
        if (
            previous
            and previous["annotator_id"] == reviewer
            and previous["verdict"] == review.verdict
            and review.expected_revision in (current, current - 1)
        ):
            return JudgeReview(run_id=run_id, judge_attempt_id=attempt_id, **previous)
        if current != review.expected_revision:
            raise JudgeReviewConflict("This judge review changed. Reload the current label before editing.")
        saved = (
            (
                await scoped.execute(
                    text("""
            INSERT INTO evaluation_judge_reviews (judge_attempt_id, revision, annotator_id, verdict)
            VALUES (:id, :revision, :user, :verdict) RETURNING revision, annotator_id, verdict, reviewed_at
        """),
                    {"id": attempt_id, "revision": current + 1, "user": reviewer, "verdict": review.verdict},
                )
            )
            .mappings()
            .one()
        )
        return JudgeReview(run_id=run_id, judge_attempt_id=attempt_id, **saved)


async def get_run_judge_reviews(run_id: str, *, session: AsyncSession | None = None) -> RunJudgeReviews:
    async with tenant_session_scope(session) as scoped:
        # Left joins include an unlabelled run and distinguish it from a nonexistent run in one read.
        rows = (
            (
                await scoped.execute(
                    text("""
            SELECT r.id AS run_id, labels.* FROM evaluation_runs r
            LEFT JOIN LATERAL (
                SELECT DISTINCT ON (review.judge_attempt_id) review.judge_attempt_id, review.revision,
                       review.verdict, review.annotator_id, review.reviewed_at
                FROM evaluation_questions q
                JOIN evaluation_candidate_attempts c ON c.question_id=q.id
                JOIN evaluation_judge_attempts j ON j.candidate_attempt_id=c.id
                JOIN evaluation_judge_reviews review ON review.judge_attempt_id=j.id
                WHERE q.run_id=r.id ORDER BY review.judge_attempt_id, review.revision DESC
            ) labels ON true WHERE r.id=:run ORDER BY labels.judge_attempt_id
        """),
                    {"run": run_id},
                )
            )
            .mappings()
            .all()
        )
    if not rows:
        raise JudgeReviewNotFound("Evaluation run not found")
    return RunJudgeReviews(
        labels=[JudgeReview.model_validate(row) for row in rows if row["judge_attempt_id"] is not None]
    )


class JudgeCalibrationGroup(BaseModel):
    model_id: str
    method: Literal["model", "tool_requirements"]
    reasoning: dict[str, Any]
    judge_contract_sha256: str
    serialization_version: str
    confusion_matrix: JudgeConfusionMatrix
    count: int
    agreement: float
    tpr: float | None
    tnr: float | None
    cohen_kappa: float | None


class RunJudgeCalibration(BaseModel):
    label_count: int
    groups: list[JudgeCalibrationGroup]


async def get_run_judge_calibration(run_id: str, *, session: AsyncSession | None = None) -> RunJudgeCalibration:
    """Aggregate the current human verdict for each reviewed attempt in one database snapshot."""
    async with tenant_session_scope(session) as scoped:
        rows = (
            (
                await scoped.execute(
                    text("""
            SELECT grouped.* FROM evaluation_runs r LEFT JOIN LATERAL (
                SELECT j.model_id, j.reasoning, j.judge_contract->>'sha256' AS judge_contract_sha256,
                       j.judge_contract->>'serialization_version' AS serialization_version,
                       COALESCE(j.verdict->>'method', 'model') AS method,
                       count(*) FILTER (WHERE label.verdict='pass' AND j.verdict->>'verdict'='pass') AS both_pass,
                       count(*) FILTER (WHERE label.verdict='fail' AND j.verdict->>'verdict'='fail') AS both_fail,
                       count(*) FILTER (WHERE label.verdict='fail' AND j.verdict->>'verdict'='pass')
                           AS judge_pass_human_fail,
                       count(*) FILTER (WHERE label.verdict='pass' AND j.verdict->>'verdict'='fail')
                           AS judge_fail_human_pass
                FROM evaluation_questions q
                JOIN evaluation_candidate_attempts c ON c.question_id=q.id
                JOIN evaluation_judge_attempts j ON j.candidate_attempt_id=c.id
                JOIN LATERAL (
                    SELECT verdict FROM evaluation_judge_reviews WHERE judge_attempt_id=j.id
                    ORDER BY revision DESC LIMIT 1
                ) label ON true
                WHERE q.run_id=r.id
                GROUP BY 1, 2, 3, 4, 5
            ) grouped ON true WHERE r.id=:run
            ORDER BY model_id, reasoning, judge_contract_sha256, method
        """),
                    {"run": run_id},
                )
            )
            .mappings()
            .all()
        )
    if not rows:
        raise JudgeReviewNotFound("Evaluation run not found")
    groups = []
    for row in rows:
        if row["model_id"] is None:
            continue
        matrix = JudgeConfusionMatrix.model_validate(row)
        groups.append(
            JudgeCalibrationGroup.model_validate({**row, **matrix.agreement_metrics(), "confusion_matrix": matrix})
        )
    return RunJudgeCalibration(label_count=sum(group.count for group in groups), groups=groups)
