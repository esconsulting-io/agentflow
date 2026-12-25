"""Regression tests for the consolidated artifact-type cache.

The cache in ``framework.streaming.artifact_parsers`` was split into two
parallel ``set[str]`` maps (full names, streaming subset) joined via union.
The single-dict refactor (name → supports_streaming) changed one corner-case
behavior on purpose: a tenant row with ``supports_streaming=False`` now
overrides a code-default's ``supports_streaming=True``. The old union kept
the default's ``True`` regardless of the tenant's flip.

Lock the new semantics in so a future revert can't silently reintroduce the
old overlay behavior.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import time
from types import SimpleNamespace

import asyncpg
import pytest
import sqlalchemy as sa

from agentflow_core.streaming import artifact_parsers


@pytest.fixture
def isolated_cache(monkeypatch) -> Iterator[None]:
    """Stub tenant context + freeze defaults so tests don't leak into each other."""
    # Pin a tenant so _merged_types uses the tenant cache path.
    monkeypatch.setattr(artifact_parsers, "resolved_tenant_name", lambda: "t1")

    # Reset caches around each test.
    artifact_parsers.artifact_vocabulary.clear()

    yield

    artifact_parsers.artifact_vocabulary.clear()


def _set_defaults(monkeypatch, defaults: dict[str, bool]) -> None:
    """Serve these code defaults (``name -> supports_streaming``) in place of the discovered artifacts."""
    discovered = [SimpleNamespace(name=name, supports_streaming=streams) for name, streams in defaults.items()]
    monkeypatch.setattr(artifact_parsers, "load_artifact_defaults", lambda: discovered)


def _set_tenant_types(tenant_id: str, types: dict[str, bool]) -> None:
    artifact_parsers.artifact_vocabulary.tenants[tenant_id] = (types, time.monotonic())


async def test_worker_stream_uses_routed_artifact_vocabulary_and_refuses_mislabeled_refresh(monkeypatch):
    from agentflow_core.database.connection import tenant_context
    from agentflow_core.streaming import artifact_buffer

    artifact_parsers.invalidate_artifact_type_caches()
    _set_defaults(monkeypatch, {})
    try:
        _set_tenant_types("tenant-a", {"private_tag": True})
        async with tenant_context("tenant-a"):
            assert artifact_buffer._get_tag_open_pattern().match("<private_tag>")
            with pytest.raises(ValueError, match="matching database tenant"):
                await artifact_parsers.refresh_tenant_artifact_types("tenant-b")
        async with tenant_context("tenant-b"):
            assert not artifact_buffer._get_tag_open_pattern().match("<private_tag>")
    finally:
        artifact_parsers.invalidate_artifact_type_caches()


def test_tenant_supports_streaming_false_overrides_default_true(isolated_cache, monkeypatch):
    """Regression: the single-dict cache MUST let a tenant row flip a default
    artifact's ``supports_streaming`` from True to False. The old set-union
    code could not express this override.
    """
    _set_defaults(monkeypatch, {"draft_email": True})
    # Tenant overrides the default to disable streaming.
    _set_tenant_types("t1", {"draft_email": False})

    assert artifact_parsers.get_artifact_types() == {"draft_email"}
    assert artifact_parsers.get_streaming_artifact_types() == set()


def test_tenant_supports_streaming_true_overrides_default_false(isolated_cache, monkeypatch):
    """Symmetric: a tenant can also enable streaming on an artifact whose
    code default is non-streaming."""
    _set_defaults(monkeypatch, {"plan": False})
    _set_tenant_types("t1", {"plan": True})

    assert artifact_parsers.get_artifact_types() == {"plan"}
    assert artifact_parsers.get_streaming_artifact_types() == {"plan"}


def test_tenant_adds_new_type(isolated_cache, monkeypatch):
    _set_defaults(monkeypatch, {"draft_email": True})
    _set_tenant_types("t1", {"custom_report": True})

    assert artifact_parsers.get_artifact_types() == {"draft_email", "custom_report"}
    assert artifact_parsers.get_streaming_artifact_types() == {"draft_email", "custom_report"}


def test_no_tenant_cache_returns_defaults_only(isolated_cache, monkeypatch):
    _set_defaults(monkeypatch, {"draft_email": True, "plan": False})
    # No tenant entry primed.

    assert artifact_parsers.get_artifact_types() == {"draft_email", "plan"}
    assert artifact_parsers.get_streaming_artifact_types() == {"draft_email"}


def test_invalidate_tenant_drops_entry_next_call_returns_defaults(isolated_cache, monkeypatch):
    _set_defaults(monkeypatch, {"draft_email": True})
    _set_tenant_types("t1", {"draft_email": False, "tenant_only": True})

    artifact_parsers.invalidate_tenant_artifact_type_cache("t1")

    # Tenant override gone → default's True resurfaces; tenant-only vanishes.
    assert artifact_parsers.get_artifact_types() == {"draft_email"}
    assert artifact_parsers.get_streaming_artifact_types() == {"draft_email"}


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("database not configured"),
        OSError("connection dropped"),
        asyncpg.PostgresError("tenant database is missing"),
        sa.exc.SQLAlchemyError("query failed"),
    ],
)
async def test_prime_tenant_artifact_types_best_effort_suppresses_operational_failures(monkeypatch, exc: Exception):
    async def _fail_refresh(_tenant_id: str) -> None:
        raise exc

    monkeypatch.setattr(artifact_parsers, "refresh_tenant_artifact_types", _fail_refresh)

    await artifact_parsers.prime_tenant_artifact_types_best_effort("tenant-a")


