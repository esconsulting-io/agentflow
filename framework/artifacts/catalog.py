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
    is_available_in_catalog: bool = True
    is_registered_to_agent: bool | None = None
    created_by_user_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def inline_title(self) -> str:
        return self.label

    @property
    def is_available(self) -> bool:
        if self.is_registered_to_agent is None:
            return self.is_available_in_catalog
        return self.is_available_in_catalog and self.is_registered_to_agent


def _row_value(row: Any, key: str, index: int, default: Any = None) -> Any:
    mapping = getattr(row, "_mapping", None)
    if mapping is not None and key in mapping:
        return mapping[key]
    try:
        return row[index]
    except IndexError:
        return default


def _row_to_artifact(row) -> Artifact:
    return Artifact(
        id=str(_row_value(row, "id", 0)),
        name=_row_value(row, "name", 1),
        description=_row_value(row, "description", 2) or "",
        label=_row_value(row, "label", 3),
        icon=_row_value(row, "icon", 4),
        body=_row_value(row, "body", 5) or "",
        default_status=_row_value(row, "default_status", 6),
        in_progress_status=_row_value(row, "in_progress_status", 7) or "",
        actions=dict(_row_value(row, "actions", 8, {}) or {}),
        requires_review=bool(_row_value(row, "requires_review", 9, False)),
        review_resolves_on=tuple(_row_value(row, "review_resolves_on", 10, ()) or ()),
        supports_streaming=bool(_row_value(row, "supports_streaming", 11, True)),
        display_mode=_row_value(row, "display_mode", 12),
        summarizer_name=_row_value(row, "summarizer_name", 13),
        is_available_in_catalog=bool(_row_value(row, "is_available_in_catalog", 14, True)),
        is_registered_to_agent=_row_value(row, "is_registered_to_agent", 15),
        created_by_user_id=_row_value(row, "created_by_user_id", 16),
        created_at=_row_value(row, "created_at", 17),
        updated_at=_row_value(row, "updated_at", 18),
    )


_SELECT = (
    "SELECT id, name, description, label, icon, body, default_status, "
    "in_progress_status, actions, requires_review, review_resolves_on, "
    "supports_streaming, display_mode, summarizer_name, enabled AS is_available_in_catalog, "
    "NULL AS is_registered_to_agent, "
    "created_by_user_id, created_at, updated_at "
    "FROM artifacts"
)


async def list_artifacts(
    *,
    db,
    agent_id: str | None = None,
    scope: list[str] | None = None,
    include_disabled: bool = False,
) -> list[Artifact]:
    """Artifacts visible to an agent, sorted by name.

    - ``agent_id=None`` returns every enabled, active artifact in the tenant.
    - ``scope`` is an allowlist intersect (artifact ids) for per-call
      narrowing; it can't grant artifacts the agent isn't already entitled
      to via the ``agent_artifacts`` junction.
    """
    async with db.async_session_factory() as session:
        if agent_id:
            disabled_filter = "" if include_disabled else "AND j.is_active = true AND a.enabled = true"
            sql = (
                "SELECT a.id, a.name, a.description, a.label, a.icon, a.body, "
                "a.default_status, a.in_progress_status, a.actions, a.requires_review, "
                "a.review_resolves_on, a.supports_streaming, a.display_mode, a.summarizer_name, "
                "a.enabled AS is_available_in_catalog, j.is_active AS is_registered_to_agent, "
                "a.created_by_user_id, a.created_at, a.updated_at "
                "FROM artifacts a "
                "JOIN agent_artifacts j ON a.id = j.artifact_id "
                "WHERE j.agent_id = :agent_id AND a.is_active = true "
                f"{disabled_filter} "
                "ORDER BY a.name"
            )
            result = await session.execute(sa_text(sql), {"agent_id": agent_id})
        else:
            disabled_filter = "" if include_disabled else "AND enabled = true"
            result = await session.execute(sa_text(f"{_SELECT} WHERE is_active = true {disabled_filter} ORDER BY name"))
        rows = result.all()

    catalog = [_row_to_artifact(r) for r in rows]
    if scope is not None:
        allowed = set(scope)
        catalog = [a for a in catalog if a.id in allowed]
    return catalog


async def get_artifact(db, id_or_name: str, *, include_disabled: bool = False) -> Artifact | None:
    """Look up an artifact by id (UUID) or name."""
    async with db.async_session_factory() as session:
        disabled_filter = "" if include_disabled else "AND enabled = true"
        row = await session.execute(
            sa_text(f"{_SELECT} WHERE (name = :v OR id::text = :v) AND is_active = true {disabled_filter} LIMIT 1"),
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
