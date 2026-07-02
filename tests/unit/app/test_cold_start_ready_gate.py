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

from collections import OrderedDict
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from framework.models.agent_models import AgentConfig

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def disable_customer_toolkit_sandbox_gate_by_default(monkeypatch):
    monkeypatch.setenv("CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER", "false")


class _FakeDB:
    """Minimal DB stand-in for the registry's read path."""

    def __init__(self, config: AgentConfig):
        self._config = config
        self.get_agent_calls = 0

    async def health_check(self) -> bool:
        return True

    async def list_agents(self, *args, **kwargs):
        return [self._config]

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
    return None


class _SentinelAgent:
    """Stand-in for a constructed Agent — carries the config it was built from."""

    def __init__(self, config: AgentConfig):
        self.config = config
        self._db_agent_id = config.id
        self.name = config.name


# ===========================================================================
# H9 — explicit agent-cache invalidation
# ===========================================================================


class TestExplicitAgentCacheInvalidation:
    @pytest.fixture
    def registry(self):
        from framework.agents.database_registry import DatabaseBackedRegistry

        return DatabaseBackedRegistry()

    @pytest.mark.asyncio
    async def test_cache_hit_avoids_database_until_explicit_invalidation(self, registry, monkeypatch):
        """A cached agent is reused without a DB freshness read; mutation
        paths must explicitly invalidate before the graph is rebuilt."""
        t0 = datetime(2026, 5, 16, 12, 0, 0)
        config = _make_config("agent-x", t0)
        db = _FakeDB(config)

        build_calls: list[str] = []

        async def fake_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            build_calls.append(agent_id)
            return _SentinelAgent(db._config)

        async def fake_get_database():
            return db

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.AgentFactory.create_from_db", fake_create_from_db)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr(
            "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        first = await registry.get_agent_by_id("agent-x")
        assert build_calls == ["agent-x"], "first request must construct the graph once"
        assert db.get_agent_calls == 0

        # Many subsequent reads: no rebuild and no PK row freshness reads.
        for _ in range(10):
            again = await registry.get_agent_by_id("agent-x")
            assert again is first
        assert build_calls == ["agent-x"], "unchanged config must never trigger a rebuild"
        assert db.get_agent_calls == 0

        # Simulate a config change. It becomes visible only after the write
        # path invalidates the affected agent cache entry.
        db._config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 1))
        await registry.invalidate_cache("agent-x")

        rebuilt = await registry.get_agent_by_id("agent-x")
        assert build_calls == ["agent-x", "agent-x"], "explicit invalidation must trigger exactly one rebuild"
        assert rebuilt is not first
        assert db.get_agent_calls == 0

        # And then it's hot again at the new version.
        once_more = await registry.get_agent_by_id("agent-x")
        assert once_more is rebuilt
        assert build_calls == ["agent-x", "agent-x"]
        assert db.get_agent_calls == 0

    @pytest.mark.asyncio
    async def test_cache_hit_skips_tenant_initialization(self, registry, monkeypatch):
        cached = _SentinelAgent(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))
        registry._cache["tenant_a"] = OrderedDict({"agent-x": cached})
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr(
            registry,
            "_ensure_tenant_initialized",
            AsyncMock(side_effect=AssertionError("cache hit should not initialize the tenant")),
        )

        assert await registry.get_agent_by_id("agent-x") is cached

    @pytest.mark.asyncio
    async def test_get_agent_by_id_rejects_malformed_lookup_without_database(self, registry, monkeypatch):
        async def fail_get_database():
            raise AssertionError("malformed id lookups should not hit the database")

        monkeypatch.setattr("framework.agents.database_registry.get_database", fail_get_database)

        assert await registry.get_agent_by_id(" agent-x ") is None

    @pytest.mark.asyncio
    async def test_get_agent_by_id_drops_mismatched_cached_agent(self, registry, monkeypatch):
        cached = _SentinelAgent(_make_config("agent-other", datetime(2026, 5, 16, 12, 0, 0)))
        config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0))
        db = _FakeDB(config)
        registry._cache["tenant_a"] = OrderedDict({"agent-x": cached})
        build_calls: list[str] = []

        async def fake_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            build_calls.append(agent_id)
            return _SentinelAgent(config)

        async def fake_get_database():
            return db

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.AgentFactory.create_from_db", fake_create_from_db)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr(
            "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        agent = await registry.get_agent_by_id("agent-x")

        assert agent is not cached
        assert agent._db_agent_id == "agent-x"
        assert build_calls == ["agent-x"]

    @pytest.mark.asyncio
    async def test_get_agent_by_id_rejects_constructed_agent_with_different_id(self, registry, monkeypatch):
        from framework.agents.registry_errors import AgentRegistryUnavailable

        db = _FakeDB(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            return _SentinelAgent(_make_config("agent-other", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.AgentFactory.create_from_db", fake_create_from_db)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr(
            "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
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
    async def test_name_cache_hit_skips_tenant_initialization(self, registry, monkeypatch):
        cached = _SentinelAgent(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))
        registry._name_to_id_cache["tenant_a"] = {"DiamondAgent": "agent-x"}
        registry._cache["tenant_a"] = OrderedDict({"agent-x": cached})
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr(
            registry,
            "_ensure_tenant_initialized",
            AsyncMock(side_effect=AssertionError("name cache hit should not initialize the tenant")),
        )

        assert await registry.get_agent_by_name("DiamondAgent") is cached

    @pytest.mark.asyncio
    async def test_name_cache_hit_drops_mismatched_cached_agent(self, registry, monkeypatch):
        cached = _SentinelAgent(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0), name="OtherAgent"))
        db = _FakeDB(_make_config("other", datetime(2026, 5, 16, 12, 0, 0), name="OtherAgent"))
        registry._name_to_id_cache["tenant_a"] = {"DiamondAgent": "agent-x"}
        registry._cache["tenant_a"] = OrderedDict({"agent-x": cached})

        async def fake_get_database():
            return db

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")

        assert await registry.get_agent_by_name("DiamondAgent") is None
        assert "DiamondAgent" not in registry._name_to_id_cache["tenant_a"]

    @pytest.mark.asyncio
    async def test_name_cache_lookup_rejects_constructed_agent_with_different_name(self, registry, monkeypatch):
        db = _FakeDB(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))
        registry._name_to_id_cache["tenant_a"] = {"DiamondAgent": "agent-x"}

        async def fake_get_database():
            return db

        async def fake_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            return _SentinelAgent(_make_config(agent_id, datetime(2026, 5, 16, 12, 0, 0), name="OtherAgent"))

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.AgentFactory.create_from_db", fake_create_from_db)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")

        assert await registry.get_agent_by_name("DiamondAgent") is None
        assert "DiamondAgent" not in registry._name_to_id_cache["tenant_a"]

    @pytest.mark.asyncio
    async def test_use_cache_false_does_not_backfill_agent_cache(self, registry, monkeypatch):
        config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0))
        db = _FakeDB(config)
        build_calls = 0

        async def fake_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            nonlocal build_calls
            build_calls += 1
            return _SentinelAgent(config)

        async def fake_get_database():
            return db

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.AgentFactory.create_from_db", fake_create_from_db)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr(
            "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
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

        async def fake_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            from framework.agents.agent_factory import AgentNotFoundError

            if agent_id != db._config.id:
                raise AgentNotFoundError(f"Agent {agent_id} not found in database")
            return _SentinelAgent(db._config)

        async def fake_get_database():
            return db

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.AgentFactory.create_from_db", fake_create_from_db)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr(
            "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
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
        from framework.agents.registry_errors import AgentRegistryUnavailable

        async def broken_get_database():
            raise RuntimeError("tenant db unavailable")

        monkeypatch.setattr("framework.agents.database_registry.get_database", broken_get_database)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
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
        from framework.agents.agent_factory import AgentNotFoundError

        db = _FakeDB(_make_config("other", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        async def missing_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            raise AgentNotFoundError(f"Agent {agent_id} not found in database")

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.AgentFactory.create_from_db", missing_create_from_db)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr(
            "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        assert await registry.get_agent_by_id("agent-x") is None

    @pytest.mark.asyncio
    async def test_get_agent_by_id_propagates_agent_build_invariant_errors(self, registry, monkeypatch):
        from framework.agents.registry_errors import AgentRegistryUnavailable

        db = _FakeDB(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        async def broken_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            raise ValueError("Invariant violation: missing implementation")

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.AgentFactory.create_from_db", broken_create_from_db)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr(
            "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
            _noop_bootstrap,
        )

        with pytest.raises(AgentRegistryUnavailable):
            await registry.get_agent_by_id("agent-x")

    @pytest.mark.asyncio
    async def test_get_agent_by_name_propagates_missing_database(self, registry, monkeypatch):
        from framework.agents.registry_errors import AgentRegistryUnavailable

        async def fake_get_database():
            return None

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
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

        monkeypatch.setattr("framework.agents.database_registry.get_database", fail_get_database)

        assert await registry.get_agent_by_name(name) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("invalid_agent_id", [None, "", " agent-x "])
    async def test_get_agent_by_name_rejects_rows_without_exact_ids(self, registry, monkeypatch, invalid_agent_id):
        from framework.agents.registry_errors import AgentRegistryUnavailable

        class _BadNameDB(_FakeDB):
            async def get_agent_by_name(self, name: str):  # noqa: ARG002
                return SimpleNamespace(id=invalid_agent_id, name="MainAgent")

        db = _BadNameDB(_make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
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
        from framework.agents.agent_factory import AgentNotFoundError

        db = _FakeDB(_make_config("other", datetime(2026, 5, 16, 12, 0, 0)))

        async def fake_get_database():
            return db

        async def missing_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            raise AgentNotFoundError(f"Agent {agent_id} not found in database")

        monkeypatch.setattr("framework.agents.database_registry.get_database", fake_get_database)
        monkeypatch.setattr("framework.agents.database_registry.AgentFactory.create_from_db", missing_create_from_db)
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        registry._name_to_id_cache["tenant_a"] = {"DiamondAgent": "agent-x"}

        assert await registry.get_agent_by_name("DiamondAgent") is None
        assert "DiamondAgent" not in registry._name_to_id_cache["tenant_a"]


# ===========================================================================
# H10 — /ready gated on application initialization
# ===========================================================================


class _App:
    def __init__(self, initialized: bool, tenant_readiness: dict | None = None):
        self._initialized = initialized
        self._tenant_readiness = tenant_readiness or {}

    def is_initialized(self) -> bool:
        return self._initialized

    def startup_tenant_readiness(self):
        return self._tenant_readiness


class TestReadinessGatedOnAppInit:
    @pytest.mark.asyncio
    async def test_not_ready_until_application_initialized(self, monkeypatch):
        from app.asgi import app, readiness_check

        async def db_ok():
            return True

        async def migrations_current():
            return True

        monkeypatch.setattr("framework.database.connection.health_check_database", db_ok)
        monkeypatch.setattr("framework.database.connection.check_migrations_current", migrations_current)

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
        from app.asgi import app, readiness_check

        async def db_down():
            return False

        monkeypatch.setattr("framework.database.connection.health_check_database", db_down)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)

        resp = await readiness_check()
        assert resp.status_code == 503
        assert json.loads(resp.body) == {"ready": False, "reason": "database unavailable"}

    @pytest.mark.asyncio
    async def test_initialized_but_required_customer_toolkit_sandbox_down_is_not_ready(self, monkeypatch):
        from app.asgi import app, readiness_check

        async def db_ok():
            return True

        async def migrations_current():
            return True

        monkeypatch.setenv("CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER", "true")
        monkeypatch.setattr("framework.database.connection.health_check_database", db_ok)
        monkeypatch.setattr("framework.database.connection.check_migrations_current", migrations_current)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)
        monkeypatch.setattr(
            app.state,
            "customer_toolkit_sandbox",
            {"ready": False, "mode": "deno", "error": "deno unavailable"},
            raising=False,
        )

        resp = await readiness_check()

        assert resp.status_code == 503
        assert json.loads(resp.body) == {
            "ready": False,
            "reason": "customer toolkit sandbox unavailable",
            "sandbox": {"ready": False, "mode": "deno", "error": "deno unavailable"},
        }

    @pytest.mark.asyncio
    async def test_initialized_but_db_health_raises_sqlalchemy_error_is_not_ready(self, monkeypatch):
        from app.asgi import app, readiness_check

        async def db_down():
            raise SQLAlchemyError("connection pool unavailable")

        monkeypatch.setattr("framework.database.connection.health_check_database", db_down)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)

        resp = await readiness_check()
        assert resp.status_code == 503
        assert json.loads(resp.body) == {"ready": False, "reason": "database unavailable"}

    @pytest.mark.asyncio
    async def test_initialized_but_db_misconfiguration_propagates_not_masked(self, monkeypatch):
        """A config/capacity RuntimeError is a hard fault — it must surface, not
        be flattened into a transient "database unavailable" 503."""
        from app.asgi import app, readiness_check

        async def db_misconfigured():
            raise RuntimeError("DATABASE_URL environment variable is required but not set.")

        monkeypatch.setattr("framework.database.connection.health_check_database", db_misconfigured)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)

        with pytest.raises(RuntimeError, match="DATABASE_URL"):
            await readiness_check()

    @pytest.mark.asyncio
    async def test_initialized_but_startup_tenant_unready_is_not_ready(self, monkeypatch):
        from app.asgi import app, readiness_check

        async def db_ok():
            return True

        async def migrations_current():
            return True

        monkeypatch.setattr("framework.database.connection.health_check_database", db_ok)
        monkeypatch.setattr("framework.database.connection.check_migrations_current", migrations_current)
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
        from app.asgi import app, readiness_check

        async def db_ok():
            return True

        async def migrations_pending():
            return False

        monkeypatch.setattr("framework.database.connection.health_check_database", db_ok)
        monkeypatch.setattr("framework.database.connection.check_migrations_current", migrations_pending)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)

        resp = await readiness_check()
        assert resp.status_code == 503
        assert json.loads(resp.body) == {"ready": False, "reason": "pending migrations"}
