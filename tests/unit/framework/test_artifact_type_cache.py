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

import asyncpg
import pytest
import sqlalchemy as sa

from framework.streaming import artifact_parsers


@pytest.fixture
def isolated_cache(monkeypatch) -> Iterator[None]:
    """Stub tenant context + freeze defaults so tests don't leak into each other."""
    # Pin a tenant so _merged_types uses the tenant cache path.
    monkeypatch.setattr(artifact_parsers, "resolved_tenant_name", lambda: "t1")

    # Reset caches around each test.
    artifact_parsers._default_artifact_types_cache = None
    artifact_parsers._tenant_artifact_types_cache.clear()
    artifact_parsers._tenant_refresh_locks.clear()

    yield

    artifact_parsers._default_artifact_types_cache = None
    artifact_parsers._tenant_artifact_types_cache.clear()
    artifact_parsers._tenant_refresh_locks.clear()


def _set_defaults(monkeypatch, defaults: dict[str, bool]) -> None:
    monkeypatch.setattr(artifact_parsers, "_load_defaults", lambda: defaults)


def _set_tenant_types(tenant_id: str, types: dict[str, bool]) -> None:
    artifact_parsers._tenant_artifact_types_cache[tenant_id] = (types, time.monotonic())


async def test_worker_stream_uses_routed_artifact_vocabulary_and_refuses_mislabeled_refresh(monkeypatch):
    from framework.database.connection import tenant_context
    from framework.streaming import artifact_middleware

    artifact_parsers.invalidate_artifact_type_caches()
    _set_defaults(monkeypatch, {})
    try:
        _set_tenant_types("tenant-a", {"private_tag": True})
        async with tenant_context("tenant-a"):
            assert artifact_middleware._get_tag_open_pattern().match("<private_tag>")
            with pytest.raises(ValueError, match="matching database tenant"):
                await artifact_parsers.refresh_tenant_artifact_types("tenant-b")
        async with tenant_context("tenant-b"):
            assert not artifact_middleware._get_tag_open_pattern().match("<private_tag>")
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
    cached_types, _ = artifact_parsers._tenant_artifact_types_cache["tenant-a"]
    artifact_parsers._tenant_artifact_types_cache["tenant-a"] = (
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
