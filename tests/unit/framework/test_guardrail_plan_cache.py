"""Cache behaviour for the per-agent guardrail rows behind an execution plan.

The sentinel throughout is ``db.calls`` — the number of
``list_active_agent_guardrails`` round trips. Every test here is about
whether a given second resolve is allowed to reuse the first one's rows.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.database.connection import set_current_tenant
from framework.guardrails import execution, plan_cache
from framework.guardrails.plan_cache import (
    clear_agent_guardrail_cache,
    invalidate_agent_guardrail_cache,
)
from framework.utils import local_ttl_cache
from framework.utils.local_ttl_cache import TtlLruCache

pytestmark = pytest.mark.unit


class _CountingGuardrailDB:
    """Records how many times the guardrail rows were actually fetched."""

    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.calls = 0

    async def list_active_agent_guardrails(self, agent_id: str) -> list[dict[str, object]]:
        self.calls += 1
        return [dict(row) for row in self.rows]


def _row(slug: str = "maximum_response_length", *, cadence: str = "every_turn") -> dict[str, object]:
    return {
        "slug": slug,
        "stage": "response",
        "execution_mode": "blocking",
        "evaluator_type": "deterministic",
        "cadence": cadence,
        "policy": None,
        "model": None,
        "config": {"max_characters": 100},
        "replacement_message": f"Blocked by {slug}.",
        "tenant_enabled": True,
    }


def _scoped_principal(*, slug: str, enabled: bool) -> SimpleNamespace:
    return SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=[{"scopeType": "hq", "scopeId": "hq-1"}],
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "resource_type": "guardrail",
                        "resource_id": slug,
                        "strategy": "enablement",
                        "binding_action": "add" if enabled else "remove",
                        "enabled": enabled,
                        "scope_type": "hq",
                        "scope_id": "hq-1",
                        "registered": True,
                    }
                ]
            }
        },
    )


@pytest.fixture
def guardrail_db(monkeypatch):
    db = _CountingGuardrailDB([_row()])

    async def _get_database() -> _CountingGuardrailDB:
        return db

    monkeypatch.setattr(execution, "get_database", _get_database)
    clear_agent_guardrail_cache()
    yield db
    clear_agent_guardrail_cache()


@pytest.fixture
def tenant():
    token = set_current_tenant("tenant-a")
    yield "tenant-a"
    set_current_tenant(None)
    del token


async def _resolve(agent_id: str = "agent-1", *, is_first_message: bool = False):
    """Resolve the agent's plan, then narrow it the way a real turn does."""
    plan = await execution.resolve_guardrail_execution_plan(agent_id)
    return plan.for_turn(is_first_message=is_first_message)


@pytest.mark.asyncio
async def test_second_resolve_for_the_same_agent_reuses_the_cached_rows(guardrail_db, tenant) -> None:
    first = await _resolve()
    second = await _resolve()

    assert guardrail_db.calls == 1
    assert [item.slug for item in first.response_blocking] == ["maximum_response_length"]
    assert [item.slug for item in second.response_blocking] == ["maximum_response_length"]


@pytest.mark.asyncio
async def test_invalidation_forces_the_next_resolve_back_to_the_database(guardrail_db, tenant) -> None:
    await _resolve()
    assert guardrail_db.calls == 1

    guardrail_db.rows = []
    invalidate_agent_guardrail_cache("tenant-a")

    plan = await _resolve()
    assert guardrail_db.calls == 2
    assert plan.response_blocking == ()


@pytest.mark.asyncio
async def test_a_second_tenant_never_reads_the_first_tenants_entry(guardrail_db) -> None:
    set_current_tenant("tenant-a")
    try:
        await _resolve()
    finally:
        set_current_tenant(None)
    assert guardrail_db.calls == 1

    guardrail_db.rows = []
    set_current_tenant("tenant-b")
    try:
        plan = await _resolve()
    finally:
        set_current_tenant(None)

    assert guardrail_db.calls == 2
    assert plan.response_blocking == ()


@pytest.mark.asyncio
async def test_no_tenant_in_context_bypasses_the_cache_entirely(guardrail_db) -> None:
    set_current_tenant(None)
    await _resolve()
    await _resolve()

    # No key exists that would be safe to share, so the read stays uncached.
    assert guardrail_db.calls == 2


