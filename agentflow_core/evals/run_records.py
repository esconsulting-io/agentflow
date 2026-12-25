"""Evaluation run and question set rows, as the API layer names and finds them.

The endpoints annotate the rows the evaluation services return with these names, so they never import the ORM
models (LAYER-2). Queries the endpoints need beyond those services live here too.
"""

from __future__ import annotations

from typing import TypeAlias

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.migration_models import EvaluationQuestionSet, EvaluationRun

EvaluationRunRecord: TypeAlias = EvaluationRun
"""A stored evaluation run row."""

EvaluationQuestionSetRecord: TypeAlias = EvaluationQuestionSet
"""A stored (tenant-authored) evaluation question set row."""


async def latest_promotion_evaluation_run_id(
    session: AsyncSession, *, agent_id: str, promotion_session_id: str, promotion_receipt_id: object
) -> str | None:
    """The newest evaluation run of an agent created by one Agent Lab promotion receipt, or None."""
    return await session.scalar(
        select(EvaluationRun.id)
        .where(
            EvaluationRun.agent_configuration["agent_id"].as_string() == agent_id,
            EvaluationRun.agent_configuration["promotion_session_id"].as_string() == promotion_session_id,
            EvaluationRun.agent_configuration["promotion_receipt_id"].as_string() == promotion_receipt_id,
        )
        .order_by(EvaluationRun.created_at.desc(), EvaluationRun.id.desc())
        .limit(1)
    )
