"""Catalog creation evidence, read for the catalog origin endpoint.

Each function runs inside the caller's session: one read of the visibility checks, the latest origin receipt or an
agent's authoring metadata.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from sqlalchemy import exists, select, text
from sqlalchemy.engine import Row, RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.migration_models import (
    Agent,
    ArtifactModel,
    EvaluationCandidateAttempt,
    EvaluationQuestion,
    PromptBlock,
    SkillModel,
    ToolModel,
)


async def read_agent_authoring_metadata(session: AsyncSession, agent_id: str) -> Row | None:
    """An agent's server-owned ``lab``, ``evaluation`` and ``initial`` creation metadata, or None without the agent."""
    return (
        await session.execute(
            select(
                Agent.extra_metadata["agent_lab_origin"].label("lab"),
                Agent.extra_metadata["evaluation_origin"].label("evaluation"),
                Agent.extra_metadata["initial_configuration"].label("initial"),
            ).where(Agent.id == agent_id)
        )
    ).one_or_none()


async def evaluation_candidate_attempt_exists(session: AsyncSession, run_id: str, candidate_position: int) -> bool:
    """Whether the evaluation run retains an attempt of the candidate at ``candidate_position``."""
    return bool(
        await session.scalar(
            select(
                exists().where(
                    EvaluationQuestion.run_id == run_id,
                    EvaluationCandidateAttempt.question_id == EvaluationQuestion.id,
                    EvaluationCandidateAttempt.candidate_position == candidate_position,
                )
            )
        )
    )


async def read_active_prompt_block_owner_scope(
    session: AsyncSession, name: str, owner_agent_id: str | None
) -> Row | None:
    """The ``owner_scope`` of the active prompt block (shared, or owned by ``owner_agent_id``), or None."""
    return (
        await session.execute(
            select(PromptBlock.owner_scope).where(
                PromptBlock.name == name,
                PromptBlock.is_active.is_(True),
                PromptBlock.owner_agent_id == owner_agent_id
                if owner_agent_id is not None
                else PromptBlock.owner_agent_id.is_(None),
            )
        )
    ).one_or_none()


async def read_tool_catalog_state(session: AsyncSession, tool_id: str) -> Row | None:
    """A tool's ``name`` and ``archived_at``, or None when it does not exist."""
    return (
        await session.execute(select(ToolModel.name, ToolModel.archived_at).where(ToolModel.id == UUID(tool_id)))
    ).one_or_none()


async def read_active_definition_id(
    session: AsyncSession, kind: Literal["skill", "artifact_type"], definition_id: str
) -> UUID | None:
    """The id of the active skill or artifact type, or None when it is missing or inactive."""
    live = SkillModel.live() if kind == "skill" else ArtifactModel.is_active.is_(True)
    model = SkillModel if kind == "skill" else ArtifactModel
    return await session.scalar(select(model.id).where(model.id == UUID(definition_id), live))


async def read_latest_origin_receipt(session: AsyncSession, resource_kind: str, resource_id: str) -> RowMapping | None:
    """The newest catalog origin receipt of one resource, or None when none was recorded."""
    return (
        (
            await session.execute(
                text("""
            SELECT surface, conversation_id, draft_artifact_id, source_part_id, source_call_id,
                   model_name, model_evidence, definition_sha256, recorded_at
            FROM catalog_origin_receipts WHERE resource_kind=:kind AND resource_id=:id
            ORDER BY id DESC LIMIT 1
        """),
                {"kind": resource_kind, "id": resource_id},
            )
        )
        .mappings()
        .one_or_none()
    )
