"""Tenant artifact-type catalog reads.

Artifact-type metadata lives in the ``artifacts`` table (per-conversation instances live in
``artifact_instances``). Each type's ``summarizer_name`` names a function registered in
``framework.artifacts.summarizers``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.custom_renderer import CUSTOM_ARTIFACT_TITLE_GUIDANCE, is_generated_custom_artifact_type
from agentflow_core.catalog_ownership import catalog_owners
from agentflow_core.catalog_scope_policy import can_read_catalog_owner, catalog_owner_reader
from agentflow_core.database.proposed_assignments import assignment_text
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.utils.db_session import session_scope

logger = get_logger()


@dataclass(slots=True, frozen=True)
class Artifact:
    """Artifact catalog entry."""

    id: str
    name: str
    description: str
    label: str
    icon: str
    body: str
    default_status: str
    in_progress_status: str
    actions: dict[str, str | None] = field(default_factory=dict)
    requires_review: bool = False
    review_resolves_on: tuple[str, ...] = field(default_factory=tuple)
    supports_streaming: bool = True
    display_mode: str = "panel"
    summarizer_name: str | None = None
    mdx_source: str | None = None
    example_data: dict[str, Any] | None = None
    available: bool = True
    is_active: bool = True
    created_by_user_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    owner_scope: ScopeRef | None = None
    revision: int = 1

    @property
    def inline_title(self) -> str:
        return self.label


def _row_to_artifact(row, *, owner_scope: ScopeRef | None) -> Artifact:
    values = row._mapping
    body = values["body"]
    if (
        is_generated_custom_artifact_type(values["name"])
        and body
        and values["mdx_source"] is not None
        and CUSTOM_ARTIFACT_TITLE_GUIDANCE not in body
    ):
        body = f"{body}\n\n{CUSTOM_ARTIFACT_TITLE_GUIDANCE}"
    return Artifact(
        id=str(values["id"]),
        name=values["name"],
        description=values["description"],
        label=values["label"],
        icon=values["icon"],
        body=body,
        default_status=values["default_status"],
        in_progress_status=values["in_progress_status"],
        actions=dict(values["actions"]),
        requires_review=values["requires_review"],
        review_resolves_on=tuple(values["review_resolves_on"]),
        supports_streaming=values["supports_streaming"],
        display_mode=values["display_mode"],
        summarizer_name=values["summarizer_name"],
        mdx_source=values["mdx_source"],
        example_data=dict(values["example_data"]) if values["example_data"] is not None else None,
        available=values["available"],
        is_active=values["is_active"],
        created_by_user_id=values["created_by_user_id"],
        created_at=values["created_at"],
        updated_at=values["updated_at"],
        owner_scope=owner_scope,
        revision=values["revision"],
    )


_COLUMNS = (
    "revision",
    "id",
    "name",
    "description",
    "label",
    "icon",
    "body",
    "default_status",
    "in_progress_status",
    "actions",
    "requires_review",
    "review_resolves_on",
    "supports_streaming",
    "display_mode",
    "summarizer_name",
    "mdx_source",
    "example_data",
    "available",
    "is_active",
    "created_by_user_id",
    "created_at",
    "updated_at",
    "owner_scope",
)


def _column(column: str, *, prefix: str, include_body: bool) -> str:
    if column == "body" and not include_body:
        return "'' AS body"
    if column == "is_active":
        # archived_at is the lifecycle column (CQ-093); the catalog entry keeps is_active, derived from it.
        return f"({prefix}archived_at IS NULL) AS is_active"
    return f"{prefix}{column}"


def _projection(*, prefix: str = "", include_body: bool = True) -> str:
    """Catalog column list; ``include_body=False`` selects an empty teaching body."""
    return ", ".join(_column(column, prefix=prefix, include_body=include_body) for column in _COLUMNS)


_SELECT = f"SELECT {_projection()} FROM artifacts"  # noqa: S608  # QRY-5[module-constant]: _projection() joins the fixed _COLUMNS tuple


async def list_artifacts(
    *,
    db,
    agent_id: str | None = None,
    scope: list[str] | None = None,
    include_unavailable: bool = False,
    include_archived: bool = False,
    include_body: bool = True,
    session: AsyncSession | None = None,
    names: list[str] | None = None,
) -> list[Artifact]:
    """Artifacts visible to an agent, sorted by name.

    ``include_body=False`` omits the teaching prompt for metadata-only callers.
    Other render fields remain available. Full bodies are loaded by default.

    This reads direct assignments only. Run-time composition (outputs included
    by an agent's tools and skills) goes through ``runtime_resource_catalog``.

    - ``agent_id=None`` returns every available, active artifact in the tenant.
    - ``scope`` is an allowlist intersect (artifact ids) for per-call
      narrowing; it can't grant artifacts the agent isn't already entitled
      to via the ``agent_artifacts`` junction.
    """
    if agent_id is not None and include_archived:
        raise ValueError("archived artifacts are only valid without agent_id")
    params = {} if names is None else {"names": names}
    async with session_scope(db, session) as scoped_session:
        if agent_id:
            availability_filter = "" if include_unavailable else "AND a.available = true"
            name_filter = "" if names is None else "AND a.name = ANY(CAST(:names AS text[]))"
            sql = (
                f"SELECT {_projection(prefix='a.', include_body=include_body)} "  # noqa: S608  # QRY-5[sql-builder]: _COLUMNS projection; filters are literal clauses
                "FROM artifacts a "
                "JOIN agent_artifacts j ON a.id = j.artifact_id "
                "WHERE j.agent_id = :agent_id AND j.archived_at IS NULL AND a.archived_at IS NULL "
                f"{availability_filter} {name_filter} "
                "ORDER BY a.name"
            )
            result = await scoped_session.execute(assignment_text(sql), {**params, "agent_id": agent_id})
        else:
            availability_filter = "" if include_unavailable else "AND available = true"
            active_filter = "true" if include_archived else "archived_at IS NULL"
            name_filter = "" if names is None else "AND name = ANY(CAST(:names AS text[]))"
            result = await scoped_session.execute(
                sa_text(
                    f"SELECT {_projection(include_body=include_body)} FROM artifacts "  # noqa: S608  # QRY-5[sql-builder]: _COLUMNS projection; filters are literal clauses
                    f"WHERE {active_filter} {availability_filter} {name_filter} ORDER BY name"
                ),
                params,
            )
        rows = result.all()
        owners = await catalog_owners(scoped_session, "artifact_type", [str(row._mapping["id"]) for row in rows])

    can_read = catalog_owner_reader()
    catalog = [
        _row_to_artifact(row, owner_scope=owners[artifact_id])
        for row in rows
        if (artifact_id := str(row._mapping["id"])) in owners and can_read(owners[artifact_id])
    ]
    if scope is not None:
        allowed = set(scope)
        catalog = [a for a in catalog if a.id in allowed]
    return catalog


async def get_artifact_labels(db, names: list[str]) -> dict[str, str]:
    """Saved-instance fallback labels, including inactive/unavailable definitions visible in the current scope.

    Read only label identities and resolve ownership in one batch; never fetch renderer source or examples.
    """
    if not names:
        return {}
    async with session_scope(db, None) as session:
        result = await session.execute(
            sa_text("""
                SELECT DISTINCT ON (name) id::text AS id, name, label
                FROM artifacts
                WHERE name = ANY(CAST(:names AS text[]))
                ORDER BY name, (archived_at IS NULL) DESC, updated_at DESC
            """),
            {"names": list(dict.fromkeys(names))},
        )
        rows = result.all()
        owners = await catalog_owners(session, "artifact_type", [str(row._mapping["id"]) for row in rows])
    can_read = catalog_owner_reader()
    return {
        row._mapping["name"]: row._mapping["label"]
        for row in rows
        if str(row._mapping["id"]) in owners and can_read(owners[str(row._mapping["id"])])
    }


async def get_artifact(
    db,
    id_or_name: str,
    *,
    include_unavailable: bool = False,
    include_archived: bool = False,
    session=None,
) -> Artifact | None:
    """Look up an artifact by id (UUID) or name, optionally including archives."""
    async with session_scope(db, session) as session:
        availability_filter = "" if include_unavailable else "AND available = true"
        active_filter = "true" if include_archived else "archived_at IS NULL"
        row = await session.execute(
            sa_text(
                f"{_SELECT} WHERE (name = :v OR id::text = :v) AND {active_filter} {availability_filter} "
                "ORDER BY (id::text = :v) DESC, (archived_at IS NULL) DESC, updated_at DESC LIMIT 1"
            ),
            {"v": id_or_name},
        )
        result = row.first()
        artifact_id = str(result._mapping["id"]) if result is not None else None
        owners = await catalog_owners(session, "artifact_type", [artifact_id]) if artifact_id is not None else {}
    if artifact_id is None or artifact_id not in owners or not can_read_catalog_owner(owners[artifact_id]):
        return None
    return _row_to_artifact(result, owner_scope=owners[artifact_id])


def derive_status(spec: Artifact, state: dict[str, Any]) -> str:
    """Map an artifact's runtime state dict to a human-readable status label.

    Resolution: iterate ``spec.actions`` in REVERSE declaration order and
    return the first action whose corresponding state flag is truthy. Falls
    back to ``spec.default_status`` if no action flag is set.

    Later-declared actions therefore take priority. This matters when an
    artifact can transition through multiple states in sequence — e.g. a draft
    can be both ``sent`` and later ``deleted``; declaring ``deleted`` last makes
    deletion mask the prior state. Authors must order the ``actions`` dict so
    the most-terminal / highest-priority label comes last.
    """
    for action_name in reversed(list(spec.actions)):
        if action_name not in {"viewed", "downloaded"} and state.get(action_name) is True:
            return action_name
    return spec.default_status
