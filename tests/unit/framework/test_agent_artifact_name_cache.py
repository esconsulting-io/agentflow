"""The per-(tenant, agent) artifact-name cache and its invalidation.

``Agent._resolve_allowed_artifact_types`` decides which artifact types the model
is told it may hand-author. Serving a wrong answer from this cache is not a
performance bug: a leaked entry tells an agent it may author another tenant's or
another agent's artifact type, and a missed invalidation tells a user that the
type they just created or switched off is still (or not yet) available.
"""

from __future__ import annotations

from typing import Any

import pytest

from framework.artifacts import catalog
from framework.artifacts.catalog import (
    clear_agent_artifact_names_cache,
    invalidate_agent_artifact_names,
    list_artifact_names,
)
from framework.utils import local_ttl_cache
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.local_ttl_cache import TtlLruCache

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


class _RecordingDb:
    """Fake tenant database that records every read and can be made to fail."""

    def __init__(self, rows_by_agent: dict[str, list[tuple[str, str]]]) -> None:
        self.rows_by_agent = rows_by_agent
        self.owners: dict[str, dict[str, str]] = {}
        self.metadata_reads: list[str] = []
        self.ownership_reads: list[list[str]] = []
        self.catalog_ids = {id for rows in rows_by_agent.values() for id, _name in rows}
        self.failure: Exception | None = None

    def async_session_factory(self) -> _RecordingSession:
        return _RecordingSession(self)


class _RecordingSession:
    def __init__(self, db: _RecordingDb) -> None:
        self._db = db

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, *_args) -> bool:
        return False

    async def execute(self, _statement, params: dict[str, Any]) -> _RecordingResult:
        if self._db.failure is not None:
            raise self._db.failure
        if "ids" in params:
            self._db.ownership_reads.append(params["ids"])
            return _OwnershipResult(self._db, params["ids"])
        agent_id = params["agent_id"]
        self._db.catalog_ids.update(id for id, _name in self._db.rows_by_agent.get(agent_id, []))
        self._db.metadata_reads.append(agent_id)
        return _RecordingResult(self._db.rows_by_agent.get(agent_id, []), self._db.owners)


class _OwnershipResult:
    def __init__(self, db, ids):
        self.db, self.ids = db, ids

    def mappings(self):
        return self

    def all(self):
        return [
            {"id": id, "owner_scope": self.db.owners.get(id), "receipts": []}
            for id in self.ids
            if id in self.db.catalog_ids
        ]


class _RecordingResult:
    def __init__(self, rows: list[tuple[str, str]], owners: dict[str, dict[str, str]]) -> None:
        self._rows = rows
        self._owners = owners

    def all(self) -> list[tuple[str, str]]:
        return self._rows


@pytest.fixture
def db() -> _RecordingDb:
    return _RecordingDb(
        {
            "agent-1": [("id-report", "report"), ("id-magazine", "magazine")],
            "agent-2": [("id-draft-task", "draft_task")],
        }
    )


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_agent_artifact_names_cache()
    yield
    clear_agent_artifact_names_cache()


@pytest.mark.asyncio
async def test_repeat_turns_cache_metadata_but_refresh_ownership(db: _RecordingDb) -> None:
    """Metadata is cached; privacy ownership is freshly resolved each turn."""
    first = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    second = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")

    assert first == second == frozenset({"report", "magazine"})
    assert db.metadata_reads == ["agent-1"]
    assert len(db.ownership_reads) == 2


@pytest.mark.asyncio
async def test_shared_metadata_cache_refreshes_owner_ceiling_across_scope_switches(db: _RecordingDb):
    from framework.context.tool_context import set_auth_principal
    from tests.fixtures.principals import authenticated_principal_fixture

    owner = {"provider": "external", "scope_type": "hq", "scope_id": "owned"}
    db.owners["id-report"] = owner
    root = {"provider": "external", "scopeType": "product", "scopeId": "product"}
    local = {"provider": "external", "scopeType": "hq", "scopeId": "owned"}
    sibling = {"provider": "external", "scopeType": "hq", "scopeId": "sibling"}
    child = {"provider": "external", "scopeType": "account", "scopeId": "child"}
    for path, expected in [
        ((root, local), {"report", "magazine"}),
        ((root, sibling), {"magazine"}),
        ((root, local, child), {"report", "magazine"}),
        ((), {"magazine"}),
        ((root, local), {"report", "magazine"}),
    ]:
        set_auth_principal(
            authenticated_principal_fixture(
                user_id="catalog-reader", tenant_name="tenant-a", runtime_provider="external", runtime_scope_path=path
            )
        )
        assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset(expected)
    assert db.metadata_reads == ["agent-1"]

    db.owners["id-report"] = {"provider": "\t", "scope_type": "hq", "scope_id": "owned"}
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset({"magazine"})
    assert db.metadata_reads == ["agent-1"]
    clear_agent_artifact_names_cache()
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset({"magazine"})
    assert db.metadata_reads == ["agent-1", "agent-1"]
    db.owners["id-report"] = owner
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset(
        {"report", "magazine"}
    )
    assert db.metadata_reads == ["agent-1", "agent-1"]


