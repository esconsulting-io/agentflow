from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_core.database import lease_accounting
from agentflow_core.database.lease_accounting import request_lease_accounting, subsystem_of
from agentflow_core.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings

_ROOT = Path(lease_accounting.__file__).resolve().parents[2]


class _FakeDatabase:
    def __init__(self, tenant_name: str):
        self.engine = None
        self._factory = self._raw_session

    @property
    def async_session_factory(self):
        return self._factory

    @async_session_factory.setter
    def async_session_factory(self, factory) -> None:
        self._factory = factory

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        return None

    @contextlib.asynccontextmanager
    async def _raw_session(self):
        yield object()


def _registry() -> TenantDatabaseRegistry:
    settings = TenantDatabaseRegistrySettings(
        enabled=True,
        tenant_admission_limit=4,
        process_admission_limit=4,
        admission_timeout_seconds=0.5,
        retry_after_seconds=1,
        idle_eviction_enabled=False,
        idle_ttl_seconds=60.0,
        sweep_interval_seconds=60.0,
        shutdown_timeout_seconds=1.0,
    )
    return TenantDatabaseRegistry(create_database=_FakeDatabase, max_instances=4, settings=settings)


def _origin(relative: str):
    return SimpleNamespace(co_filename=str(_ROOT / relative), co_name="f"), 1


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("agentflow_core/billing/usage_recording.py", "billing"),
        ("agentflow_core/services/outbox_handlers.py", "services.outbox_handlers"),
        ("agentflow_core/app/endpoints/chat.py", "endpoints.chat"),
        ("agentflow_core/app/agent_start_service.py", "app"),
        ("agentflow_core/knowledge/vectordb/pgvector_db.py", "knowledge"),
    ],
)
def test_subsystem_labels_are_bounded_package_or_module_names(relative: str, expected: str) -> None:
    assert subsystem_of(_origin(relative)) == expected


def test_unknown_and_external_origins() -> None:
    assert subsystem_of(None) == "unknown"
    assert subsystem_of((SimpleNamespace(co_filename="/usr/lib/python3/x.py", co_name="f"), 1)) == "external"


async def test_peak_counts_concurrent_child_task_leases_in_one_request(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[tuple[str, float]] = []
    monkeypatch.setattr(lease_accounting, "safe_histogram", lambda name, value, **_: recorded.append((name, value)))
    monkeypatch.setattr(lease_accounting, "safe_increment", lambda *_args, **_kwargs: None)
    registry = _registry()
    database = await registry.get_or_create("acme")
    both_open = asyncio.Barrier(3)

    async def hold() -> None:
        async with database.async_session_factory():
            await both_open.wait()

    with request_lease_accounting() as leases:
        async with database.async_session_factory():
            pass
        await asyncio.gather(hold(), hold(), both_open.wait())

    assert (leases.total, leases.peak, leases.active) == (3, 2, 0)
    assert recorded == [("database.request.peak_leases", 2)]


def test_a_request_without_leases_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[str] = []
    monkeypatch.setattr(lease_accounting, "safe_histogram", lambda name, *_args, **_kwargs: recorded.append(name))
    with request_lease_accounting():
        pass
    assert recorded == []