@pytest.mark.asyncio
async def test_per_principal_scope_filtering_is_not_cached(guardrail_db, tenant, monkeypatch) -> None:
    """A cached plan would let one principal's scope decide another's.

    ``runtime_resource_decisions`` reads the caller's signed scope overlay, so
    two principals in one tenant are entitled to different plans for the same
    agent. Only the rows are cached; the scope filter reruns every call.
    """
    monkeypatch.setattr(
        execution,
        "get_auth_principal",
        lambda: _scoped_principal(slug="maximum_response_length", enabled=False),
    )
    removed = await _resolve()
    assert removed.response_blocking == ()

    monkeypatch.setattr(execution, "get_auth_principal", lambda: None)
    restored = await _resolve()

    assert guardrail_db.calls == 1, "the rows should have been served from cache"
    assert [item.slug for item in restored.response_blocking] == ["maximum_response_length"]


@pytest.mark.asyncio
async def test_the_scope_overlay_is_read_through_the_binding_execution_actually_calls(
    guardrail_db, tenant, monkeypatch
) -> None:
    """``execution`` imported ``get_auth_principal`` by value, so that is the
    only binding a test can steer.

    Patching ``framework.context.tool_context.get_auth_principal`` instead
    leaves ``execution``'s module-level reference pointing at the original
    function, and the scope overlay silently does not apply — a test written
    that way passes for the wrong reason.
    """
    from framework.context import tool_context

    monkeypatch.setattr(
        tool_context,
        "get_auth_principal",
        lambda: _scoped_principal(slug="maximum_response_length", enabled=False),
    )

    plan = await _resolve()

    assert [item.slug for item in plan.response_blocking] == ["maximum_response_length"]


@pytest.mark.asyncio
async def test_is_first_message_is_applied_after_the_cache(guardrail_db, tenant) -> None:
    guardrail_db.rows = [_row(cadence="first_message")]

    first_turn = await _resolve(is_first_message=True)
    later_turn = await _resolve(is_first_message=False)

    assert guardrail_db.calls == 1, "one entry must serve both turn shapes"
    assert [item.slug for item in first_turn.response_blocking] == ["maximum_response_length"]
    assert later_turn.response_blocking == ()


@pytest.mark.asyncio
async def test_a_resolved_config_is_read_only_so_it_cannot_corrupt_the_cached_rows(guardrail_db, tenant) -> None:
    """Rows are shared, not deep-copied, so the config must refuse writes.

    ``GuardrailRuntime.config`` is the cached row's own jsonb dict. Handing it
    out mutable would let one turn's edit reach every later turn in the tenant
    for the rest of the TTL. The cache freezes it instead of copying it.
    """
    first = await _resolve()

    with pytest.raises(TypeError):
        first.response_blocking[0].config["max_characters"] = 1  # type: ignore[index]

    second = await _resolve()

    assert guardrail_db.calls == 1
    assert second.response_blocking[0].config["max_characters"] == 100


@pytest.mark.asyncio
async def test_an_entry_expires_so_an_out_of_process_write_cannot_stick(guardrail_db, tenant, monkeypatch) -> None:
    """Invalidation only reaches in-process writers.

    A write committed on another replica, a migration, or the bootstrap catalog
    sweep busts nothing here. The TTL is the only thing that clears those, and
    it is what bounds the staleness window this module advertises.
    """
    now = 0.0
    monkeypatch.setattr(local_ttl_cache, "time", SimpleNamespace(monotonic=lambda: now))

    await _resolve()
    assert guardrail_db.calls == 1

    guardrail_db.rows = []
    now = plan_cache._CACHE_TTL_SECONDS - 0.001
    await _resolve()
    assert guardrail_db.calls == 1, "a fresh entry must not be discarded early"

    now = plan_cache._CACHE_TTL_SECONDS
    plan = await _resolve()

    assert guardrail_db.calls == 2
    assert plan.response_blocking == ()


