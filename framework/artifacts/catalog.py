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

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.logging.enhanced_logger import get_logger
from framework.plugins.contracts import ScopeRef
from framework.services.catalog_ownership import catalog_owners
from framework.services.catalog_scope_policy import can_read_catalog_owner
from framework.utils.db_session import session_scope

logger = get_logger()

NON_LLM_AUTHORED_ARTIFACT_TYPES = frozenset(
    {
        "automation",
        "draft_plan",
        "model_council",
        "model_election",
        "podcast_episode",
        "python_execution_result",
    }
)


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
    mdx_source: str | None = None
    example_data: dict[str, Any] | None = None
    available: bool = True
    is_active: bool = True
    created_by_user_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    owner_scope: ScopeRef | None = None

    @property
    def inline_title(self) -> str:
        return self.label


def _row_to_artifact(row, *, owner_scope: ScopeRef | None) -> Artifact:
    # Catalog metadata is imported during database setup; renderer imports require the completed database module.
    from framework.artifacts.custom_renderer import CUSTOM_ARTIFACT_TITLE_GUIDANCE, is_generated_custom_artifact_type

    values = row._mapping
    body = values["body"]
    if (
        is_generated_custom_artifact_type(values["name"])
        and body
        and values.get("mdx_source") is not None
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
        render_spec=dict(values["render_spec"]) if values.get("render_spec") is not None else None,
        example_content=dict(values["example_content"]) if values.get("example_content") is not None else None,
        mdx_source=values.get("mdx_source"),
        example_data=dict(values["example_data"]) if values.get("example_data") is not None else None,
        available=values["available"],
        is_active=values.get("is_active", True),
        created_by_user_id=values["created_by_user_id"],
        created_at=values["created_at"],
        updated_at=values["updated_at"],
        owner_scope=owner_scope,
    )


_SELECT = (
    "SELECT id, name, description, label, icon, body, default_status, "
    "in_progress_status, actions, requires_review, review_resolves_on, "
    "supports_streaming, display_mode, summarizer_name, render_spec, example_content, mdx_source, example_data, "
    "available, is_active, "
    "created_by_user_id, created_at, updated_at, owner_scope "
    "FROM artifacts"
)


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
                "SELECT a.id, a.name, a.description, a.label, a.icon, "
                + ("a.body, " if include_body else "'' AS body, ")
                + "a.default_status, a.in_progress_status, a.actions, a.requires_review, "
                "a.review_resolves_on, a.supports_streaming, a.display_mode, a.summarizer_name, "
                "a.render_spec, a.example_content, a.mdx_source, a.example_data, "
                "a.available, a.is_active, "
                "a.created_by_user_id, a.created_at, a.updated_at, a.owner_scope "
                "FROM artifacts a "
                "JOIN agent_artifacts j ON a.id = j.artifact_id "
                "WHERE j.agent_id = :agent_id AND j.is_active = true AND a.is_active = true "
                f"{availability_filter} {name_filter} "
                "ORDER BY a.name"
            )
            result = await scoped_session.execute(sa_text(sql), {**params, "agent_id": agent_id})
        else:
            availability_filter = "" if include_unavailable else "AND available = true"
            active_filter = "true" if include_archived else "is_active = true"
            name_filter = "" if names is None else "AND name = ANY(CAST(:names AS text[]))"
            projection = _SELECT if include_body else _SELECT.replace("icon, body,", "icon, '' AS body,")
            result = await scoped_session.execute(
                sa_text(f"{projection} WHERE {active_filter} {availability_filter} {name_filter} ORDER BY name"), params
            )
        rows = result.all()
        owners = await catalog_owners(scoped_session, "artifact_type", [str(row._mapping["id"]) for row in rows])

    catalog = [
        _row_to_artifact(row, owner_scope=owners[artifact_id])
        for row in rows
        if (artifact_id := str(row._mapping["id"])) in owners and can_read_catalog_owner(owners[artifact_id])
    ]
    if scope is not None:
        allowed = set(scope)
        catalog = [a for a in catalog if a.id in allowed]
    return catalog


async def list_artifact_summaries(
    *, db, include_unavailable: bool = False, session: AsyncSession | None = None
) -> list[dict[str, Any]]:
    """Settings rows without teaching prompts, renderer source, or example payloads.

    Applies the same catalog-ownership read policy as ``list_artifacts``: rows
    whose owner is unresolved or outside the caller's selected scope are
    omitted, and each row carries its resolved ``owner_scope``.
    """
    async with session_scope(db, session) as scoped:
        result = await scoped.execute(
            sa_text("""
                SELECT id::text AS id, name, description, label, icon,
                       default_status, in_progress_status, actions, requires_review,
                       review_resolves_on, supports_streaming,
                       display_mode, available, created_by_user_id, created_at, updated_at,
                       (render_spec IS NOT NULL OR COALESCE(mdx_source <> '', false)) AS has_custom_renderer
                FROM artifacts
                WHERE is_active = true AND (:include_unavailable OR available = true)
                ORDER BY name
            """),
            {"include_unavailable": include_unavailable},
        )
        rows = [dict(row) for row in result.mappings()]
        owners = await catalog_owners(scoped, "artifact_type", [row["id"] for row in rows])
    return [
        {**row, "owner_scope": owners[row["id"]]}
        for row in rows
        if row["id"] in owners and can_read_catalog_owner(owners[row["id"]])
    ]


async def get_artifact_labels(db, names: list[str]) -> dict[str, str]:
    """Saved-instance fallback labels, including inactive/unavailable definitions visible in the current scope.

    Read only label identities and resolve ownership in one batch; never fetch renderer source or examples.
    """
    if not names:
        return {}
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text("""
                SELECT DISTINCT ON (name) id::text AS id, name, label
                FROM artifacts
                WHERE name = ANY(CAST(:names AS text[]))
                ORDER BY name, is_active DESC, updated_at DESC
            """),
            {"names": list(dict.fromkeys(names))},
        )
        rows = result.all()
        owners = await catalog_owners(session, "artifact_type", [str(row._mapping["id"]) for row in rows])
    return {
        row._mapping["name"]: row._mapping["label"]
        for row in rows
        if str(row._mapping["id"]) in owners and can_read_catalog_owner(owners[str(row._mapping["id"])])
    }


async def get_artifact(
    db,
    id_or_name: str,
    *,
    include_unavailable: bool = False,
    include_archived: bool = False,
) -> Artifact | None:
    """Look up an artifact by id (UUID) or name, optionally including archives."""
    async with db.async_session_factory() as session:
        availability_filter = "" if include_unavailable else "AND available = true"
        active_filter = "true" if include_archived else "is_active = true"
        row = await session.execute(
            sa_text(
                f"{_SELECT} WHERE (name = :v OR id::text = :v) AND {active_filter} {availability_filter} "
                "ORDER BY (id::text = :v) DESC, is_active DESC, updated_at DESC LIMIT 1"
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
        if state.get(action_name):
            return action_name
    return spec.default_status
