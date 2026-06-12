"""Cold-start latency hardening (audit findings H9 + H10).

H9: the agent registry cache is change-driven — a constructed agent graph
is reused until its row's ``updated_at`` changes, NOT until a fixed
wall-clock timer expires. The expensive recursive ``create_from_db``
rebuild must only happen on a real config change.

H10: ``/ready`` must report not-ready until the application has finished
its lazy bootstrap, so the ALB does not route the first chat request to a
replica that would pay the full agent-graph bootstrap on the hot path.

These exercise the real registry / endpoint code; only the database I/O
boundary is faked (the established pattern in
``tests/unit/framework/test_sub_agent_factory_loading.py``).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError

from framework.models.agent_models import AgentConfig

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def disable_customer_toolkit_wasm_gate_by_default(monkeypatch):
    monkeypatch.setenv("CUSTOMER_TOOLKITS_REQUIRE_WASM", "false")


class _FakeDB:
    """Minimal DB stand-in for the registry's read path."""

    def __init__(self, config: AgentConfig):
        self._config = config

    async def health_check(self) -> bool:
        return True

    async def list_agents(self, *args, **kwargs):
        return [self._config]

    async def get_agent(self, agent_id: str):
        if agent_id != self._config.id:
            return None
        return self._config

    async def get_agent_by_name(self, name: str):
        if name != self._config.name:
            return None
        return self._config


def _make_config(agent_id: str, updated_at: datetime) -> AgentConfig:
    return AgentConfig(
        id=agent_id,
        name="DiamondAgent",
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
# H9 — change-driven agent-cache invalidation
# ===========================================================================


class TestChangeDrivenAgentCache:
    @pytest.fixture
    def registry(self):
        from framework.agents.database_registry import DatabaseBackedRegistry

        return DatabaseBackedRegistry()

    @pytest.mark.asyncio
    async def test_cache_reused_until_config_changes_not_on_a_timer(self, registry, monkeypatch):
        """A cached agent is reused across requests with no rebuild; it is
        only rebuilt when the row's ``updated_at`` changes — never because
        a wall-clock timer elapsed."""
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

        # Many subsequent reads with the SAME updated_at — no rebuild, even
        # though arbitrary time has passed (a fixed-TTL cache would expire).
        for _ in range(10):
            again = await registry.get_agent_by_id("agent-x")
            assert again is first
        assert build_calls == ["agent-x"], "unchanged config must never trigger a rebuild"

        # Simulate a config change: the row's updated_at advances.
        db._config = _make_config("agent-x", t0 + timedelta(seconds=1))

        rebuilt = await registry.get_agent_by_id("agent-x")
        assert build_calls == ["agent-x", "agent-x"], "a changed updated_at must trigger exactly one rebuild"
        assert rebuilt is not first

        # And then it's stable again at the new version.
        once_more = await registry.get_agent_by_id("agent-x")
        assert once_more is rebuilt
        assert build_calls == ["agent-x", "agent-x"]

    @pytest.mark.asyncio
    async def test_deleted_row_evicts_cache(self, registry, monkeypatch):
        """If the agent row disappears, the stale cache entry is dropped and
        the lookup returns None instead of serving a deleted agent."""
        config = _make_config("agent-x", datetime(2026, 5, 16, 12, 0, 0))
        db = _FakeDB(config)

        async def fake_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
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

        monkeypatch.setenv("CUSTOMER_TOOLKITS_REQUIRE_WASM", "true")
        monkeypatch.setattr("framework.database.connection.health_check_database", db_ok)
        monkeypatch.setattr("framework.database.connection.check_migrations_current", migrations_current)
        monkeypatch.setattr(app.state, "application", _App(initialized=True), raising=False)
        monkeypatch.setattr(
            app.state,
            "customer_toolkit_sandbox",
            {"ready": False, "mode": "wasm", "error": "wasm unavailable"},
            raising=False,
        )

        resp = await readiness_check()

        assert resp.status_code == 503
        assert json.loads(resp.body) == {
            "ready": False,
            "reason": "customer toolkit sandbox unavailable",
            "sandbox": {"ready": False, "mode": "wasm", "error": "wasm unavailable"},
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
