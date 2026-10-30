"""Client catalog projections for extension-supplied exposure policy."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import text

from framework.extensions.catalog_exposure import is_tool_exposed_in_catalog
from framework.extensions.contributions import extension_contribution_registry
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments
from framework.utils.db_session import session_scope


def exposed_tool_assignment_ids(assignments: ActiveAgentToolAssignments) -> list[str]:
    """Return client-visible IDs while leaving the runtime assignment snapshot intact."""
    return [
        tool_id
        for tool_id, tool_name in zip(assignments.tool_ids, assignments.tool_names, strict=True)
        if is_tool_exposed_in_catalog(tool_name)
    ]


async def exposed_artifact_assignment_ids_by_agent(
    db: Any,
    artifact_ids_by_agent_id: Mapping[str, list[str]],
    *,
    session=None,
) -> dict[str, list[str]]:
    """Filter artifact assignment IDs with one bounded catalog-name lookup."""
    hidden_names = extension_contribution_registry.hidden_catalog_artifact_names()
    if not hidden_names:
        return {agent_id: list(artifact_ids) for agent_id, artifact_ids in artifact_ids_by_agent_id.items()}

    artifact_ids = sorted({artifact_id for ids in artifact_ids_by_agent_id.values() for artifact_id in ids})
    if not artifact_ids:
        return {agent_id: [] for agent_id in artifact_ids_by_agent_id}

    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            text("SELECT id::text AS id, name FROM artifacts WHERE id = ANY(CAST(:artifact_ids AS uuid[]))"),
            {"artifact_ids": artifact_ids},
        )
    hidden_ids = {str(row.id) for row in result.fetchall() if str(row.name) in hidden_names}
    return {
        agent_id: [artifact_id for artifact_id in ids if artifact_id not in hidden_ids]
        for agent_id, ids in artifact_ids_by_agent_id.items()
    }


async def exposed_artifact_assignment_ids(db: Any, artifact_ids: list[str]) -> list[str]:
    """Single-agent wrapper around the batched artifact projection."""
    return (await exposed_artifact_assignment_ids_by_agent(db, {"agent": artifact_ids}))["agent"]


__all__ = [
    "exposed_artifact_assignment_ids",
    "exposed_artifact_assignment_ids_by_agent",
    "exposed_tool_assignment_ids",
]
