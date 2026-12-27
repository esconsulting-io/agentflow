"""Canonical reads for active parent/sub-agent execution relationships."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
from typing import Any

from sqlalchemy import text

from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.db_session import session_scope


class InactiveSubAgentRelationshipError(RuntimeError):
    """Raised when dispatch targets are no longer active children of a parent."""

    def __init__(self, child_ids: Collection[str]):
        self.child_ids = tuple(sorted(child_ids))
        super().__init__(f"Sub-agents are no longer available for this agent: {', '.join(self.child_ids)}")


@dataclass(frozen=True)
class ActiveSubAgentRelationship:
    """One active parent-child edge and its execution-policy identity."""

    child_id: str
    child_name: str
    fingerprint: str
    config: dict[str, Any] = field(default_factory=dict)


def _fingerprint_instant(value: object) -> str:
    """Render ``agents.updated_at`` as the naive column did (UTC wall clock), so fingerprints survive CQ-038."""
    if isinstance(value, datetime):
        return str(as_utc_aware(value).replace(tzinfo=None))
    return str(value)


def _relationship_fingerprint(row: Any) -> str:
    child_metadata = {} if row[3] is None else row[3]
    if not isinstance(child_metadata, dict):
        raise ValueError(f"agents.extra_metadata for sub-agent '{row[1]}' must be an object or null")
    payload = json.dumps(
        {
            "child_metadata": child_metadata,
            "assignment": row[5],
            "child_updated_at": _fingerprint_instant(row[4]),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


async def get_active_sub_agent_relationships(
    db: Any,
    parent_ids: Collection[str],
    *,
    session: Any | None = None,
) -> dict[str, tuple[ActiveSubAgentRelationship, ...]]:
    """Return active child relationships for each requested parent ID.

    ``session`` shares one caller-owned session so batched authority reads pay a
    single connection checkout instead of one per query.
    """
    requested_ids = list(parent_ids)
    if not requested_ids:
        return {}

    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            text("""
                SELECT
                    rel.parent_id,
                    rel.child_id,
                    child.name AS child_name,
                    child.extra_metadata AS child_metadata,
                    child.updated_at AS child_updated_at, rel.config
                FROM agent_subagents rel
                JOIN agents parent ON parent.id = rel.parent_id AND parent.archived_at IS NULL
                JOIN agents child ON child.id = rel.child_id AND child.archived_at IS NULL
                WHERE rel.parent_id = ANY(CAST(:parent_ids AS text[]))
                  AND rel.archived_at IS NULL
                ORDER BY rel.parent_id, rel.child_id
            """),
            {"parent_ids": requested_ids},
        )
        rows = result.fetchall()

    return sub_agent_relationships_from_rows(requested_ids, rows)


def sub_agent_relationships_from_rows(
    parent_ids: Collection[str], rows: Sequence[Any]
) -> dict[str, tuple[ActiveSubAgentRelationship, ...]]:
    relationships: dict[str, list[ActiveSubAgentRelationship]] = {parent_id: [] for parent_id in parent_ids}
    for row in rows:
        parent_id = str(row[0])
        child_id = str(row[1])
        relationships.setdefault(parent_id, []).append(
            ActiveSubAgentRelationship(
                child_id=child_id,
                child_name=str(row[2] or child_id),
                fingerprint=_relationship_fingerprint(row),
                config=row[5],
            )
        )
    return {parent_id: tuple(children) for parent_id, children in relationships.items()}


async def get_active_sub_agent_child_ids(
    db: Any,
    *,
    session: Any | None = None,
) -> set[str]:
    """Return child IDs from every active relationship.

    This intentionally does not require either endpoint agent to remain active.
    Eval target filtering historically treated the relationship row as the
    authority and must continue hiding an active child whose parent was later
    deactivated.
    """
    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            text("""
                SELECT DISTINCT rel.child_id
                FROM agent_subagents rel
                WHERE rel.archived_at IS NULL
            """),
            {},
        )
        rows = result.fetchall()

    return {str(row[0]) for row in rows}


async def require_active_sub_agent_relationships(
    db: Any,
    parent_id: str,
    child_ids: Collection[str],
    expected_fingerprints: Mapping[str, str] | None = None,
    *,
    session: Any | None = None,
) -> None:
    """Fail unless requested children retain their relationship and execution policy."""
    requested = set(child_ids)
    if not requested:
        return
    live = await get_active_sub_agent_relationships(db, [parent_id], session=session)
    active_relationships = live.get(parent_id, ())
    active = {relationship.child_id for relationship in active_relationships}
    unavailable = requested - active
    if expected_fingerprints is not None:
        live_fingerprints = {relationship.child_id: relationship.fingerprint for relationship in active_relationships}
        unavailable.update(
            child_id for child_id in requested if expected_fingerprints.get(child_id) != live_fingerprints.get(child_id)
        )
    if unavailable:
        raise InactiveSubAgentRelationshipError(unavailable)
