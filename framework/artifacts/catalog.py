"""
Artifact catalog — DB-backed.

Artifact metadata lives in the ``artifacts`` table; the per-conversation
runtime instances live in ``artifact_instances``. Each artifact carries a
``summarizer_name`` referencing a function in
``framework.artifacts.summarizers``.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
import time
from typing import Any

from sqlalchemy import text as sa_text

from framework.logging.enhanced_logger import get_logger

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


# Per-``(tenant_id, agent_id)`` cache of one agent's artifact catalog.
#
# ``Agent._resolve_allowed_artifact_types`` reads this during prompt assembly on
# every agent turn. Each tenant owns an independent SQLAlchemy engine sized
# ``pool_size=5, max_overflow=0`` (see the connection-math comment in
# ``framework/database/connection.py``), so a per-turn read queues on five slots
# shared with everything else the request does. Selecting fewer columns shrank
# the payload; caching removes the round trip.
#
# The key carries the tenant because the tenant IS the database: two tenants can
# hold the same ``agent_id`` and mean different agents. It carries the agent
# because entitlement comes from the ``agent_artifacts`` junction.
#
# The stored value is the UNSCOPED ``(artifact_id, name)`` pair set. The
# per-request ``scope`` allowlist is an artifact-id intersection applied to that
# small in-memory set after the read — never part of the key, which would both
# multiply entries per scope combination and let one request's narrowing answer
# another request's turn. Pairs are kept (rather than bare names) because
# ``scope`` selects by id while the caller needs names.
#
# This is deliberately NOT merged with the tenant artifact-type cache in
# ``framework.streaming.artifact_parsers``. That one answers "which XML tags may
# appear in this tenant's stream": tenant-wide, keyed by name, ignoring both the
# ``available`` flag and the ``agent_artifacts`` junction. Neither set derives
# from the other, so they stay separate caches — but every writer busts both.
#
# AgentFlow runs multiple replicas, so a process-local dict alone would let a
# write served by replica A sit unseen in replicas B..N until their entries
# expired. Each entry therefore carries the tenant's Redis invalidation
# generation, and a write bumps that counter: every replica drops the tenant on
# its next read. Same mechanism as ``framework/prompts/block_registry.py``
# (``_DISTRIBUTED_*_INVALIDATION_PREFIX``), one marker read per lookup.
MAX_AGENT_ARTIFACT_NAME_CACHE_ENTRIES = 2048

# Backstop only, for staleness the generation marker cannot reach: a write made
# while Redis was down, or a migration run out of process. Short because
# staleness here is user-visible — a user creates an artifact type and the agent
# will not author it until the entry clears.
AGENT_ARTIFACT_NAMES_TTL_SECONDS = 30.0

_DISTRIBUTED_INVALIDATION_PREFIX = "agentflow:agent_artifact_names:tenant:"

# The marker must outlive any local entry by a wide margin; if it does expire,
# every replica reads generation "0" and re-reads once, which is self-healing.
_DISTRIBUTED_INVALIDATION_TTL_SECONDS = 3600

# ``(artifacts, stored_at, generation)``. ``generation`` is the Redis marker
# observed when the entry was written, or ``None`` when the marker could not be
# read at that moment.
_agent_artifact_names_cache: OrderedDict[tuple[str, str], tuple[frozenset[tuple[str, str]], float, str | None]] = (
    OrderedDict()
)


async def _tenant_generation(tenant_id: str) -> str | None:
    """The tenant's current cross-replica invalidation counter.

    ``None`` means the marker could not be read — Redis is not configured, or
    the lookup failed. The caller then skips the generation comparison and falls
    back to the local TTL. That is the deliberate degradation: a Redis outage
    must neither fail the agent turn nor disable the cache, so it costs bounded
    staleness instead. ``framework/prompts/block_registry.py`` degrades the same
    way for the same reason.
    """
    try:
        from framework.utils.redis_pool import get_shared_redis

        redis = await get_shared_redis()
        if redis is None:
            return None
        value = await redis.get(f"{_DISTRIBUTED_INVALIDATION_PREFIX}{tenant_id}")
    except Exception as exc:  # noqa: BLE001 - the local TTL still bounds staleness
        logger.debug(f"Agent artifact name cache generation lookup failed for tenant {tenant_id!r}: {exc}")
        return None
    if value is None:
        return "0"
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


def _bump_tenant_generation(tenant_id: str) -> None:
    """Tell every other replica that its entries for this tenant are stale.

    Fire-and-forget: the local drop has already happened and the database write
    has already committed, so the response must not wait on Redis or fail with
    it. A bump lost to an outage degrades to the local TTL.
    """

    async def _bump() -> None:
        try:
            from framework.utils.redis_pool import get_shared_redis

            redis = await get_shared_redis()
            if redis is None:
                return
            key = f"{_DISTRIBUTED_INVALIDATION_PREFIX}{tenant_id}"
            if await redis.incr(key) == 1:
                await redis.expire(key, _DISTRIBUTED_INVALIDATION_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001 - local eviction already happened
            logger.debug(f"Agent artifact name cache invalidation failed for tenant {tenant_id!r}: {exc}")

    coro = _bump()
    try:
        from framework.utils.async_tasks import fire_and_forget

        fire_and_forget(coro, description="agent artifact name cache invalidation")
    except RuntimeError:
        coro.close()
        logger.debug("No running loop for distributed agent artifact name cache invalidation")


def _drop_tenant_entries(tenant_id: str) -> None:
    for key in [key for key in _agent_artifact_names_cache if key[0] == tenant_id]:
        del _agent_artifact_names_cache[key]


def _read_cached_agent_artifacts(key: tuple[str, str], generation: str | None) -> frozenset[tuple[str, str]] | None:
    """Return a live entry, or ``None`` when absent, expired, or superseded.

    An agent with no assigned artifacts caches as an empty ``frozenset``, which
    is a real answer — hence the ``is None`` miss test rather than a truthiness
    one. ``frozenset`` is immutable, so handing the stored object back cannot
    let one caller mutate another's entry.

    A ``generation`` that no longer matches means another replica committed a
    write. The marker is tenant-wide, so the whole tenant is dropped rather than
    just this agent. A ``None`` generation means the marker was unreadable and
    the comparison is skipped.
    """
    entry = _agent_artifact_names_cache.get(key)
    if entry is None:
        return None
    artifacts, stored_at, stored_generation = entry
    if time.monotonic() - stored_at > AGENT_ARTIFACT_NAMES_TTL_SECONDS:
        del _agent_artifact_names_cache[key]
        return None
    if generation is not None and stored_generation != generation:
        _drop_tenant_entries(key[0])
        return None
    _agent_artifact_names_cache.move_to_end(key)
    return artifacts


def _store_agent_artifacts(
    key: tuple[str, str],
    artifacts: frozenset[tuple[str, str]],
    generation: str | None,
) -> None:
    """Insert/refresh an LRU entry, evicting the oldest past capacity."""
    if key in _agent_artifact_names_cache:
        _agent_artifact_names_cache.move_to_end(key)
    _agent_artifact_names_cache[key] = (artifacts, time.monotonic(), generation)
    while len(_agent_artifact_names_cache) > MAX_AGENT_ARTIFACT_NAME_CACHE_ENTRIES:
        _agent_artifact_names_cache.popitem(last=False)


def invalidate_agent_artifact_names(tenant_id: str | None) -> None:
    """Drop every cached agent entry for one tenant, on this replica and the rest.

    Call after any committed write to ``artifacts`` or ``agent_artifacts``.
    Tenant granularity rather than per-agent: an ``artifacts`` row change (name,
    ``available``, soft delete) moves every agent in the tenant at once, and a
    writer that knows only the tenant can never pick the wrong agent to clear.
    Re-reading a handful of agents once after a catalog edit costs nothing next
    to serving a stale one.

    A falsy ``tenant_id`` is a no-op: nothing was cached under one.
    """
    if not tenant_id:
        return
    _drop_tenant_entries(tenant_id)
    _bump_tenant_generation(tenant_id)


def clear_agent_artifact_names_cache() -> None:
    """Drop this replica's entries for every tenant.

    Process-local only — no marker bump, because this exists for tests and
    process-wide catalog reloads, neither of which is a tenant data change other
    replicas need to hear about.
    """
    _agent_artifact_names_cache.clear()


async def _read_agent_artifacts(db, agent_id: str) -> frozenset[tuple[str, str]]:
    """``(artifact_id, name)`` for every available artifact assigned to an agent.

    Only the two columns the caller uses are selected. Going through
    ``list_artifacts`` would fetch the whole catalog row per artifact —
    ``body``, ``render_spec`` and ``example_content`` included — and hold a
    tenant connection for the transfer.
    """
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                "SELECT a.id::text, a.name "
                "FROM artifacts a "
                "JOIN agent_artifacts j ON a.id = j.artifact_id "
                "WHERE j.agent_id = :agent_id AND j.is_active = true AND a.is_active = true "
                "AND a.available = true"
            ),
            {"agent_id": agent_id},
        )
        return frozenset((row[0], row[1]) for row in result.all())


async def list_artifact_names(
    *,
    db,
    tenant_id: str | None,
    agent_id: str,
    scope: list[str] | None = None,
) -> frozenset[str]:
    """Names of available artifacts assigned to an agent, cached per tenant+agent.

    This is the narrow hot-path API for callers that only need artifact
    identifiers and names. It must not hydrate full artifact records such as
    bodies, render specs, or examples; use ``list_artifacts`` when that
    metadata is required.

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
    not already entitled to through ``agent_artifacts``. An empty ``scope``
    therefore allows nothing, while ``None`` means unscoped.

    ``tenant_id`` is the cache key's tenant half. When it is falsy the read runs
    uncached rather than sharing an entry across tenants — no key can be built
    that is safe to share. A failing read raises and caches nothing, so the next
    call retries against the database instead of inheriting a poisoned answer.

    A hit costs one Redis marker read instead of one tenant-database query. That
    is the trade being made: the Redis pool is shared and generous, the tenant
    Postgres pool is five slots and is what the request contends on.
    """
    if not tenant_id:
        return _scoped_names(await _read_agent_artifacts(db, agent_id), scope)

    key = (tenant_id, agent_id)
    generation = await _tenant_generation(tenant_id)
    artifacts = _read_cached_agent_artifacts(key, generation)
    if artifacts is None:
        artifacts = await _read_agent_artifacts(db, agent_id)
        _store_agent_artifacts(key, artifacts, generation)
    return _scoped_names(artifacts, scope)


def _scoped_names(artifacts: frozenset[tuple[str, str]], scope: list[str] | None) -> frozenset[str]:
    """Names from ``(artifact_id, name)`` pairs, intersected with an id allowlist."""
    if scope is None:
        return frozenset(name for _artifact_id, name in artifacts)
    allowed = set(scope)
    return frozenset(name for artifact_id, name in artifacts if artifact_id in allowed)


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