@pytest.mark.asyncio
async def test_two_tenants_sharing_an_agent_id_never_share_an_entry(db: _RecordingDb) -> None:
    """Tenant databases are independent, so ``agent-1`` is a different agent in each.

    Without the tenant in the key, tenant B is told it may author whatever
    tenant A's agent had assigned.
    """
    db.rows_by_agent["agent-1"] = [("id-report", "report")]
    tenant_a = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")

    db.rows_by_agent["agent-1"] = [("id-secret", "tenant_b_only_type")]
    tenant_b = await list_artifact_names(db=db, tenant_id="tenant-b", agent_id="agent-1")

    assert tenant_a == frozenset({"report"})
    assert tenant_b == frozenset({"tenant_b_only_type"})
    assert db.metadata_reads == ["agent-1", "agent-1"]


@pytest.mark.asyncio
async def test_two_agents_in_one_tenant_never_share_an_entry(db: _RecordingDb) -> None:
    """Entitlement is per-agent via ``agent_artifacts``; a tenant-only key leaks it."""
    agent_1 = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    agent_2 = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-2")

    assert agent_1 == frozenset({"report", "magazine"})
    assert agent_2 == frozenset({"draft_task"})


@pytest.mark.asyncio
async def test_two_turns_with_different_scopes_share_one_read_and_differ(db: _RecordingDb) -> None:
    """``scope`` is applied after the cache read, never before it and never in the key.

    Caching the scoped result — or keying on the scope — makes one turn's
    per-request narrowing the answer for the next turn, which is how an agent
    silently loses artifact types mid-conversation.
    """
    narrow = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1", scope=["id-report"])
    wide = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    other = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1", scope=["id-magazine"])

    assert narrow == frozenset({"report"})
    assert wide == frozenset({"report", "magazine"})
    assert other == frozenset({"magazine"})
    assert db.metadata_reads == ["agent-1"]


@pytest.mark.asyncio
async def test_a_scoped_turn_cannot_narrow_the_entry_every_later_turn_reads(db: _RecordingDb) -> None:
    """Handing the stored set out by reference lets one caller rewrite it.

    An implementation that filtered the cached object in place (or returned it
    for the caller to keep) would leave the narrowed set behind.
    """
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1", scope=["id-report"])

    stored, _generation = catalog._agent_artifact_names_cache.get(("tenant-a", "agent-1"))
    assert stored == frozenset({("id-report", "report"), ("id-magazine", "magazine")})

    later = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    assert later == frozenset({"report", "magazine"})
    assert isinstance(later, frozenset)


