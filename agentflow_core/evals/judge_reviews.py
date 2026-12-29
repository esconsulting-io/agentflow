"""Tenant-scoped, revision-checked human calibration labels for exact judge attempts."""

import json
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
        if judge["verdict"].get("method") == "verdict_match":
            raise JudgeReviewConflict("Review the source answer, not the deterministic comparison")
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
    method: Literal["model", "tool_requirements", "verdict_match"]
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
    can_reserve: bool = False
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


async def reserved_sets(*, session: AsyncSession | None = None) -> set[str]:
    """One query for list filtering, including the original source sets."""
    async with tenant_session_scope(session) as scoped:
        rows = await scoped.scalars(
            text("""
          SELECT question_set_id FROM evaluation_question_set_items WHERE turns->0->>'review_split'='holdout'
          UNION
          SELECT jsonb_array_elements_text(r.question_set_ids) FROM evaluation_runs r
          WHERE r.id IN (
            SELECT run_id FROM evaluation_questions WHERE turns->0->>'review_split'='holdout'
            UNION
            SELECT q.run_id FROM evaluation_candidate_attempts c
            JOIN evaluation_questions q ON q.id=c.question_id
            WHERE c.id IN (
              SELECT scenario_id FROM evaluation_question_set_items WHERE turns->0->>'review_split'='holdout'
              UNION SELECT scenario_id FROM evaluation_questions WHERE turns->0->>'review_split'='holdout'
            )
          )
        """)
        )
        return set(rows)


async def includes_holdout(
    *, run_id: str | None = None, sets: list[str] | None = None, conversation: str | None = None
) -> bool:
    """Keep development tools away from held-out sets, runs and their source conversations."""
    reserved = await reserved_sets()
    if not reserved:
        return False
    if sets and reserved.intersection(sets):
        return True
    if not (run_id or conversation):
        return False
    async with tenant_session_scope(None) as session:
        return bool(
            await session.scalar(
                text("""
          SELECT EXISTS (
            SELECT 1 FROM evaluation_runs r
            WHERE r.question_set_ids ?| CAST(:sets AS text[]) AND (r.id=:run OR r.id IN (
              SELECT q.run_id FROM evaluation_questions q
              JOIN evaluation_candidate_attempts c ON c.question_id=q.id
              LEFT JOIN evaluation_judge_attempts j ON j.candidate_attempt_id=c.id
              WHERE c.conversation_id=:conv OR j.conversation_id=:conv
            ))
          )
        """),
                {"sets": list(reserved), "run": run_id, "conv": conversation},
            )
        )


class ReviewedJudgeInput(BaseModel):
    id: str
    content: str | None
    turn_count: int
    reference: Literal["pass", "fail"]
    original: Literal["pass", "fail"]
    used: bool


async def reviewed_judge_inputs(
    run_id: str, ai_labels: dict[str, Literal["pass", "fail"]] | None = None
) -> list[ReviewedJudgeInput]:
    """One example per answer. Only the original blinded message goes to a candidate."""
    async with tenant_session_scope(None) as session:
        rows = await session.execute(
            text("""
            SELECT DISTINCT ON (c.id) c.id, p.content, jsonb_array_length(q.turns) AS turn_count,
                   COALESCE(ai.verdict, review.verdict) AS reference, j.verdict->>'verdict' AS original,
                   c.id IN (
                     SELECT scenario_id FROM evaluation_question_set_items
                     WHERE turns->0 ? 'reviewed_turn_count' AND turns->0->>'review_split' IS DISTINCT FROM 'holdout'
                     UNION SELECT scenario_id FROM evaluation_questions
                     WHERE turns->0 ? 'reviewed_turn_count' AND turns->0->>'review_split' IS DISTINCT FROM 'holdout'
                   ) AS used
              FROM evaluation_questions q
              JOIN evaluation_runs r ON r.id=q.run_id AND r.status='completed'
              JOIN evaluation_candidate_attempts c ON c.question_id=q.id
              JOIN evaluation_judge_attempts j ON j.candidate_attempt_id=c.id
              LEFT JOIN evaluation_judge_reviews review ON review.judge_attempt_id=j.id AND NOT :ai
              LEFT JOIN jsonb_each_text(CAST(:labels AS jsonb)) ai(attempt_id, verdict) ON ai.attempt_id=j.id
              LEFT JOIN conversation_parts p ON p.conversation_id=j.conversation_id AND p.id='message_' || j.id
             WHERE q.run_id=:run AND j.status='completed' AND j.verdict->>'method'='model'
               AND (review.verdict IS NOT NULL OR ai.verdict IS NOT NULL)
             ORDER BY c.id, review.reviewed_at DESC, j.attempt_number DESC, review.revision DESC
        """),
            {
                "run": run_id,
                "ai": ai_labels is not None,
                "labels": json.dumps(ai_labels if ai_labels is not None else {}),
            },
        )
        return [ReviewedJudgeInput.model_validate(row) for row in rows.mappings()]
