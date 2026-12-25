"""Cold-start latency hardening (audit findings H9 + H10).

H9: the agent registry cache is explicit-invalidation driven — a constructed
agent graph is reused without a hot-path DB freshness read until an agent
mutation path calls ``invalidate_cache``. The expensive recursive
``create_from_db`` rebuild must only happen after that invalidation.

H10: ``/ready`` must report not-ready until the application has finished
its lazy bootstrap, so the ALB does not route the first chat request to a
replica that would pay the full agent-graph bootstrap on the hot path.

These exercise the real registry / endpoint code; only the database I/O
boundary is faked (the established pattern in
``tests/unit/framework/test_sub_agent_factory_loading.py``).
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog.agent_tool_assignment_service import ActiveAgentToolAssignments
from agentflow_core.models.agent_models import AgentConfig


@pytest.fixture(autouse=True)
def disable_customer_toolkit_sandbox_gate_by_default(monkeypatch):
    monkeypatch.setattr("agentflow_core.config.settings.settings.CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER", False)


class _FakeSession:
    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeDB:
    """Minimal DB stand-in for the registry's read path."""

    def __init__(self, config: AgentConfig):
        self._config = config
        self.get_agent_calls = 0

    def async_session_factory(self) -> _FakeSession:
        return _FakeSession()

    async def health_check(self) -> bool:
        return True

    async def list_agents(self, *args, **kwargs):
        return [self._config]

    async def list_agent_identities(self):
        return [(self._config.id, self._config.name)]

    async def get_agent(self, agent_id: str):
        self.get_agent_calls += 1
        if agent_id != self._config.id:
            return None
        return self._config

    async def get_agent_by_name(self, name: str):
        if name != self._config.name:
            return None
        return self._config


def _make_config(agent_id: str, updated_at: datetime, *, name: str = "DiamondAgent") -> AgentConfig:
    return AgentConfig(
        id=agent_id,
        name=name,
        is_system_agent=False,
        metadata={},
        updated_at=updated_at,
    )


async def _noop_bootstrap(_db):
    from agentflow_core.bootstrap.tenant_bootstrap import BootstrapResult

    return BootstrapResult()


class _SentinelAgent:
    """Stand-in for a constructed Agent — carries the config it was built from
    plus the empty authority snapshot the registry cache-hit revalidation reads."""

    def __init__(self, config: AgentConfig):
        self.config = config
        self._db_agent_id = config.id
        self.name = config.name
        self.sub_agents: dict[str, _SentinelAgent] = {}
        self._active_tool_assignment_names = frozenset()
        self._active_tool_policy_fingerprints: dict[str, str] = {}
        self._active_sub_agent_fingerprints: dict[str, str] = {}


class _AuthorityProbe:
    """Patches the two batched authority reads so every cached agent's snapshot
    matches the DB, and counts how many times each read fires."""

    def __init__(self) -> None:
        self.tool_reads = 0
        self.relationship_reads = 0

    def install(self, monkeypatch) -> _AuthorityProbe:
        async def fake_tool_assignments(_db, agent_ids, *, session=None):  # noqa: ARG001
            self.tool_reads += 1
            return {
                agent_id: ActiveAgentToolAssignments(agent_id=agent_id, agent_name="x", tool_fingerprints=())
                for agent_id in agent_ids
            }

        async def fake_relationships(_db, parent_ids, *, session=None):  # noqa: ARG001
            self.relationship_reads += 1
            return dict.fromkeys(parent_ids, ())

        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", fake_tool_assignments
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships", fake_relationships
        )
        return self


# ===========================================================================
# H9 — explicit agent-cache invalidation
# ===========================================================================