@pytest.mark.asyncio
async def test_the_cache_is_bounded_and_evicts_the_least_recently_used(guardrail_db, tenant, monkeypatch) -> None:
    """Agent count per tenant is unbounded; the map must not be.

    Without the bound a tenant with thousands of agents grows this map for the
    life of the worker.
    """
    monkeypatch.setattr(
        plan_cache,
        "_cache",
        TtlLruCache(max_entries=2, ttl_seconds=plan_cache._CACHE_TTL_SECONDS),
    )

    await _resolve("agent-1")
    await _resolve("agent-2")
    # Re-reading agent-1 makes agent-2 the least recently used.
    await _resolve("agent-1")
    await _resolve("agent-3")
    assert guardrail_db.calls == 3

    assert list(plan_cache._cache) == [("tenant-a", "agent-1"), ("tenant-a", "agent-3")]

    await _resolve("agent-2")
    assert guardrail_db.calls == 4, "the evicted agent must go back to the database"


@pytest.mark.asyncio
async def test_invalidating_a_tenant_leaves_other_tenants_warm(guardrail_db) -> None:
    for tenant_name in ("tenant-a", "tenant-b"):
        set_current_tenant(tenant_name)
        try:
            await _resolve()
        finally:
            set_current_tenant(None)
    assert guardrail_db.calls == 2

    invalidate_agent_guardrail_cache("tenant-a")

    set_current_tenant("tenant-b")
    try:
        await _resolve()
    finally:
        set_current_tenant(None)
    assert guardrail_db.calls == 2, "tenant-b was not written to and must stay cached"


def test_invalidation_requires_a_tenant() -> None:
    """Defaulting to the ambient ContextVar is what the after-commit hook cannot do.

    The bust runs on the sync greenlet, where the tenant ContextVar is not
    guaranteed to still hold the tenant whose rows were written. Silently
    invalidating nothing (or the wrong tenant) is the failure this forbids.
    """
    with pytest.raises(ValueError, match="tenant must be a non-empty string"):
        invalidate_agent_guardrail_cache("")


# ---------------------------------------------------------------------------
# After-commit invalidation
# ---------------------------------------------------------------------------


class _FakeAsyncSession:
    """Only the ``sync_session`` attribute the after-commit hook reaches for."""

    def __init__(self, sync_session) -> None:
        self.sync_session = sync_session


@pytest.fixture
def sync_session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    session = Session(create_engine("sqlite://"))
    yield session
    session.close()


def _touch(session) -> None:
    """Emit a statement so SQLAlchemy autobegins a real transaction.

    This matters: a session that has issued nothing has no transaction to roll
    back, and ``Session.rollback()`` then emits no events at all. A rollback
    test that skips this asserts nothing.
    """
    from sqlalchemy import text

    session.execute(text("SELECT 1"))


def _write(session) -> None:
    """Arm the bust and emit a statement, the way every real writer does."""
    from framework.database._agent_catalog_mixin import _AgentCatalogMixin

    _AgentCatalogMixin._invalidate_guardrail_plan_cache_after_commit(_FakeAsyncSession(session))
    _touch(session)


def _seed_entry(tenant: str = "tenant-a", agent_id: str = "agent-1") -> tuple[str, str]:
    key = (tenant, agent_id)
    plan_cache._cache.set(key, [])
    return key


def test_session_scoped_writes_bust_the_cache_on_commit_not_before(tenant, sync_session) -> None:
    """A pre-commit bust would let a concurrent turn re-cache stale rows.

    Every ``agent_guardrails`` writer runs inside a transaction, so the bust
    has to wait for that transaction to commit.
    """
    key = _seed_entry()
    _write(sync_session)
    assert key in plan_cache._cache

    sync_session.commit()
    assert key not in plan_cache._cache


def test_a_turn_that_reads_before_the_commit_is_still_busted_by_it(tenant, sync_session) -> None:
    """The race a pre-commit bust loses.

    Writer opens a transaction and edits an assignment. A concurrent turn reads
    the *uncommitted-invisible* old rows and caches them. Only then does the
    writer commit. An implementation that busted at write time cleared an entry
    that no longer existed and left the concurrent turn's stale one to serve the
    whole TTL.
    """
    _write(sync_session)

    # The concurrent turn lands here — after the write, before the commit.
    key = _seed_entry()
    assert key in plan_cache._cache

    sync_session.commit()

    assert key not in plan_cache._cache


