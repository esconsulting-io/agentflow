from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from framework.services import runtime_scope_policy_snapshot_service as snapshots

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _SessionContext:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    async def __aenter__(self) -> _FakeSession:
        return self.session

    async def __aexit__(self, *_args: Any) -> None:
        return None


class _FakeSession:
    def __init__(self, *, row: Any = None, rowcount: int = 0) -> None:
        self.row = row
        self.rowcount = rowcount
        self.added: list[Any] = []
        self.scalar_calls = 0
        self.execute_calls = 0
        self.executed_statements: list[Any] = []

    def begin(self) -> _SessionContext:
        return _SessionContext(self)

    def add(self, value: Any) -> None:
        self.added.append(value)

    async def scalar(self, _statement: Any) -> Any:
        self.scalar_calls += 1
        return self.row

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self.execute_calls += 1
        self.executed_statements.append(statement)
        return SimpleNamespace(rowcount=self.rowcount)


class _FakeDatabase:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    def async_session_factory(self) -> _SessionContext:
        return _SessionContext(self.session)


def _payload() -> dict[str, Any]:
    return {
        "provider": "fake",
        "scopePath": [
            {"provider": "fake", "scopeType": "product", "scopeId": "demo-product"},
            {"provider": "fake", "scopeType": "hq", "scopeId": "demo-hq"},
            {"provider": "fake", "scopeType": "account", "scopeId": "demo-account"},
        ],
        "effectiveConfigDetail": {
            "resourceDecisions": [
                {"resource_type": "tool", "resource_id": "slack-reaction", "enabled": False},
                {"resource_type": "skill", "resource_id": "member-lookup", "enabled": True},
            ]
        },
    }


def test_canonical_partition_is_collision_resistant_for_delimiter_bearing_paths():
    split_segments = [
        {"provider": "fake", "scopeType": "account", "scopeId": "a/b:c"},
        {"provider": "fake", "scopeType": "location", "scopeId": "d"},
    ]
    embedded_segment = [
        {"provider": "fake", "scopeType": "account", "scopeId": "a/b:c/fake:location:d"},
    ]

    split_key = snapshots.canonical_scope_partition("tenant:a/b", split_segments)
    embedded_key = snapshots.canonical_scope_partition("tenant:a/b", embedded_segment)

    assert split_key.startswith("scope:v1:sha256:")
    assert embedded_key.startswith("scope:v1:sha256:")
    assert split_key != embedded_key
    assert split_key == snapshots.canonical_scope_partition("tenant:a/b", split_segments)
    assert split_key != snapshots.canonical_scope_partition("tenant:a", split_segments)


@pytest.mark.asyncio
@pytest.mark.parametrize("partition_count", [1, 50])
async def test_revoke_affected_is_one_set_based_update_at_constant_query_count(
    monkeypatch: pytest.MonkeyPatch,
    partition_count: int,
):
    session = _FakeSession(rowcount=partition_count)
    monkeypatch.setattr(snapshots, "get_database", lambda: _async_value(_FakeDatabase(session)))

    changed = await snapshots.RuntimeScopePolicySnapshotService().revoke_affected(
        tenant_name="runtime_tenant",
        resource_key="tool:slack-reaction",
        partition_keys=tuple(f"fake:account:{index}" for index in range(partition_count)),
    )

    assert changed == partition_count
    assert session.execute_calls == 1


@pytest.mark.asyncio
async def test_cleanup_expired_deletes_one_ordered_bounded_id_batch(monkeypatch: pytest.MonkeyPatch):
    session = _FakeSession(rowcount=250)
    monkeypatch.setattr(snapshots, "get_database", lambda: _async_value(_FakeDatabase(session)))
    monkeypatch.setattr(snapshots, "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE", 250)

    deleted = await snapshots.RuntimeScopePolicySnapshotService().cleanup_expired(
        tenant_name="runtime_tenant",
        now=datetime(2026, 8, 17, tzinfo=timezone.utc),
        limit=250,
    )

    statement = session.executed_statements[0]
    sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert deleted == 250
    assert "ORDER BY runtime_session_snapshots.expires_at" in sql
    assert "runtime_session_snapshots.id" in sql
    assert "LIMIT 250" in sql
    # Two bounded statements now: the expired snapshot page, then the families
    # it may have emptied. Both are capped by the same batch limit.
    assert session.execute_calls == 2


@pytest.mark.asyncio
async def test_cleanup_expired_rejects_batch_above_configured_transaction_cap(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(snapshots, "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE", 250)

    with pytest.raises(ValueError, match="between 1 and 250"):
        await snapshots.RuntimeScopePolicySnapshotService().cleanup_expired(
            tenant_name="runtime_tenant",
            limit=251,
        )


async def _async_value(value: Any) -> Any:
    return value
