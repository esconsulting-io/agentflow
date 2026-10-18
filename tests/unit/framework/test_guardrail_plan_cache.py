"""Cache behaviour for the per-agent guardrail rows behind an execution plan.

The sentinel throughout is ``db.calls`` — the number of
``list_active_agent_guardrails`` round trips. Every test here is about
whether reuse stays inside one request while new turns read current assignments.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.context.tool_context import current_request_cache
from framework.database.connection import set_current_tenant
from framework.guardrails import execution
from framework.guardrails.plan_cache import (
    clear_agent_guardrail_cache,
    invalidate_agent_guardrail_cache,
)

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
async def test_new_request_reads_changes_committed_on_another_worker(guardrail_db, tenant) -> None:
    """The next chat turn must not inherit another worker's obsolete guardrail plan."""
    await _resolve()
    assert guardrail_db.calls == 1

    # No local invalidation: model a committed edit handled by another worker.
    guardrail_db.rows = []
    current_request_cache.set(None)
    removed = await _resolve()
    assert removed.response_blocking == ()
    assert guardrail_db.calls == 2

    guardrail_db.rows = [_row()]
    current_request_cache.set(None)
    restored = await _resolve()
    assert [item.slug for item in restored.response_blocking] == ["maximum_response_length"]
    assert guardrail_db.calls == 3