async def test_prime_tenant_artifact_types_best_effort_bounds_stalled_refresh(isolated_cache, monkeypatch):
    refresh_started = asyncio.Event()
    refresh_cancelled = asyncio.Event()

    async def _stalled_refresh(_tenant_id: str) -> None:
        refresh_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            refresh_cancelled.set()
            raise

    monkeypatch.setattr(artifact_parsers, "refresh_tenant_artifact_types", _stalled_refresh)
    monkeypatch.setattr(artifact_parsers, "TENANT_ARTIFACT_TYPES_PRIME_TIMEOUT_SECONDS", 0.001)

    await artifact_parsers.prime_tenant_artifact_types_best_effort("tenant-a")

    assert refresh_started.is_set()
    assert refresh_cancelled.is_set()


async def test_stale_artifact_type_refreshes_all_expire_at_owner_timeout(isolated_cache, monkeypatch):
    refresh_cancelled = asyncio.Event()
    scheduled: list[asyncio.Task[None]] = []

    async def _stalled_refresh(_tenant_id: str) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            refresh_cancelled.set()
            raise

    def _capture_background_refresh(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        task = asyncio.create_task(coro)
        scheduled.append(task)
        return task

    _set_tenant_types(
        "tenant-a",
        {"custom_report": True},
    )
    cached_types, _ = artifact_parsers.artifact_vocabulary.tenants["tenant-a"]
    artifact_parsers.artifact_vocabulary.tenants["tenant-a"] = (
        cached_types,
        time.monotonic() - artifact_parsers.TENANT_ARTIFACT_TYPES_REFRESH_TTL_SECONDS - 1,
    )
    monkeypatch.setattr(artifact_parsers, "refresh_tenant_artifact_types", _stalled_refresh)
    monkeypatch.setattr(artifact_parsers, "TENANT_ARTIFACT_TYPES_PRIME_TIMEOUT_SECONDS", 0.001)
    monkeypatch.setattr(artifact_parsers, "fire_and_forget", _capture_background_refresh)

    for _ in range(5):
        await artifact_parsers.prime_tenant_artifact_types_best_effort("tenant-a")
    await asyncio.gather(*scheduled)

    assert scheduled
    assert all(task.done() for task in scheduled)
    assert refresh_cancelled.is_set()


@pytest.mark.parametrize("exc", [TypeError("bug"), ImportError("missing symbol")])
async def test_prime_tenant_artifact_types_best_effort_propagates_programming_errors(monkeypatch, exc: Exception):
    async def _fail_refresh(_tenant_id: str) -> None:
        raise exc

    monkeypatch.setattr(artifact_parsers, "refresh_tenant_artifact_types", _fail_refresh)

    with pytest.raises(type(exc), match=str(exc)):
        await artifact_parsers.prime_tenant_artifact_types_best_effort("tenant-a")


async def test_prime_tenant_artifact_types_best_effort_propagates_cancellation(monkeypatch):
    async def _fail_refresh(_tenant_id: str) -> None:
        raise asyncio.CancelledError()

    monkeypatch.setattr(artifact_parsers, "refresh_tenant_artifact_types", _fail_refresh)

    with pytest.raises(asyncio.CancelledError):
        await artifact_parsers.prime_tenant_artifact_types_best_effort("tenant-a")


def test_vocabulary_lru_evicts_oldest_tenant_with_its_lock_and_derived_values(monkeypatch):
    monkeypatch.setattr(artifact_parsers, "MAX_TENANT_CACHE_ENTRIES", 2)
    vocabulary = artifact_parsers.ArtifactVocabulary()
    vocabulary.store_tenant("t1", {"a": True})
    vocabulary.store_tenant("t2", {"b": True})
    vocabulary.refresh_locks["t1"] = asyncio.Lock()
    builds: list[str | None] = []

    def build(tenant: str | None):
        return lambda: builds.append(tenant) or tenant

    assert vocabulary.derived("pattern", "t1", build("t1")) == "t1"
    assert vocabulary.derived("pattern", "t1", build("t1")) == "t1"  # built once
    assert vocabulary.derived("pattern", None, build(None)) is None
    vocabulary.store_tenant("t2", {"b": False})  # refresh: t2 most recent, t1 oldest
    vocabulary.store_tenant("t3", {"c": True})  # evicts t1

    assert list(vocabulary.tenants) == ["t2", "t3"]
    assert "t1" not in vocabulary.refresh_locks
    vocabulary.derived("pattern", "t1", build("t1"))
    vocabulary.derived("pattern", None, build(None))
    assert builds == ["t1", None, "t1"]  # t1 rebuilt after eviction; the defaults' value survives
