"""Retained authored-definition revisions, read for the version-history endpoints.

Agents, artifact types, prompt blocks, skills and tools each keep superseded definitions in a
``*_definition_versions`` table keyed by the owner's id and a revision number. The history endpoints list those
revisions, read one retained document, and compare or restore it against the current definition.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, cast

from sqlalchemy import select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.agent_definition_history import agent_definition_document
from agentflow_core.database.migration_models import (
    Agent,
    AgentDefinitionVersion,
    ArtifactDefinitionVersion,
    PromptBlockDefinitionVersion,
    SkillDefinitionVersion,
    ToolDefinitionVersion,
)
from agentflow_core.utils.json_types import JsonObject

DefinitionKind = Literal["agent", "artifact_type", "prompt_block", "skill", "tool"]

_VERSION_TABLES: dict[DefinitionKind, Any] = {
    "agent": AgentDefinitionVersion,
    "artifact_type": ArtifactDefinitionVersion,
    "prompt_block": PromptBlockDefinitionVersion,
    "skill": SkillDefinitionVersion,
    "tool": ToolDefinitionVersion,
}
_OWNER_COLUMNS: dict[DefinitionKind, str] = {
    "agent": "agent_id",
    "artifact_type": "artifact_type_id",
    "prompt_block": "prompt_block_id",
    "skill": "skill_id",
    "tool": "tool_id",
}


def _owner_column(kind: DefinitionKind) -> Any:
    return getattr(_VERSION_TABLES[kind], _OWNER_COLUMNS[kind])


async def list_definition_versions(
    session: AsyncSession, kind: DefinitionKind, owner_id: object, *, before_revision: int | None, limit: int
) -> list[RowMapping]:
    """Newest-first ``revision``, ``superseded_at`` and ``superseded_by_user_id`` of an owner's retained revisions."""
    version = _VERSION_TABLES[kind]
    query = select(version.revision, version.superseded_at, version.superseded_by_user_id).where(
        _owner_column(kind) == owner_id
    )
    if before_revision is not None:
        query = query.where(version.revision < before_revision)
    rows = await session.execute(query.order_by(version.revision.desc()).limit(limit))
    return list(rows.mappings())


async def read_definition_document(session: AsyncSession, kind: DefinitionKind, owner_id: object, revision: int) -> Any:
    """The retained definition document of one revision, or None when that revision is not stored."""
    version = _VERSION_TABLES[kind]
    return await session.scalar(
        select(version.document).where(_owner_column(kind) == owner_id, version.revision == revision)
    )


async def use_repeatable_read(session: AsyncSession) -> None:
    """Open the session's connection at REPEATABLE READ, so a comparison or restore reads one snapshot."""
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})


async def set_read_only_snapshot(session: AsyncSession) -> None:
    """Make the session's open transaction a REPEATABLE READ, READ ONLY snapshot (call first in the transaction)."""
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))


@dataclass(frozen=True)
class AuthoredAgent:
    """An agent row as the agent history endpoints read it."""

    _row: Agent

    @property
    def is_active(self) -> bool:
        return self._row.is_live

    @property
    def is_system_agent(self) -> bool:
        return cast(bool, self._row.is_system_agent)

    @property
    def revision(self) -> int:
        return cast(int, self._row.revision)

    @property
    def llm_config(self) -> JsonObject:
        return self._row.llm_config

    def definition(self) -> JsonObject:
        """The current authored definition, shaped like a retained one."""
        return agent_definition_document(self._row)["definition"]


async def get_authored_agent(session: AsyncSession, agent_id: str) -> AuthoredAgent | None:
    """The agent row by primary key (from the session's identity map when already loaded), or None."""
    row = await session.get(Agent, agent_id)
    return None if row is None else AuthoredAgent(row)