def test_a_rolled_back_write_leaves_the_cache_alone(tenant, sync_session) -> None:
    key = _seed_entry()
    _write(sync_session)
    sync_session.rollback()

    assert key in plan_cache._cache


def test_a_rollback_disarms_the_bust_instead_of_leaving_it_for_the_next_commit(tenant, sync_session) -> None:
    """The listener leak: a rolled-back write must not fire on a later transaction.

    Sessions are reused across statements. Leaving the one-shot listener armed
    after a rollback means the session's *next* commit — which may have touched
    no guardrail at all — busts a tenant nobody wrote to, while the write that
    armed it never happened.
    """
    _write(sync_session)
    sync_session.rollback()

    # A later, unrelated transaction on the same session, and a concurrent turn
    # that cached this tenant's rows in between.
    key = _seed_entry()
    _touch(sync_session)
    sync_session.commit()

    assert key in plan_cache._cache


def test_a_write_after_a_rollback_still_busts(tenant, sync_session) -> None:
    """Disarming must not also disable the session for good."""
    _write(sync_session)
    sync_session.rollback()

    key = _seed_entry()
    _write(sync_session)
    sync_session.commit()

    assert key not in plan_cache._cache


def test_repeated_registration_on_one_session_does_not_stack_listeners(tenant, sync_session) -> None:
    """The bulk replace calls the per-guardrail seeder in a loop."""
    key = _seed_entry()
    for _ in range(5):
        _write(sync_session)
    assert key in plan_cache._cache
    assert len(list(sync_session.dispatch.after_commit)) == 1

    sync_session.commit()
    assert key not in plan_cache._cache

    # The listener rearms, so a later write on the same session still busts.
    _seed_entry()
    _write(sync_session)
    assert len(list(sync_session.dispatch.after_commit)) == 1
    sync_session.commit()
    assert key not in plan_cache._cache


# ---------------------------------------------------------------------------
# Every ``agent_guardrails`` writer, one idiom
# ---------------------------------------------------------------------------


class _FakeResult:
    """Whatever the writers read off a result. Never a real row."""

    rowcount = 1

    @staticmethod
    def fetchone() -> None:
        return None


class _RecordingAsyncSession:
    """An ``AsyncSession`` stand-in backed by a real sync ``Session``.

    Real enough that ``after_commit`` / ``after_soft_rollback`` fire exactly
    when SQLAlchemy would fire them, without needing a database.
    """

    def __init__(self, sync_session) -> None:
        self.sync_session = sync_session

    async def __aenter__(self) -> _RecordingAsyncSession:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, *_args: object, **_kwargs: object) -> _FakeResult:
        _touch(self.sync_session)
        return _FakeResult()

    async def commit(self) -> None:
        self.sync_session.commit()


def _catalog(sync_session):
    from framework.database._agent_catalog_mixin import _AgentCatalogMixin

    catalog = _AgentCatalogMixin()
    catalog.async_session_factory = lambda: _RecordingAsyncSession(sync_session)  # type: ignore[attr-defined]
    return catalog


_WRITERS = {
    "assign_guardrail": lambda catalog: catalog.assign_guardrail("agent-1", "guardrail-1", assigned_by="admin"),
    "unassign_guardrail": lambda catalog: catalog.unassign_guardrail("agent-1", "maximum_response_length"),
    "update_agent_guardrail_instance": lambda catalog: catalog.update_agent_guardrail_instance(
        "agent-1",
        "maximum_response_length",
        policy=None,
        model=None,
        config={},
        replacement_message="Blocked.",
        cadence="every_turn",
        updated_by="admin",
    ),
}


@pytest.mark.parametrize("writer", sorted(_WRITERS))
@pytest.mark.asyncio
async def test_every_session_owning_writer_busts_the_cache_on_its_own_commit(tenant, sync_session, writer: str) -> None:
    """The three writers that own their session use the same hook as the two
    that borrow the caller's.

    Each of these used to call ``invalidate_agent_guardrail_cache()`` by hand
    after ``commit()``, reading the tenant off the ambient ContextVar. One
    idiom means one place where the commit/rollback ordering can be wrong, and
    the tenant is captured from the writer rather than from whatever context
    the bust happens to run in.
    """
    key = _seed_entry()

    await _WRITERS[writer](_catalog(sync_session))

    assert key not in plan_cache._cache