class TestExplicitAgentCacheInvalidation:
    @pytest.fixture(autouse=True)
    def agent_store(self, monkeypatch):
        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.AgentCatalogStore", lambda db: db)

    @pytest.fixture
    def registry(self):
        from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry

        return DatabaseBackedRegistry()

    @pytest.mark.asyncio
    async def test_cache_hit_revalidates_authority_without_rebuild(self, registry, monkeypatch):
        """Each cache hit revalidates tool/relationship authority against the DB
        but never rebuilds the graph while the snapshot is unchanged; an explicit
        invalidation still forces exactly one rebuild."""
        t0 = datetime(2026, 5, 16, 12, 0, 0)
        config = _make_config("agent-x", t0)
        db = _FakeDB(config)

        build_calls: list[str] = []

        async def fake_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            build_calls.append(agent_id)
            return _SentinelAgent(db._config)

        async def fake_get_database():
            return db

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", fake_create_from_db
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )
        authority = _AuthorityProbe().install(monkeypatch)

        first = await registry.get_agent_by_id("agent-x")
        assert build_calls == ["agent-x"], "first request must construct the graph once"
        # Construction is faked here, so only cache-hit revalidations increment the probe.
        assert authority.tool_reads == 0

        # Each subsequent read revalidates authority but never rebuilds.
        for expected_reads in range(1, 11):
            again = await registry.get_agent_by_id("agent-x")
            assert again is first
            assert authority.tool_reads == expected_reads
            assert authority.relationship_reads == expected_reads
        assert build_calls == ["agent-x"], "unchanged authority must never trigger a rebuild"

        # A agentflow_core/config/authority change becomes visible only after the write path
        # invalidates the affected agent cache entry.
        db._config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 1))
        await registry.invalidate_cache("agent-x")

        # The invalidated entry is a cache miss: it rebuilds without an authority read.
        rebuilt = await registry.get_agent_by_id("agent-x")
        assert build_calls == ["agent-x", "agent-x"], "explicit invalidation must trigger exactly one rebuild"
        assert rebuilt is not first
        assert authority.tool_reads == 10

        # And then it's hot again — the next hit revalidates without rebuilding.
        once_more = await registry.get_agent_by_id("agent-x")
        assert once_more is rebuilt
        assert build_calls == ["agent-x", "agent-x"]
        assert authority.tool_reads == 11

    @pytest.mark.asyncio
    async def test_cache_hit_revalidates_without_tenant_initialization(self, registry, monkeypatch):
        """A ``get_agent_by_id`` cache hit revalidates authority but still returns
        without re-running the (expensive) tenant initialization or a rebuild."""
        config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0))
        cached = _SentinelAgent(config)
        db = _FakeDB(config)
        registry._cache["tenant_a"] = OrderedDict({"agent-x": cached})

        async def fake_get_database():
            return db

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db",
            AsyncMock(side_effect=AssertionError("a cache hit must not rebuild the agent")),
        )
        monkeypatch.setattr(
            registry,
            "_ensure_tenant_initialized",
            AsyncMock(side_effect=AssertionError("cache hit should not initialize the tenant")),
        )
        authority = _AuthorityProbe().install(monkeypatch)

        assert await registry.get_agent_by_id("agent-x") is cached
        assert authority.tool_reads == 1
        assert authority.relationship_reads == 1

    @pytest.mark.asyncio
    async def test_get_agent_by_id_rejects_malformed_lookup_without_database(self, registry, monkeypatch):
        async def fail_get_database():
            raise AssertionError("malformed id lookups should not hit the database")

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fail_get_database)

        assert await registry.get_agent_by_id(" agent-x ") is None

    @pytest.mark.asyncio
    async def test_get_agent_by_id_drops_mismatched_cached_agent(self, registry, monkeypatch):
        cached = _SentinelAgent(_make_config("agent-other", datetime(2026, 5, 16, 12, 0, 0)))
        config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0))
        db = _FakeDB(config)
        registry._cache["tenant_a"] = OrderedDict({"agent-x": cached})
        build_calls: list[str] = []

        async def fake_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            build_calls.append(agent_id)
            return _SentinelAgent(config)

        async def fake_get_database():
            return db

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", fake_create_from_db
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        agent = await registry.get_agent_by_id("agent-x")

        assert agent is not cached
        assert agent._db_agent_id == "agent-x"
        assert build_calls == ["agent-x"]

    @pytest.mark.asyncio
    async def test_get_agent_by_id_rejects_constructed_agent_with_different_id(self, registry, monkeypatch):
        from agentflow_core.agent_registry_errors import AgentRegistryUnavailable

        db = _FakeDB(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            return _SentinelAgent(_make_config("agent-other", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", fake_create_from_db
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        with pytest.raises(AgentRegistryUnavailable) as exc_info:
            await registry.get_agent_by_id("agent-x")

        assert exc_info.value.to_details() == {
            "tenant": "tenant_a",
            "operation": "get_agent_by_id",
            "agent_id": "agent-x",
        }

    @pytest.mark.asyncio
    async def test_name_cache_hit_revalidates_authority_without_rebuild(self, registry, monkeypatch):
        """A name lookup that resolves to a construction-cache hit revalidates
        authority (via ``get_agent_by_id``) and returns without a rebuild.
        Tenant initialization is idempotent — already-initialized tenants
        short-circuit without a bootstrap."""
        config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0))
        cached = _SentinelAgent(config)
        db = _FakeDB(config)
        registry._name_to_id_cache["tenant_a"] = {"DiamondAgent": "agent-x"}
        registry._cache["tenant_a"] = OrderedDict({"agent-x": cached})

        async def fake_get_database():
            return db

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db",
            AsyncMock(side_effect=AssertionError("a cache hit must not rebuild the agent")),
        )
        authority = _AuthorityProbe().install(monkeypatch)

        assert await registry.get_agent_by_name("DiamondAgent") is cached
        assert authority.tool_reads == 1
        assert authority.relationship_reads == 1

    @pytest.mark.asyncio
    async def test_name_cache_hit_drops_mismatched_cached_agent(self, registry, monkeypatch):
        cached = _SentinelAgent(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0), name="OtherAgent"))
        db = _FakeDB(_make_config("other", datetime(2026, 5, 16, 12, 0, 0), name="OtherAgent"))
        registry._name_to_id_cache["tenant_a"] = {"DiamondAgent": "agent-x"}
        registry._cache["tenant_a"] = OrderedDict({"agent-x": cached})

        async def fake_get_database():
            return db

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        _AuthorityProbe().install(monkeypatch)

        assert await registry.get_agent_by_name("DiamondAgent") is None
        assert "DiamondAgent" not in registry._name_to_id_cache["tenant_a"]

    @pytest.mark.asyncio
    async def test_name_cache_lookup_rejects_constructed_agent_with_different_name(self, registry, monkeypatch):
        db = _FakeDB(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))
        registry._name_to_id_cache["tenant_a"] = {"DiamondAgent": "agent-x"}

        async def fake_get_database():
            return db

        async def fake_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            return _SentinelAgent(_make_config(agent_id, datetime(2026, 5, 16, 12, 0, 0), name="OtherAgent"))

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", fake_create_from_db
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )

        assert await registry.get_agent_by_name("DiamondAgent") is None
        assert "DiamondAgent" not in registry._name_to_id_cache["tenant_a"]

    @pytest.mark.asyncio
    async def test_use_cache_false_does_not_backfill_agent_cache(self, registry, monkeypatch):
        config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0))
        db = _FakeDB(config)
        build_calls = 0

        async def fake_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            nonlocal build_calls
            build_calls += 1
            return _SentinelAgent(config)

        async def fake_get_database():
            return db

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", fake_create_from_db
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        await registry.get_agent_by_id("agent-x", use_cache=False)
        await registry.get_agent_by_id("agent-x", use_cache=False)

        assert build_calls == 2
        assert "agent-x" not in registry._cache.get("tenant_a", {})

    @pytest.mark.asyncio
    async def test_deleted_row_is_not_served_after_explicit_invalidation(self, registry, monkeypatch):
        """Deletion paths invalidate first, so the next lookup rebuilds and
        returns None instead of serving the old cache entry."""
        config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0))
        db = _FakeDB(config)

        async def fake_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            from agentflow_core.agents.agent_factory import AgentNotFoundError

            if agent_id != db._config.id:
                raise AgentNotFoundError(f"Agent {agent_id} not found in database")
            return _SentinelAgent(db._config)

        async def fake_get_database():
            return db

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", fake_create_from_db
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        assert await registry.get_agent_by_id("agent-x") is not None

        # Row deleted out from under the cache.
        db._config = _make_config("other", datetime(2026, 5, 16, 12, 0, 0))
        await registry.invalidate_cache("agent-x")

        assert await registry.get_agent_by_id("agent-x") is None
        assert "agent-x" not in registry._cache.get("tenant_a", {})

    @pytest.mark.asyncio
    async def test_get_agent_by_id_propagates_database_lookup_errors(self, registry, monkeypatch):
        from agentflow_core.agent_registry_errors import AgentRegistryUnavailable

        async def broken_get_database():
            raise RuntimeError("tenant db unavailable")

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", broken_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        registry._name_to_id_cache["tenant_a"] = {}

        with pytest.raises(AgentRegistryUnavailable) as exc_info:
            await registry.get_agent_by_id("agent-x")

        assert exc_info.value.to_details() == {
            "tenant": "tenant_a",
            "operation": "get_agent_by_id",
            "agent_id": "agent-x",
        }

    @pytest.mark.asyncio
    async def test_get_agent_by_id_returns_none_only_for_missing_agent_row(self, registry, monkeypatch):
        from agentflow_core.agents.agent_factory import AgentNotFoundError

        db = _FakeDB(_make_config("other", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        async def missing_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            raise AgentNotFoundError(f"Agent {agent_id} not found in database")

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", missing_create_from_db
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        assert await registry.get_agent_by_id("agent-x") is None

    @pytest.mark.asyncio
    async def test_get_agent_by_id_propagates_agent_build_invariant_errors(self, registry, monkeypatch):
        from agentflow_core.agent_registry_errors import AgentRegistryUnavailable

        db = _FakeDB(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        async def broken_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            raise ValueError("Invariant violation: missing implementation")

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", broken_create_from_db
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        with pytest.raises(AgentRegistryUnavailable):
            await registry.get_agent_by_id("agent-x")

    @pytest.mark.asyncio
    async def test_get_agent_by_name_propagates_missing_database(self, registry, monkeypatch):
        from agentflow_core.agent_registry_errors import AgentRegistryUnavailable

        async def fake_get_database():
            raise RuntimeError("database not configured")

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        registry._name_to_id_cache["tenant_a"] = {}

        with pytest.raises(AgentRegistryUnavailable) as exc_info:
            await registry.get_agent_by_name("MainAgent")

        assert exc_info.value.to_details() == {
            "tenant": "tenant_a",
            "operation": "get_agent_by_name",
            "agent_name": "MainAgent",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["", " MainAgent", None])
    async def test_get_agent_by_name_rejects_malformed_lookup_without_database(self, registry, monkeypatch, name):
        async def fail_get_database():
            raise AssertionError("malformed name lookups should not hit the database")

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fail_get_database)

        assert await registry.get_agent_by_name(name) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("invalid_agent_id", [None, "", " agent-x "])
    async def test_get_agent_by_name_rejects_rows_without_exact_ids(self, registry, monkeypatch, invalid_agent_id):
        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.AgentDefinitionStore", lambda db: db)
        from agentflow_core.agent_registry_errors import AgentRegistryUnavailable

        class _BadNameDB(_FakeDB):
            async def get_agent_by_name(self, name: str):  # noqa: ARG002
                return SimpleNamespace(id=invalid_agent_id, name="MainAgent")

        db = _BadNameDB(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        registry._name_to_id_cache["tenant_a"] = {}

        with pytest.raises(AgentRegistryUnavailable) as exc_info:
            await registry.get_agent_by_name("MainAgent")

        assert exc_info.value.to_details() == {
            "tenant": "tenant_a",
            "operation": "get_agent_by_name",
            "agent_name": "MainAgent",
        }

    @pytest.mark.asyncio
    async def test_get_agent_by_name_drops_stale_name_cache_entries(self, registry, monkeypatch):
        from agentflow_core.agents.agent_factory import AgentNotFoundError

        db = _FakeDB(_make_config("other", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        async def missing_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            raise AgentNotFoundError(f"Agent {agent_id} not found in database")

        monkeypatch.setattr("agentflow_core.bootstrap.database_registry.get_database", fake_get_database)
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", missing_create_from_db
        )
        monkeypatch.setattr(
            "agentflow_core.bootstrap.database_registry.require_resolved_tenant_name", lambda: "tenant_a"
        )
        registry._name_to_id_cache["tenant_a"] = {"DiamondAgent": "agent-x"}

        assert await registry.get_agent_by_name("DiamondAgent") is None
        assert "DiamondAgent" not in registry._name_to_id_cache["tenant_a"]


# ===========================================================================
# H10 — /ready gated on application initialization
# ===========================================================================


@asynccontextmanager
async def _empty_mcp_catalog_session():
    """The unit database has no installed OAuth server requiring configuration admission."""
    yield SimpleNamespace(scalar=AsyncMock(return_value=False))


@pytest.mark.asyncio
async def test_managed_catalog_startup_prewarms_without_reconciling(monkeypatch):
    from agentflow_core.bootstrap.startup import Application

    app = Application()
    app.registry = SimpleNamespace(
        initialize=AsyncMock(),
        get_agent_count=AsyncMock(return_value=1),
        get_agent_by_name=AsyncMock(
            return_value=SimpleNamespace(name="MainAgent", _db_agent_id="saved-root", get_tools=lambda: [])
        ),
    )
    db = SimpleNamespace(health_check=AsyncMock(return_value=True), async_session_factory=_empty_mcp_catalog_session)
    tool_state = SimpleNamespace(active_tool_assignment_count=lambda: 0, list_user_tools=lambda: [])
    bootstrap = AsyncMock(side_effect=AssertionError("startup cannot write the managed catalog"))
    monkeypatch.setattr("agentflow_core.bootstrap.startup.AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED", False)
    monkeypatch.setattr("agentflow_core.bootstrap.startup.probe_database", lambda database: database.health_check())
    monkeypatch.setattr("agentflow_core.bootstrap.startup.get_database", AsyncMock(return_value=db))
    monkeypatch.setattr("agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant", bootstrap)
    monkeypatch.setattr(tenant_tools, "get_tenant_state", AsyncMock(return_value=tool_state))

    await app._prewarm_tenant("tenant_a")

    assert app.startup_tenant_readiness() == {
        "tenant_a": {"ready": True, "status": "ready", "agent_count": 1, "main_agent_id": "saved-root"}
    }
    app.registry.initialize.assert_awaited_once()
    bootstrap.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_tenant_prewarm_keeps_each_database_handle_isolated(monkeypatch):
    from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
    from agentflow_core.bootstrap.startup import Application
    from agentflow_core.bootstrap.tenant_bootstrap import TenantBootstrapDeferred
    from agentflow_core.database.connection import get_current_tenant

    entered = {"tenant_a": asyncio.Event(), "tenant_b": asyncio.Event()}

    class TenantDB:
        def __init__(self, tenant: str):
            self.tenant = tenant

        def async_session_factory(self):
            assert get_current_tenant() == self.tenant
            return _empty_mcp_catalog_session()

        async def health_check(self) -> bool:
            entered[self.tenant].set()
            other = "tenant_b" if self.tenant == "tenant_a" else "tenant_a"
            await entered[other].wait()
            return True

    databases = {tenant: TenantDB(tenant) for tenant in entered}
    observed: list[tuple[str | None, str]] = []

    async def fake_get_database():
        return databases[get_current_tenant()]

    async def fake_bootstrap(db):
        observed.append((get_current_tenant(), db.tenant))
        raise TenantBootstrapDeferred(db.tenant)

    application = Application()
    application.registry = DatabaseBackedRegistry()
    monkeypatch.setattr("agentflow_core.bootstrap.startup.probe_database", lambda database: database.health_check())
    monkeypatch.setattr("agentflow_core.bootstrap.startup.get_database", fake_get_database)
    monkeypatch.setattr("agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant", fake_bootstrap)

    await asyncio.gather(
        application._prewarm_tenant("tenant_a"),
        application._prewarm_tenant("tenant_b"),
    )

    assert sorted(observed) == [("tenant_a", "tenant_a"), ("tenant_b", "tenant_b")]


@pytest.mark.asyncio
async def test_deferred_startup_retry_recovers_readiness(monkeypatch):
    from agentflow_core.bootstrap import startup as startup_module
    from agentflow_core.bootstrap.startup import Application, StartupTenantReadiness

    application = Application()
    application._startup_tenant_readiness["tenant_a"] = StartupTenantReadiness(
        status="deferred",
        reason="tenant bootstrap deferred",
    )

    async def recover(_tenant_name: str) -> None:
        application._record_tenant_ready("tenant_a", agent_count=2, main_agent_id="main-agent")

    monkeypatch.setattr(startup_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(application, "_prewarm_tenant", recover)

    await application._retry_deferred_tenant_prewarm("tenant_a")

    assert application.startup_tenant_readiness()["tenant_a"] == {
        "ready": True,
        "status": "ready",
        "agent_count": 2,
        "main_agent_id": "main-agent",
    }


@pytest.mark.asyncio
async def test_deferred_startup_retry_survives_different_transient_failure(monkeypatch):
    from agentflow_core.bootstrap import startup as startup_module
    from agentflow_core.bootstrap.startup import Application, StartupTenantReadiness

    application = Application()
    application._startup_tenant_readiness["tenant_a"] = StartupTenantReadiness(
        status="deferred",
        reason="tenant bootstrap deferred",
    )
    attempts = 0

    async def retry(_tenant_name: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            application._record_tenant_failed("tenant_a", "database health check failed")
        else:
            application._record_tenant_ready("tenant_a", agent_count=2, main_agent_id="main-agent")

    monkeypatch.setattr(startup_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(application, "_prewarm_tenant", retry)

    await application._retry_deferred_tenant_prewarm("tenant_a")

    assert attempts == 2
    assert application.startup_tenant_readiness()["tenant_a"]["ready"] is True


@pytest.mark.asyncio
async def test_deferred_startup_retry_stops_at_bounded_limit(monkeypatch):
    from agentflow_core.bootstrap import startup as startup_module
    from agentflow_core.bootstrap.startup import Application, StartupTenantReadiness

    application = Application()
    application._startup_tenant_readiness["tenant_a"] = StartupTenantReadiness(
        status="deferred",
        reason="tenant bootstrap deferred",
    )
    retry = AsyncMock(
        side_effect=lambda _tenant_name: application._record_tenant_failed("tenant_a", "database health check failed")
    )
    monkeypatch.setattr(startup_module, "TENANT_PREWARM_RETRY_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(startup_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(application, "_prewarm_tenant", retry)

    await application._retry_deferred_tenant_prewarm("tenant_a")

    assert retry.await_count == 2
    assert application.startup_tenant_readiness()["tenant_a"] == {
        "ready": False,
        "status": "failed",
        "reason": "database health check failed",
    }


class _App:
    def __init__(self, initialized: bool, tenant_readiness: dict | None = None):
        self._initialized = initialized
        self._tenant_readiness = tenant_readiness or {}

    def is_initialized(self) -> bool:
        return self._initialized

    def startup_tenant_readiness(self):
        return self._tenant_readiness


@pytest.fixture
def database_url_configured(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://agentflow:agentflow@127.0.0.1:1/readiness_probe")


@pytest.mark.usefixtures("database_url_configured")
class TestReadinessGatedOnAppInit:
    @pytest.mark.asyncio
    async def test_not_ready_until_application_initialized(self, monkeypatch):
        from agentflow_core.app.asgi import app, readiness_check

        async def db_ok():
            return True

        async def migrations_current():
            return True

        monkeypatch.setattr("agentflow_core.database.connection.health_check_database", db_ok)
        monkeypatch.setattr("agentflow_core.app.asgi.health_check_database", db_ok)
        monkeypatch.setattr("agentflow_core.bootstrap.readiness.check_migrations_current", migrations_current)
        monkeypatch.setattr("agentflow_core.app.asgi.check_migrations_current", migrations_current)

        # 1. app.state.application not set yet (lifespan still bootstrapping).
        if hasattr(app.state, "application"):
            monkeypatch.delattr(app.state, "application", raising=False)
        resp = await readiness_check()
        assert resp.status_code == 503
        assert json.loads(resp.body) == {"ready": False, "reason": "application not initialized"}

        # 2. Application present but bootstrap not finished.
        monkeypatch.setattr(app.state, "application", _App(initialized=False), raising=False)
        resp = await readiness_check()
        assert resp.status_code == 503
        assert json.loads(resp.body)["reason"] == "application not initialized"

        # 3. Application initialized AND db healthy -> ready.
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)
        resp = await readiness_check()
        assert resp.status_code == 200
        assert json.loads(resp.body) == {"ready": True}

    @pytest.mark.asyncio
    async def test_initialized_but_db_down_is_not_ready(self, monkeypatch):
        from agentflow_core.app.asgi import app, readiness_check

        async def db_down():
            return False

        monkeypatch.setattr("agentflow_core.database.connection.health_check_database", db_down)
        monkeypatch.setattr("agentflow_core.app.asgi.health_check_database", db_down)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)

        resp = await readiness_check()
        assert resp.status_code == 503
        assert json.loads(resp.body) == {"ready": False, "reason": "database unavailable"}

    @pytest.mark.asyncio
    async def test_initialized_but_required_customer_toolkit_sandbox_down_is_not_ready(self, monkeypatch):
        from agentflow_core.app.asgi import app, readiness_check

        async def db_ok():
            return True

        async def migrations_current():
            return True

        monkeypatch.setattr("agentflow_core.config.settings.settings.CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER", True)
        monkeypatch.setattr("agentflow_core.database.connection.health_check_database", db_ok)
        monkeypatch.setattr("agentflow_core.app.asgi.health_check_database", db_ok)
        monkeypatch.setattr("agentflow_core.bootstrap.readiness.check_migrations_current", migrations_current)
        monkeypatch.setattr("agentflow_core.app.asgi.check_migrations_current", migrations_current)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)
        monkeypatch.setattr(
            app.state,
            "customer_toolkit_sandbox",
            {"ready": False, "mode": "sugarbun", "error": "sugarbun unavailable"},
            raising=False,
        )

        resp = await readiness_check()

        assert resp.status_code == 503
        assert json.loads(resp.body) == {
            "ready": False,
            "reason": "customer toolkit sandbox unavailable",
            "sandbox": {"ready": False, "mode": "sugarbun", "error": "sugarbun unavailable"},
        }

    @pytest.mark.asyncio
    async def test_initialized_but_db_health_raises_sqlalchemy_error_is_not_ready(self, monkeypatch):
        from agentflow_core.app.asgi import app, readiness_check

        async def db_down():
            raise SQLAlchemyError("connection pool unavailable")

        monkeypatch.setattr("agentflow_core.database.connection.health_check_database", db_down)
        monkeypatch.setattr("agentflow_core.app.asgi.health_check_database", db_down)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)

        resp = await readiness_check()
        assert resp.status_code == 503
        assert json.loads(resp.body) == {"ready": False, "reason": "database unavailable"}

    @pytest.mark.asyncio
    async def test_initialized_but_db_misconfiguration_propagates_not_masked(self, monkeypatch):
        """A agentflow_core/config/capacity RuntimeError is a hard fault — it must surface, not
        be flattened into a transient "database unavailable" 503."""
        from agentflow_core.app.asgi import app, readiness_check

        async def db_misconfigured():
            raise RuntimeError("DATABASE_URL environment variable is required but not set.")

        monkeypatch.setattr("agentflow_core.database.connection.health_check_database", db_misconfigured)
        monkeypatch.setattr("agentflow_core.app.asgi.health_check_database", db_misconfigured)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)

        with pytest.raises(RuntimeError, match="DATABASE_URL"):
            await readiness_check()


@pytest.mark.asyncio
async def test_health_docs_only_mode_without_database_is_not_ready(monkeypatch):
    """A replica started with AGENTFLOW_ALLOW_NO_DATABASE and no database
    configuration answers /ready with 503, never a 500."""
    from fastapi.testclient import TestClient

    from agentflow_core.app.asgi import app

    for name in ("DATABASE_URL", "AURORA_ENDPOINT", "AURORA_USERNAME", "AURORA_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)

    response = TestClient(app).get("/ready")

    assert response.status_code == 503
    assert response.json() == {"ready": False, "reason": "database not configured"}

    @pytest.mark.asyncio
    async def test_initialized_but_startup_tenant_unready_is_not_ready(self, monkeypatch):
        from agentflow_core.app.asgi import app, readiness_check

        async def db_ok():
            return True

        async def migrations_current():
            return True

        monkeypatch.setattr("agentflow_core.database.connection.health_check_database", db_ok)
        monkeypatch.setattr("agentflow_core.app.asgi.health_check_database", db_ok)
        monkeypatch.setattr("agentflow_core.bootstrap.readiness.check_migrations_current", migrations_current)
        monkeypatch.setattr("agentflow_core.app.asgi.check_migrations_current", migrations_current)
        monkeypatch.setattr(
            app.state,
            "application",
            _App(
                initialized=True,
                tenant_readiness={
                    "acme": {
                        "ready": False,
                        "reason": "Tenant bootstrap failed",
                    }
                },
            ),
            raising=False,
        )

        resp = await readiness_check()
        assert resp.status_code == 503
        assert json.loads(resp.body) == {
            "ready": False,
            "reason": "startup tenant unavailable",
            "tenants": {
                "acme": {
                    "ready": False,
                    "reason": "Tenant bootstrap failed",
                }
            },
        }

    @pytest.mark.asyncio
    async def test_initialized_but_migrations_pending_is_not_ready(self, monkeypatch):
        from agentflow_core.app.asgi import app, readiness_check

        async def db_ok():
            return True

        async def migrations_pending():
            return False

        monkeypatch.setattr("agentflow_core.database.connection.health_check_database", db_ok)
        monkeypatch.setattr("agentflow_core.app.asgi.health_check_database", db_ok)
        monkeypatch.setattr("agentflow_core.bootstrap.readiness.check_migrations_current", migrations_pending)
        monkeypatch.setattr("agentflow_core.app.asgi.check_migrations_current", migrations_pending)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)

        resp = await readiness_check()
        assert resp.status_code == 503
        assert json.loads(resp.body) == {"ready": False, "reason": "pending migrations"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("database_url_configured")
async def test_ready_uses_tenant_and_code_catalog_health_without_control_database(monkeypatch):
    from agentflow_core.app.asgi import app, readiness_check

    async def healthy():
        return True

    monkeypatch.setattr("agentflow_core.database.connection.health_check_database", healthy)
    monkeypatch.setattr("agentflow_core.app.asgi.health_check_database", healthy)
    monkeypatch.setattr("agentflow_core.bootstrap.readiness.check_migrations_current", healthy)
    monkeypatch.setattr("agentflow_core.app.asgi.check_migrations_current", healthy)
    monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)
    response = await readiness_check()
    assert response.status_code == 200
    assert json.loads(response.body) == {"ready": True}


async def test_production_readiness_recovers_when_redis_returns(monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnectionError

    from agentflow_core.app.asgi import app, readiness_check

    monkeypatch.setattr("agentflow_core.app.asgi.production_like_environment", lambda: True)
    monkeypatch.setattr("agentflow_core.bootstrap.startup.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.app.asgi.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.app.lifespan.database_configured", lambda: True)
    monkeypatch.setattr("agentflow_core.database.connection.health_check_database", AsyncMock(return_value=True))
    monkeypatch.setattr("agentflow_core.app.asgi.health_check_database", AsyncMock(return_value=True))
    monkeypatch.setattr("agentflow_core.bootstrap.readiness.check_migrations_current", AsyncMock(return_value=True))
    monkeypatch.setattr("agentflow_core.app.asgi.check_migrations_current", AsyncMock(return_value=True))
    monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)
    redis = SimpleNamespace(ping=AsyncMock(side_effect=[RedisConnectionError(), True]))
    monkeypatch.setattr("agentflow_core.utils.redis_pool.get_shared_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr("agentflow_core.app.asgi.get_shared_redis", AsyncMock(return_value=redis))

    unavailable = await readiness_check()
    assert unavailable.status_code == 503
    assert json.loads(unavailable.body)["reason"] == "redis unavailable"
    assert (await readiness_check()).status_code == 200
