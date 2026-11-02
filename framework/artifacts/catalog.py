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
from framework.utils.local_ttl_cache import MISSING, TtlLruCache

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
) -> list[Artifact]:
    """Artifacts visible to an agent, sorted by name.

    ``include_body=False`` omits the teaching prompt for metadata-only callers.
    Other render fields remain available. Full bodies are loaded by default.

    Use this full-record API when callers need artifact content or metadata.
    Callers that only need available artifact identifiers and names should use
    ``list_artifact_names`` instead; that narrow API avoids hydrating bodies,
    render specs, and examples.

    - ``agent_id=None`` returns every available, active artifact in the tenant.
    - ``scope`` is an allowlist intersect (artifact ids) for per-call
      narrowing; it can't grant artifacts the agent isn't already entitled
      to via the ``agent_artifacts`` junction.
    """
    if agent_id is not None and include_archived:
        raise ValueError("archived artifacts are only valid without agent_id")
    async with session_scope(db, session) as scoped_session:
        if agent_id:
            availability_filter = "" if include_unavailable else "AND a.available = true"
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
                f"{availability_filter} "
                "ORDER BY a.name"
            )
            result = await scoped_session.execute(sa_text(sql), {"agent_id": agent_id})
        else:
            availability_filter = "" if include_unavailable else "AND available = true"
            active_filter = "true" if include_archived else "is_active = true"
            projection = _SELECT if include_body else _SELECT.replace("icon, body,", "icon, '' AS body,")
            result = await scoped_session.execute(
                sa_text(f"{projection} WHERE {active_filter} {availability_filter} ORDER BY name")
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


# Per-``(tenant_id, agent_id)`` cache of one agent's artifact catalog.
#
# ``resolve_runtime_artifact_types`` reads this during run preparation on
# every agent turn. Each tenant owns an independent SQLAlchemy engine whose held
# floor is ``pool_size`` (default 5) with burst capacity in ``max_overflow``
# (default 10) — see the connection-math comment in
# ``framework/database/connection.py`` — so a per-turn read competes for those
# slots with everything else the request does, and opening overflow to win one
# still costs a fresh connection. Selecting fewer columns shrank the payload;
# caching removes the round trip.
#
# The key carries the tenant because the tenant IS the database: two tenants can
# hold the same ``agent_id`` and mean different agents. It carries the agent
# because entitlement comes from the ``agent_artifacts`` junction.
#
# The stored value is the UNSCOPED ``(artifact_id, name)`` set. The
# per-request ``scope`` allowlist is an artifact-id intersection applied to that
# small in-memory set after the read — never part of the key, which would both
# multiply entries per scope combination and let one request's narrowing answer
# another request's turn. IDs support the per-call allowlist; owners are freshly
# resolved and checked against the current verified ancestry after every cache read.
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

# Value is ``(artifacts, generation)``. ``generation`` is the Redis marker
# observed when the entry was written, or ``None`` when the marker could not be
# read at that moment; TTL and LRU bookkeeping belong to the cache itself.
_agent_artifact_names_cache: TtlLruCache[tuple[str, str], tuple[frozenset[tuple[str, str]], str | None]] = TtlLruCache(
    max_entries=MAX_AGENT_ARTIFACT_NAME_CACHE_ENTRIES,
    ttl_seconds=AGENT_ARTIFACT_NAMES_TTL_SECONDS,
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
    _agent_artifact_names_cache.delete_where(lambda key: key[0] == tenant_id)


def _read_cached_agent_artifacts(key: tuple[str, str], generation: str | None) -> frozenset[tuple[str, str]] | None:
    """Return a live entry, or ``None`` when absent, expired, or superseded.

    An agent with no assigned artifacts caches as an empty ``frozenset``, which
    is a real answer — hence the ``MISSING`` sentinel test rather than a
    truthiness one. ``frozenset`` is immutable, so handing the stored object
    back cannot let one caller mutate another's entry.

    A ``generation`` that no longer matches means another replica committed a
    write. The marker is tenant-wide, so the whole tenant is dropped rather than
    just this agent. A ``None`` generation means the marker was unreadable and
    the comparison is skipped.
    """
    entry = _agent_artifact_names_cache.get(key)
    if entry is MISSING:
        return None
    artifacts, stored_generation = entry
    if generation is not None and stored_generation != generation:
        _drop_tenant_entries(key[0])
        return None
    return artifacts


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
    """IDs and names of available artifacts assigned to an agent.

    Only the two small metadata columns are selected; ownership is resolved freshly.
    Going through ``list_artifacts`` would fetch the whole catalog row per artifact —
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

    A hit reads one Redis marker and one bounded tenant ownership query. Names
    remain cached, but freshly classified owners and changed legacy receipts
    must take effect across processes immediately after their transaction commits.
    """
    if not tenant_id:
        return await _fresh_scoped_names(db, await _read_agent_artifacts(db, agent_id), scope)

    key = (tenant_id, agent_id)
    generation = await _tenant_generation(tenant_id)
    artifacts = _read_cached_agent_artifacts(key, generation)
    if artifacts is None:
        artifacts = await _read_agent_artifacts(db, agent_id)
        _agent_artifact_names_cache.set(key, (artifacts, generation))
    return await _fresh_scoped_names(db, artifacts, scope)


async def resolve_runtime_artifact_types(*, agent_id: str | None, scope: list[str] | None) -> frozenset[str]:
    """Artifact type names an agent may produce or be taught about in this run.

    The single answer to "is this artifact available to this run": the agent's
    available ``agent_artifacts`` assignments, intersected with the request's
    artifact-id ``scope`` and the signed runtime policy. Skills declaring
    ``required_artifacts``, tools declaring ``required_artifacts`` and the
    artifact parser's allow-list are all gated on this set. An agent without a
    database id has no assignments and therefore no artifacts.
    """
    if not agent_id:
        return frozenset()
    from framework.context.tool_context import get_auth_principal
    from framework.database.connection import get_current_tenant, get_database
    from framework.execution.scoped_runtime import runtime_resource_is_enabled

    names = await list_artifact_names(
        db=await get_database(),
        tenant_id=get_current_tenant(),
        agent_id=agent_id,
        scope=scope,
    )
    principal = get_auth_principal()
    return frozenset(
        name
        for name in names
        if runtime_resource_is_enabled(principal, resource_type="artifact_type", resource_name=name)
    )


async def _fresh_scoped_names(db, artifacts: frozenset[tuple[str, str]], scope: list[str] | None) -> frozenset[str]:
    """Cached names never establish ownership: resolve it freshly on every hit."""
    async with db.async_session_factory() as session:
        owners = await catalog_owners(session, "artifact_type", [row[0] for row in artifacts])
    allowed = set(scope) if scope is not None else None
    return frozenset(
        name
        for artifact_id, name in artifacts
        if artifact_id in owners
        and (allowed is None or artifact_id in allowed)
        and can_read_catalog_owner(owners[artifact_id])
    )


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
