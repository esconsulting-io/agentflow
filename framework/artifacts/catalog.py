"""
Artifact catalog — DB-backed.

Artifact metadata lives in the ``artifacts`` table; the per-conversation
runtime instances live in ``artifact_instances``. Each artifact carries a
``summarizer_name`` referencing a function in
``framework.artifacts.summarizers``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import bindparam, text as sa_text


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
    render_spec: dict[str, Any] | None = None
    example_content: dict[str, Any] | None = None
    available: bool = True
    created_by_user_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def inline_title(self) -> str:
        return self.label


def _row_to_artifact(row) -> Artifact:
    values = row._mapping
    return Artifact(
        id=str(values["id"]),
        name=values["name"],
        description=values["description"],
        label=values["label"],
        icon=values["icon"],
        body=values["body"],
        default_status=values["default_status"],
        in_progress_status=values["in_progress_status"],
        actions=dict(values["actions"]),
        requires_review=values["requires_review"],
        review_resolves_on=tuple(values["review_resolves_on"]),
        supports_streaming=values["supports_streaming"],
        display_mode=values["display_mode"],
        summarizer_name=values["summarizer_name"],
        render_spec=dict(values["render_spec"]) if values["render_spec"] is not None else None,
        example_content=dict(values["example_content"]) if values["example_content"] is not None else None,
        available=values["available"],
        created_by_user_id=values["created_by_user_id"],
        created_at=values["created_at"],
        updated_at=values["updated_at"],
    )


_SELECT = (
    "SELECT id, name, description, label, icon, body, default_status, "
    "in_progress_status, actions, requires_review, review_resolves_on, "
    "supports_streaming, display_mode, summarizer_name, render_spec, example_content, available, "
    "created_by_user_id, created_at, updated_at "
    "FROM artifacts"
)


async def list_artifacts(
    *,
    db,
    agent_id: str | None = None,
    scope: list[str] | None = None,
    include_unavailable: bool = False,
    include_deleted_renderers: bool = False,
) -> list[Artifact]:
    """Artifacts visible to an agent, sorted by name.

    Use this full-record API when callers need artifact content or metadata.
    Callers that only need available artifact identifiers and names should use
    ``list_artifact_names`` instead; that narrow API avoids hydrating bodies,
    render specs, and examples.

    - ``agent_id=None`` returns every available, active artifact in the tenant.
    - ``scope`` is an allowlist intersect (artifact ids) for per-call
      narrowing; it can't grant artifacts the agent isn't already entitled
      to via the ``agent_artifacts`` junction.
    - ``include_deleted_renderers`` preserves custom renderer metadata for
      artifact instances already present in conversation history. It is only
      supported for the tenant-wide rendering catalog.
    """
    if agent_id is not None and include_deleted_renderers:
        raise ValueError("include_deleted_renderers is only valid without agent_id")
    async with db.async_session_factory() as session:
        if agent_id:
            availability_filter = "" if include_unavailable else "AND a.available = true"
            sql = (
                "SELECT a.id, a.name, a.description, a.label, a.icon, a.body, "
                "a.default_status, a.in_progress_status, a.actions, a.requires_review, "
                "a.review_resolves_on, a.supports_streaming, a.display_mode, a.summarizer_name, "
                "a.render_spec, a.example_content, "
                "a.available, "
                "a.created_by_user_id, a.created_at, a.updated_at "
                "FROM artifacts a "
                "JOIN agent_artifacts j ON a.id = j.artifact_id "
                "WHERE j.agent_id = :agent_id AND j.is_active = true AND a.is_active = true "
                f"{availability_filter} "
                "ORDER BY a.name"
            )
            result = await session.execute(sa_text(sql), {"agent_id": agent_id})
        else:
            availability_filter = "" if include_unavailable else "AND available = true"
            active_filter = (
                "(is_active = true OR (is_active = false AND render_spec IS NOT NULL))"
                if include_deleted_renderers
                else "is_active = true"
            )
            result = await session.execute(
                sa_text(f"{_SELECT} WHERE {active_filter} {availability_filter} ORDER BY name")
            )
        rows = result.all()

    catalog = [_row_to_artifact(r) for r in rows]
    if scope is not None:
        allowed = set(scope)
        catalog = [a for a in catalog if a.id in allowed]
    return catalog


async def list_artifact_names(
    *,
    db,
    agent_id: str,
    scope: list[str] | None = None,
) -> frozenset[str]:
    """Names of the available artifacts assigned to an agent.

    This is the narrow hot-path API for callers that only need artifact
    identifiers and names. It must not hydrate full artifact records such as
    bodies, render specs, or examples; use ``list_artifacts`` when that
    metadata is required.

    Prompt assembly runs this on every turn but needs nothing except the names.
    Going through ``list_artifacts`` would select the whole catalog row for each
    artifact — ``body``, ``render_spec`` and ``example_content`` included — and
    hold a tenant connection for the transfer. Those pools are small by design
    (see ``framework/database/connection.py``), so the columns that are read
    are the ones selected.

    ``scope`` narrows to an allowlist of artifact ids exactly as it does in
    ``list_artifacts``: it intersects, and cannot grant an artifact the agent is
    not already entitled to through ``agent_artifacts``.
    """
    sql = (
        "SELECT a.name "
        "FROM artifacts a "
        "JOIN agent_artifacts j ON a.id = j.artifact_id "
        "WHERE j.agent_id = :agent_id AND j.is_active = true AND a.is_active = true "
        "AND a.available = true"
    )
    params: dict[str, Any] = {"agent_id": agent_id}
    statement = sa_text(sql)
    if scope is not None:
        # ``expanding`` renders the list into the statement, which is how the
        # rest of the codebase binds an id list and keeps an empty ``scope``
        # meaning "nothing is allowed" rather than a bind error.
        statement = sa_text(f"{sql} AND a.id::text IN :scope").bindparams(bindparam("scope", expanding=True))
        params["scope"] = list(scope)

    async with db.async_session_factory() as session:
        result = await session.execute(statement, params)
        return frozenset(row[0] for row in result.all())


async def get_artifact(
    db,
    id_or_name: str,
    *,
    include_unavailable: bool = False,
    include_deleted_renderer: bool = False,
) -> Artifact | None:
    """Look up an artifact by id (UUID) or name."""
    async with db.async_session_factory() as session:
        availability_filter = "" if include_unavailable else "AND available = true"
        active_filter = (
            "(is_active = true OR (is_active = false AND render_spec IS NOT NULL))"
            if include_deleted_renderer
            else "is_active = true"
        )
        row = await session.execute(
            sa_text(f"{_SELECT} WHERE (name = :v OR id::text = :v) AND {active_filter} {availability_filter} LIMIT 1"),
            {"v": id_or_name},
        )
        result = row.first()
    return _row_to_artifact(result) if result else None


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
        if state.get(action_name):
            return action_name
    return spec.default_status
