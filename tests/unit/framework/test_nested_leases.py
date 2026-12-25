from __future__ import annotations

import asyncio
import contextlib

import pytest

from agentflow_core.database import nested_leases
from agentflow_core.database.nested_leases import NestedLeaseError, allow_nested_lease
from agentflow_core.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings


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
        tenant_admission_limit=2,
        process_admission_limit=4,
        admission_timeout_seconds=0.05,
        retry_after_seconds=1,
        idle_eviction_enabled=False,
        idle_ttl_seconds=60.0,
        sweep_interval_seconds=60.0,
        shutdown_timeout_seconds=1.0,
    )
    return TenantDatabaseRegistry(create_database=_FakeDatabase, max_instances=4, settings=settings)


@pytest.fixture(autouse=True)
def _raise_policy(monkeypatch: pytest.MonkeyPatch):
    previous = nested_leases.set_nested_lease_policy("raise")
    nested_leases.reset_recorded_sites()
    yield
    nested_leases.set_nested_lease_policy(previous)
    nested_leases.reset_recorded_sites()


async def _session(registry: TenantDatabaseRegistry, tenant: str):
    database = await registry.get_or_create(tenant)
    return database.async_session_factory()


async def test_second_session_on_the_same_tenant_in_one_task_raises() -> None:
    registry = _registry()
    async with await _session(registry, "acme"):
        with pytest.raises(NestedLeaseError, match="test_nested_leases.py"):
            async with await _session(registry, "acme"):
                pass
    # The failed attempt left no lease behind: a fresh session is not nested.
    async with await _session(registry, "acme"):
        pass


async def test_sequential_sessions_other_tenants_and_child_tasks_are_not_nested() -> None:
    registry = _registry()
    async with await _session(registry, "acme"):
        pass
    async with await _session(registry, "acme"):
        async with await _session(registry, "globex"):
            pass

        async def child() -> None:
            async with await _session(registry, "acme"):
                pass

        await asyncio.create_task(child())
    assert nested_leases.recorded_sites() == {}


async def test_allow_nested_lease_needs_a_reason_and_permits_the_block() -> None:
    registry = _registry()
    with pytest.raises(ValueError, match="reason"), allow_nested_lease(" "):
        pass
    async with await _session(registry, "acme"):
        with allow_nested_lease("audit row must commit before the outer write"):
            async with await _session(registry, "acme"):
                pass
    assert nested_leases.recorded_sites() == {}


async def test_record_policy_counts_sites_without_raising() -> None:
    nested_leases.set_nested_lease_policy("record")
    registry = _registry()
    async with await _session(registry, "acme"):
        for _ in range(2):
            async with await _session(registry, "acme"):
                pass
    [(site, count)] = nested_leases.recorded_sites().items()
    inner, outer = site.split(" <- held by ")
    assert inner.startswith("tests/unit/framework/test_nested_leases.py:")
    assert outer.startswith("tests/unit/framework/test_nested_leases.py:")
    assert outer.endswith("in test_record_policy_counts_sites_without_raising")
    assert count == 2


def test_unknown_policy_is_rejected() -> None:
    with pytest.raises(ValueError, match="policy"):
        nested_leases.set_nested_lease_policy("ignore")


def test_a_site_key_drops_line_numbers_but_keeps_both_functions() -> None:
    site = "agentflow_core/a.py:12 in inner <- held by agentflow_core/b.py:340 in outer"
    assert nested_leases.site_key(site) == "agentflow_core/a.py in inner <- held by agentflow_core/b.py in outer"


def test_the_baseline_lists_production_holders() -> None:
    from tests.conftest import _nested_lease_baseline, _nested_lease_baselined

    for line in _nested_lease_baseline():
        assert line.startswith("* <- held by ") and " in " in line and not line.startswith("* <- held by tests/"), line
    holder = next(iter(_nested_lease_baseline())).removeprefix("* <- held by ")
    assert _nested_lease_baselined(f"agentflow_core/x.py in anything <- held by {holder}")
    assert _nested_lease_baselined("agentflow_core/x.py in f <- held by tests/integration/test_x.py in test_y")
    assert not _nested_lease_baselined("agentflow_core/x.py in f <- held by agentflow_core/y.py in not_listed")