class _Clock:
    """Controllable stand-in for ``time.monotonic`` — no real waiting."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    controlled = _Clock()
    monkeypatch.setattr(local_ttl_cache, "time", type("_T", (), {"monotonic": staticmethod(controlled)}))
    return controlled


@pytest.mark.asyncio
async def test_the_entry_expires_so_an_unheard_write_cannot_stick(db: _RecordingDb, clock: _Clock) -> None:
    """The backstop for writes the Redis marker never carried.

    A write committed while Redis was unreachable, or a migration run out of
    process, bumps nothing. The TTL is the only thing that clears those.
    """
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset(
        {"report", "magazine"}
    )

    clock.now = catalog.AGENT_ARTIFACT_NAMES_TTL_SECONDS + 0.001
    db.rows_by_agent["agent-1"] = [("id-report", "report")]

    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset({"report"})
    assert db.metadata_reads == ["agent-1", "agent-1"]


@pytest.mark.asyncio
async def test_a_fresh_entry_survives_right_up_to_the_ttl(db: _RecordingDb, clock: _Clock) -> None:
    """The window is half-open: live below the TTL, gone at it.

    ``TtlLruCache`` expires on ``>= expires_at``, so the entry is dead exactly
    at the boundary — see ``test_local_ttl_cache.py``. What must not happen is
    a fresh entry being discarded early.
    """
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")

    clock.now = catalog.AGENT_ARTIFACT_NAMES_TTL_SECONDS - 0.001
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")

    assert db.metadata_reads == ["agent-1"]


@pytest.mark.asyncio
async def test_a_failed_read_raises_and_caches_nothing(db: _RecordingDb) -> None:
    """A swallowed failure cached as an empty set silently disarms the agent."""
    db.failure = RuntimeError("tenant pool exhausted")
    with pytest.raises(RuntimeError):
        await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")

    assert len(catalog._agent_artifact_names_cache) == 0

    db.failure = None
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset(
        {"report", "magazine"}
    )


@pytest.mark.asyncio
async def test_an_agent_with_no_assignments_caches_its_empty_answer(db: _RecordingDb) -> None:
    """Empty is a real answer, unlike a failure — it must not re-query forever."""
    db.rows_by_agent["agent-3"] = []

    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-3") == frozenset()
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-3") == frozenset()
    assert db.metadata_reads == ["agent-3"]


@pytest.mark.asyncio
async def test_a_missing_tenant_falls_through_to_an_uncached_read(db: _RecordingDb) -> None:
    """No tenant means no key that is safe to share, so nothing is stored."""
    assert await list_artifact_names(db=db, tenant_id=None, agent_id="agent-1") == frozenset({"report", "magazine"})
    assert await list_artifact_names(db=db, tenant_id="", agent_id="agent-1") == frozenset({"report", "magazine"})

    assert db.metadata_reads == ["agent-1", "agent-1"]
    assert len(catalog._agent_artifact_names_cache) == 0


@pytest.mark.asyncio
async def test_invalidating_one_tenant_leaves_every_other_tenant_warm(db: _RecordingDb) -> None:
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-2")
    await list_artifact_names(db=db, tenant_id="tenant-b", agent_id="agent-1")
    db.metadata_reads.clear()

    invalidate_agent_artifact_names("tenant-a")

    await list_artifact_names(db=db, tenant_id="tenant-b", agent_id="agent-1")
    assert db.metadata_reads == []

    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-2")
    assert db.metadata_reads == ["agent-1", "agent-2"]


@pytest.mark.asyncio
async def test_invalidating_a_tenant_clears_every_agent_in_it(db: _RecordingDb) -> None:
    """A renamed, deleted or unavailable artifact type moves every agent at once."""
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-2")
    db.metadata_reads.clear()

    invalidate_agent_artifact_names("tenant-a")
    db.rows_by_agent["agent-1"] = []
    db.rows_by_agent["agent-2"] = []

    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset()
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-2") == frozenset()


@pytest.mark.asyncio
async def test_the_cache_is_bounded_and_evicts_the_least_recently_used(db: _RecordingDb, monkeypatch) -> None:
    """Unbounded growth would keep every agent of every tenant resident forever."""
    monkeypatch.setattr(
        catalog,
        "_agent_artifact_names_cache",
        TtlLruCache(max_entries=2, ttl_seconds=catalog.AGENT_ARTIFACT_NAMES_TTL_SECONDS),
    )

    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-2")
    # Re-reading agent-1 makes agent-2 the least recently used.
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    await list_artifact_names(db=db, tenant_id="tenant-b", agent_id="agent-1")

    assert set(catalog._agent_artifact_names_cache) == {("tenant-a", "agent-1"), ("tenant-b", "agent-1")}


# --- multi-replica behaviour --------------------------------------------------
#
# AgentFlow runs several replicas, each with its own process-local dict. A write
# served by one replica must reach the others, and the only shared thing between
# them is Redis. The tests below model two replicas as two cache dicts over one
# fake Redis and switch which dict the module is using.


class _FakeRedis:
    """Minimal async Redis stand-in supporting the marker's GET/INCR/EXPIRE."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.expires: dict[str, int] = {}
        self.down = False

    async def get(self, key: str) -> str | None:
        if self.down:
            raise ConnectionError("redis unavailable")
        return self.store.get(key)

    async def incr(self, key: str) -> int:
        if self.down:
            raise ConnectionError("redis unavailable")
        self.store[key] = str(int(self.store.get(key, "0")) + 1)
        return int(self.store[key])

    async def expire(self, key: str, ttl: int) -> None:
        self.expires[key] = ttl


@pytest.fixture
def redis(monkeypatch) -> _FakeRedis:
    shared = _FakeRedis()

    async def _get_shared_redis():
        return shared

    monkeypatch.setattr("framework.utils.redis_pool.get_shared_redis", _get_shared_redis)
    return shared


