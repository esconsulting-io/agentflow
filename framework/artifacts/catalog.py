"""
Artifact catalog — DB-backed.

Artifact metadata lives in the ``artifacts`` table; the per-conversation
runtime instances live in ``artifact_instances``. Each artifact carries a
``summarizer_name`` referencing a function in
``framework.artifacts.summarizers``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text as sa_text


@dataclass(slots=True, frozen=True)
class Artifact:
    """Artifact catalog entry (LLM-emitted artifact type)."""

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

    @property
    def inline_title(self) -> str:
        label = self.label
        if len(label) > 1:
            return label[0] + label[1:].lower()
        return label


def _row_to_artifact(row) -> Artifact:
    return Artifact(
        id=str(row[0]),
        name=row[1],
        description=row[2] or "",
        label=row[3],
        icon=row[4],
        body=row[5] or "",
        default_status=row[6],
        in_progress_status=row[7] or "",
        actions=dict(row[8] or {}),
        requires_review=bool(row[9]),
        review_resolves_on=tuple(row[10] or ()),
        supports_streaming=bool(row[11]),
        display_mode=row[12],
        summarizer_name=row[13],
    )


_SELECT = (
    "SELECT id, name, description, label, icon, body, default_status, "
    "in_progress_status, actions, requires_review, review_resolves_on, "
    "supports_streaming, display_mode, summarizer_name "
    "FROM artifacts"
)


async def list_artifacts(
    *,
    db,
    agent_id: str | None = None,
    scope: list[str] | None = None,
) -> list[Artifact]:
    """Artifacts visible to an agent, sorted by name.

    - ``agent_id=None`` returns every active artifact in the tenant.
    - ``scope`` is an allowlist intersect (artifact ids) for per-call
      narrowing; it can't grant artifacts the agent isn't already entitled
      to via the ``agent_artifacts`` junction.
    """
    async with db.async_session_factory() as session:
        if agent_id:
            sql = (
                "SELECT a.id, a.name, a.description, a.label, a.icon, a.body, "
                "a.default_status, a.in_progress_status, a.actions, a.requires_review, "
                "a.review_resolves_on, a.supports_streaming, a.display_mode, a.summarizer_name "
                "FROM artifacts a "
                "JOIN agent_artifacts j ON a.id = j.artifact_id "
                "WHERE j.agent_id = :agent_id AND j.is_active = true AND a.is_active = true "
                "ORDER BY a.name"
            )
            result = await session.execute(sa_text(sql), {"agent_id": agent_id})
        else:
            result = await session.execute(sa_text(f"{_SELECT} WHERE is_active = true ORDER BY name"))
        rows = result.all()

    catalog = [_row_to_artifact(r) for r in rows]
    if scope is not None:
        allowed = set(scope)
        catalog = [a for a in catalog if a.id in allowed]
    return catalog


async def get_artifact(db, id_or_name: str) -> Artifact | None:
    """Look up an artifact by id (UUID) or name."""
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text(f"{_SELECT} WHERE (name = :v OR id::text = :v) AND is_active = true LIMIT 1"),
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
    artifact can transition through multiple states in sequence — e.g. a
    scheduled task can be both ``scheduled`` and later ``deleted``; declaring
    ``deleted`` last makes deletion mask the prior scheduling. Authors must
    order the ``actions`` dict so the most-terminal / highest-priority label
    comes last.
    """
    for action_name in reversed(list(spec.actions)):
        if state.get(action_name):
            return action_name
    return spec.default_status