class _Replicas:
    """Two process-local caches; ``use()`` picks which one the module reads."""

    def __init__(self, monkeypatch) -> None:
        self._monkeypatch = monkeypatch
        self.a: TtlLruCache = TtlLruCache(max_entries=8, ttl_seconds=catalog.AGENT_ARTIFACT_NAMES_TTL_SECONDS)
        self.b: TtlLruCache = TtlLruCache(max_entries=8, ttl_seconds=catalog.AGENT_ARTIFACT_NAMES_TTL_SECONDS)

    def use(self, replica: TtlLruCache) -> None:
        self._monkeypatch.setattr(catalog, "_agent_artifact_names_cache", replica)


@pytest.fixture
def replicas(monkeypatch) -> _Replicas:
    return _Replicas(monkeypatch)


async def _settle_marker_bump() -> None:
    """The bump is fire-and-forget; wait for it like the shutdown lifespan does."""
    await drain_background_tasks(timeout=5.0)


@pytest.mark.asyncio
async def test_a_write_on_one_replica_invalidates_every_other_replica(
    db: _RecordingDb, redis: _FakeRedis, replicas: _Replicas
) -> None:
    """The bug this exists to prevent.

    A user unassigns an artifact type through replica A. Replica B handles the
    next turn. Without a shared marker, B keeps telling the model it may author
    the removed type for the rest of the TTL.
    """
    replicas.use(replicas.b)
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset(
        {"report", "magazine"}
    )

    replicas.use(replicas.a)
    invalidate_agent_artifact_names("tenant-a")
    await _settle_marker_bump()

    db.rows_by_agent["agent-1"] = [("id-report", "report")]

    replicas.use(replicas.b)
    # B still physically holds its entry — nothing local told it otherwise.
    assert ("tenant-a", "agent-1") in replicas.b
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset({"report"})


@pytest.mark.asyncio
async def test_a_write_to_one_tenant_leaves_other_tenants_warm_on_every_replica(
    db: _RecordingDb, redis: _FakeRedis, replicas: _Replicas
) -> None:
    """The marker is per tenant, so it must not stampede unrelated tenants."""
    replicas.use(replicas.b)
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    await list_artifact_names(db=db, tenant_id="tenant-b", agent_id="agent-1")

    replicas.use(replicas.a)
    invalidate_agent_artifact_names("tenant-a")
    await _settle_marker_bump()

    replicas.use(replicas.b)
    db.metadata_reads.clear()
    await list_artifact_names(db=db, tenant_id="tenant-b", agent_id="agent-1")
    assert db.metadata_reads == []

    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    assert db.metadata_reads == ["agent-1"]


@pytest.mark.asyncio
async def test_a_superseded_generation_drops_the_whole_tenant_not_just_one_agent(
    db: _RecordingDb, redis: _FakeRedis, replicas: _Replicas
) -> None:
    """The marker is tenant-wide, so a mismatch means every agent is suspect."""
    replicas.use(replicas.b)
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-2")

    replicas.use(replicas.a)
    invalidate_agent_artifact_names("tenant-a")
    await _settle_marker_bump()

    replicas.use(replicas.b)
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")

    assert ("tenant-a", "agent-2") not in replicas.b


@pytest.mark.asyncio
async def test_redis_being_down_neither_fails_the_turn_nor_disables_the_cache(
    db: _RecordingDb, redis: _FakeRedis
) -> None:
    """Documented degradation: an unreadable marker falls back to the local TTL.

    Failing the turn would take agent execution down with Redis; refusing to
    cache would put the per-turn query back on the five-slot tenant pool at
    exactly the moment infrastructure is already unhealthy.
    """
    redis.down = True

    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset(
        {"report", "magazine"}
    )
    assert await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1") == frozenset(
        {"report", "magazine"}
    )
    assert db.metadata_reads == ["agent-1"]


@pytest.mark.asyncio
async def test_a_write_still_clears_the_local_replica_when_redis_is_down(db: _RecordingDb, redis: _FakeRedis) -> None:
    """The local drop must not be conditional on the marker bump succeeding."""
    await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-1")
    redis.down = True

    invalidate_agent_artifact_names("tenant-a")
    await _settle_marker_bump()

    assert ("tenant-a", "agent-1") not in catalog._agent_artifact_names_cache


@pytest.mark.asyncio
async def test_the_marker_gets_an_expiry_so_it_cannot_leak_keys_per_tenant(db: _RecordingDb, redis: _FakeRedis) -> None:
    """A marker created without a TTL would sit in Redis forever, per tenant."""
    invalidate_agent_artifact_names("tenant-a")
    await _settle_marker_bump()

    key = f"{catalog._DISTRIBUTED_INVALIDATION_PREFIX}tenant-a"
    assert redis.store[key] == "1"
    assert redis.expires[key] == catalog._DISTRIBUTED_INVALIDATION_TTL_SECONDS
