"""
Unit tests for full tenant separation.

Verifies that agent registry caches, tool state, and knowledge base
registries are properly scoped per-tenant and never leak across tenants.

No database required — all dependencies are mocked.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments

pytestmark = [pytest.mark.unit, pytest.mark.fast]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_agent(name: str, agent_id: str) -> Mock:
    """Create a mock Agent."""
    agent = Mock()
    agent.name = name
    agent._db_agent_id = agent_id
    agent.get_tools.return_value = []
    return agent


def _make_mock_tool(name: str) -> Mock:
    """Create a mock Tool."""
    tool = Mock()
    tool.name = name
    tool.id = f"tool-id-{name}"
    tool.description = f"Description of {name}"
    return tool


# ===========================================================================
# Phase 1: Tenant-Scoped Agent Registry Cache
# ===========================================================================


class TestDatabaseBackedRegistryTenantIsolation:
    """Verify DatabaseBackedRegistry caches are tenant-scoped."""

    @pytest.fixture
    def registry(self):
        from framework.agents.database_registry import DatabaseBackedRegistry

        return DatabaseBackedRegistry()

    @pytest.fixture
    def mock_db(self):
        """Mock database that returns different agents per tenant."""
        db = AsyncMock()
        db.health_check = AsyncMock(return_value=True)
        return db

    @pytest.mark.asyncio
    async def test_agent_cache_isolated_between_tenants(self, registry, mock_db):  # noqa: ARG002
        """Agents cached for tenant A must not be visible from tenant B's context."""
        from framework.bootstrap.tenant_bootstrap import BootstrapResult

        agent_a = _make_mock_agent("AgentA", "id-a")
        agent_b = _make_mock_agent("AgentB", "id-b")

        agents_a = [("id-a", "AgentA")]
        agents_b = [("id-b", "AgentB")]

        call_count = {"tenant": None}

        async def fake_get_database():
            db = AsyncMock()
            if call_count["tenant"] == "tenant_a":
                db.list_agent_identities = AsyncMock(return_value=agents_a)
            else:
                db.list_agent_identities = AsyncMock(return_value=agents_b)
            return db

        async def fake_create_from_db(agent_id, llm_service=None, **_kwargs):  # noqa: ARG001
            if agent_id == "id-a":
                return agent_a
            return agent_b

        with (
            patch("framework.agents.database_registry.get_database", fake_get_database),
            patch("framework.agents.database_registry.AgentFactory") as mock_factory,
            patch(
                "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
                new_callable=AsyncMock,
                return_value=BootstrapResult(),
            ),
        ):
            mock_factory.create_from_db = AsyncMock(side_effect=fake_create_from_db)

            # Initialize and cache an agent as tenant_a
            call_count["tenant"] = "tenant_a"
            with patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"):
                await registry._ensure_tenant_initialized()
                result_a = await registry.get_agent_by_id("id-a")
                assert result_a is agent_a

            # Switch to tenant_b — agent from tenant_a should NOT be in cache
            call_count["tenant"] = "tenant_b"
            with patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_b"):
                await registry._ensure_tenant_initialized()
                assert "id-a" not in registry._cache.get("tenant_b", {})

    @pytest.mark.asyncio
    async def test_managed_catalog_recovers_after_provisioning_without_runtime_writes(self, registry, monkeypatch):
        from framework.agents.registry_errors import TenantRegistryUnavailable

        db = AsyncMock()
        db.list_agent_identities.return_value = []
        bootstrap = AsyncMock(side_effect=AssertionError("requests cannot write the managed catalog"))
        monkeypatch.setattr("framework.agents.database_registry.AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED", False)
        monkeypatch.setattr("framework.agents.database_registry.get_database", AsyncMock(return_value=db))
        monkeypatch.setattr("framework.agents.database_registry.get_current_tenant", lambda: "tenant_a")
        monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", bootstrap)

        with pytest.raises(TenantRegistryUnavailable, match="Tenant catalog is missing active"):
            await registry.ensure_tenant_ready()

        db.list_agent_identities.return_value = [("persisted-main", "MainAgent"), ("bad-id", "")]
        with pytest.raises(TenantRegistryUnavailable, match="invalid agent identity"):
            await registry.ensure_tenant_ready()
        assert "tenant_a" not in registry._name_to_id_cache

        db.list_agent_identities.return_value = [("persisted-main", "MainAgent")]
        await asyncio.gather(registry.ensure_tenant_ready(), registry.ensure_tenant_ready())
        assert registry._name_to_id_cache["tenant_a"] == {"MainAgent": "persisted-main"}
        assert db.list_agent_identities.await_count == 3
        bootstrap.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tenant_bootstrap_error_propagates(self, registry):
        """Fatal tenant bootstrap failures must not silently seed a registry cache."""
        from framework.agents.registry_errors import TenantRegistryUnavailable
        from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapError

        db = AsyncMock()
        db.list_agent_identities = AsyncMock(return_value=[])
        bootstrap_error = TenantBootstrapError(BootstrapResult(errors=["agent upsert failed"]))

        async def fake_get_database():
            return db

        with (
            patch("framework.agents.database_registry.get_database", fake_get_database),
            patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"),
            patch(
                "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
                AsyncMock(side_effect=bootstrap_error),
            ),
            pytest.raises(TenantRegistryUnavailable) as exc_info,
        ):
            await registry._ensure_tenant_initialized()

        assert exc_info.value.__cause__ is bootstrap_error
        assert exc_info.value.to_details() == {"tenant": "tenant_a", "operation": "bootstrap_tenant"}
        db.list_agent_identities.assert_not_awaited()
        assert "tenant_a" not in registry._name_to_id_cache
        assert "tenant_a" not in registry._bootstrapped_tenants

    @pytest.mark.asyncio
    async def test_deferred_tenant_bootstrap_retries_after_registry_cache_population(self, registry):
        from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapDeferred

        db = AsyncMock()
        db.list_agent_identities = AsyncMock(return_value=[])
        bootstrap = AsyncMock(
            side_effect=[
                BootstrapResult(deferred=True, warnings=["catalog busy"]),
                BootstrapResult(),
            ]
        )

        async def fake_get_database():
            return db

        with (
            patch("framework.agents.database_registry.get_database", fake_get_database),
            patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"),
            patch("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", bootstrap),
        ):
            with pytest.raises(TenantBootstrapDeferred):
                await registry._ensure_tenant_initialized()
            assert "tenant_a" not in registry._name_to_id_cache
            assert "tenant_a" in registry._bootstrap_deferred_tenants
            assert "tenant_a" not in registry._bootstrapped_tenants

            with pytest.raises(TenantBootstrapDeferred):
                await registry._ensure_tenant_initialized()
            assert bootstrap.await_count == 1

            registry._bootstrap_retry_after["tenant_a"] = 0.0
            await registry._ensure_tenant_initialized()

        assert bootstrap.await_count == 2
        assert "tenant_a" not in registry._bootstrap_deferred_tenants
        assert "tenant_a" not in registry._bootstrap_retry_after
        assert "tenant_a" in registry._bootstrapped_tenants

    @pytest.mark.asyncio
    async def test_tenant_bootstrap_unexpected_error_propagates(self, registry):
        """Unexpected bootstrap failures must not be downgraded to a partial registry init."""
        from framework.agents.registry_errors import TenantRegistryUnavailable

        db = AsyncMock()
        db.list_agent_identities = AsyncMock(return_value=[])
        bootstrap_error = RuntimeError("tenant scope missing")

        async def fake_get_database():
            return db

        with (
            patch("framework.agents.database_registry.get_database", fake_get_database),
            patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"),
            patch(
                "framework.bootstrap.tenant_bootstrap.bootstrap_tenant",
                AsyncMock(side_effect=bootstrap_error),
            ),
            pytest.raises(TenantRegistryUnavailable) as exc_info,
        ):
            await registry._ensure_tenant_initialized()

        assert exc_info.value.__cause__ is bootstrap_error
        assert exc_info.value.to_details() == {"tenant": "tenant_a", "operation": "bootstrap_tenant"}
        db.list_agent_identities.assert_not_awaited()
        assert "tenant_a" not in registry._name_to_id_cache
        assert "tenant_a" not in registry._bootstrapped_tenants

    @pytest.mark.asyncio
    async def test_invalidate_cache_scoped_to_tenant(self, registry):
        """invalidate_cache() without global flag only clears current tenant."""

        agent_mock = _make_mock_agent("X", "x-id")
        registry._cache["tenant_a"] = {"x-id": agent_mock}
        registry._cache["tenant_b"] = {"y-id": agent_mock}
        registry._name_to_id_cache["tenant_a"] = {"AgentA": "id-a"}
        registry._name_to_id_cache["tenant_b"] = {"AgentB": "id-b"}

        with patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"):
            await registry.invalidate_cache()

        assert "tenant_a" not in registry._cache
        assert "y-id" in registry._cache["tenant_b"]
        assert "tenant_a" not in registry._name_to_id_cache
        assert "AgentB" in registry._name_to_id_cache["tenant_b"]

    @pytest.mark.asyncio
    async def test_invalidate_agent_cache_drops_tenant_name_index(self, registry):
        agent_mock = _make_mock_agent("X", "x-id")
        registry._cache["tenant_a"] = {"x-id": agent_mock, "other-id": agent_mock}
        registry._name_to_id_cache["tenant_a"] = {"AgentA": "x-id", "OtherAgent": "other-id"}

        with patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"):
            await registry.invalidate_cache("x-id")

        assert "x-id" not in registry._cache["tenant_a"]
        assert "other-id" in registry._cache["tenant_a"]
        assert "tenant_a" not in registry._name_to_id_cache

    @pytest.mark.asyncio
    async def test_invalidate_cache_global(self, registry):
        """invalidate_cache(global_invalidation=True) clears ALL tenants."""

        agent_mock = _make_mock_agent("X", "x-id")
        registry._cache["tenant_a"] = {"x-id": agent_mock}
        registry._cache["tenant_b"] = {"y-id": agent_mock}
        registry._name_to_id_cache["tenant_a"] = {"AgentA": "id-a"}
        registry._name_to_id_cache["tenant_b"] = {"AgentB": "id-b"}

        await registry.invalidate_cache(global_invalidation=True)
        assert len(registry._cache) == 0
        assert len(registry._name_to_id_cache) == 0


# ===========================================================================
# Phase 2: Tenant-Scoped Tool State
# ===========================================================================


class TestTenantToolState:
    """Verify TenantToolState loads and isolates per-tenant."""

    @pytest.fixture
    def tool_state(self):
        from framework.registry import TenantToolState

        return TenantToolState()

    @pytest.fixture(autouse=True)
    def _stub_tool_discovery(self, monkeypatch):
        monkeypatch.setattr(
            "framework.tools.discovery.import_tool_modules",
            lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
        )

    def test_user_tools_require_active_assignment(self, tool_state):
        """User-created tools are tenant-owned and only load for active assignment rows."""
        tool_a = _make_mock_tool("tool_a")
        tool_b = _make_mock_tool("tool_b")
        tool_unassigned = _make_mock_tool("tool_unassigned")

        tool_state._user_tools["tool_a"] = tool_a
        tool_state._user_tools["tool_b"] = tool_b
        tool_state._user_tools["tool_unassigned"] = tool_unassigned
        tool_state._tenant_active_assignments["tool_a"] = {"AgentA"}
        tool_state._tenant_active_assignments["tool_b"] = {"AgentB"}

        tools_for_a = tool_state._resolve_effective_tools_for_agent(
            "AgentA",
            code_tools={},
        )
        tool_names = {t.name for t in tools_for_a}
        assert "tool_a" in tool_names
        assert "tool_b" not in tool_names
        assert "tool_unassigned" not in tool_names

    def test_active_db_assignment_grants_code_tool_outside_decorator_default(self, tool_state):
        """Persisted assignment rows, not decorator defaults, govern runtime access."""
        tool_sf = _make_mock_tool("salesforce_query")
        code_tools = {"salesforce_query": tool_sf}

        tool_state._tenant_active_assignments["salesforce_query"] = {"MainAgent"}

        tools = tool_state._resolve_effective_tools_for_agent(
            "RecordsAgent",
            code_tools=code_tools,
        )
        assert not any(t.name == "salesforce_query" for t in tools)

        tools = tool_state._resolve_effective_tools_for_agent("MainAgent", code_tools=code_tools)
        assert any(t.name == "salesforce_query" for t in tools)

    def test_unscoped_system_tool_still_requires_persisted_assignment(self, tool_state):
        """Unscoped decorators seed all agents but do not bypass persisted state."""
        tool = _make_mock_tool("global_search")
        code_tools = {"global_search": tool}
        tool_state._tenant_active_assignments["global_search"] = {"MainAgent"}

        tools = tool_state._resolve_effective_tools_for_agent(
            "RecordsAgent",
            code_tools=code_tools,
        )

        assert not any(t.name == "global_search" for t in tools)

    def test_inactive_db_assignment_does_not_grant_decorator_target(self, tool_state):
        """An inactive row is absent from the runtime's active assignment set."""
        tool_sf = _make_mock_tool("salesforce_query")
        code_tools = {"salesforce_query": tool_sf}

        tools = tool_state._resolve_effective_tools_for_agent(
            "RecordsAgent",
            code_tools=code_tools,
        )

        assert not any(t.name == "salesforce_query" for t in tools)

    def test_invalidate_resets_loaded_flag(self, tool_state):
        """invalidate() resets _loaded so ensure_loaded() re-reads from DB."""
        tool_state._loaded = True
        tool_state._system_tool_sync_complete = True
        tool_state._tenant_active_assignments["tool_x"] = {"AgentA"}
        tool_state._user_tools["user_tool"] = _make_mock_tool("user_tool")

        tool_state.invalidate()

        assert tool_state._loaded is False
        assert tool_state._system_tool_sync_complete is False
        assert len(tool_state._tenant_active_assignments) == 0
        assert len(tool_state._user_tools) == 0

    @pytest.mark.asyncio
    async def test_load_tool_assignments_from_db_replaces_stale_targets(self, tool_state, monkeypatch):
        """Reloading assignments rebuilds the map instead of retaining pruned rows."""

        class _Db:
            pass

        async def fake_get_active_agent_tool_assignments(_db):
            return {
                "agent-b": ActiveAgentToolAssignments(
                    agent_id="agent-b",
                    agent_name="AgentB",
                    tool_fingerprints=(("tool_x", ""),),
                )
            }

        monkeypatch.setattr(
            "framework.registry.get_active_agent_tool_assignments",
            fake_get_active_agent_tool_assignments,
        )

        tool_state._tenant_active_assignments["tool_x"] = {"AgentA"}

        count = await tool_state._load_tool_assignments_from_db(_Db())

        assert count == 1
        assert tool_state._tenant_active_assignments == {"tool_x": {"AgentB"}}

    @pytest.mark.asyncio
    async def test_ensure_loaded_uses_sync_populated_assignments(self, tool_state, monkeypatch):
        """Decorator sync should converge and load assignments before runtime reads them."""
        sync_calls = 0

        class _Db:
            async_session_factory = object()

        async def fake_get_database():
            return _Db()

        async def fake_sync(_db, *, raise_on_error=True):
            nonlocal sync_calls
            assert raise_on_error is True
            sync_calls += 1
            tool_state._tenant_active_assignments["synced_tool"].add("MainAgent")
            return 1

        async def fake_list_tools(**_kwargs):
            return []

        monkeypatch.setattr("framework.database.connection.get_database", fake_get_database)
        monkeypatch.setattr(tool_state, "sync_system_tools_to_db", fake_sync)

        from framework.services.tool_service import ToolService

        monkeypatch.setattr(ToolService, "list_tools", fake_list_tools)

        await tool_state.ensure_loaded()
        await tool_state.ensure_loaded()

        assert sync_calls == 1
        assert tool_state._loaded is True
        assert tool_state._tenant_active_assignments == {"synced_tool": {"MainAgent"}}

    @pytest.mark.asyncio
    async def test_managed_catalog_loads_saved_tool_assignments_without_sync(self, tool_state, monkeypatch):
        from framework.services.tool_service import ToolService

        db = SimpleNamespace(async_session_factory=object())
        sync = AsyncMock(side_effect=AssertionError("a cold tool read cannot write the managed catalog"))
        assignments = AsyncMock(
            return_value={
                "agent-a": ActiveAgentToolAssignments(
                    agent_id="agent-a", agent_name="MainAgent", tool_fingerprints=(("saved_tool", ""),)
                )
            }
        )
        monkeypatch.setattr("framework.registry.AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED", False)
        monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=db))
        monkeypatch.setattr("framework.registry.get_active_agent_tool_assignments", assignments)
        monkeypatch.setattr(tool_state, "sync_system_tools_to_db", sync)
        monkeypatch.setattr(ToolService, "list_tools", AsyncMock(return_value=[]))

        await asyncio.gather(tool_state.ensure_loaded(), tool_state.ensure_loaded())
        assert tool_state._tenant_active_assignments == {"saved_tool": {"MainAgent"}}
        assignments.assert_awaited_once_with(db)
        sync.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ensure_loaded_skips_completed_decorator_sync(self, tool_state, monkeypatch):
        """Bootstrap convergence is not repeated when lazy loading follows it."""
        tool_state._system_tool_sync_complete = True
        tool_state._tenant_active_assignments["synced_tool"].add("MainAgent")

        class _Db:
            async_session_factory = object()

        async def fake_get_database():
            return _Db()

        async def unexpected_sync(*_args, **_kwargs):
            raise AssertionError("completed decorator sync must not run twice")

        async def fake_list_tools(**_kwargs):
            return []

        monkeypatch.setattr("framework.database.connection.get_database", fake_get_database)
        monkeypatch.setattr(tool_state, "sync_system_tools_to_db", unexpected_sync)

        from framework.services.tool_service import ToolService

        monkeypatch.setattr(ToolService, "list_tools", fake_list_tools)

        await tool_state.ensure_loaded()

        assert tool_state._loaded is True
        assert tool_state._tenant_active_assignments == {"synced_tool": {"MainAgent"}}

    @pytest.mark.asyncio
    async def test_ensure_system_tools_synced_coalesces_concurrent_calls(self, tool_state, monkeypatch):
        """Concurrent cold catalog reads share one tenant convergence pass."""
        sync_started = asyncio.Event()
        release_sync = asyncio.Event()
        sync_calls = 0

        async def fake_sync(_db, *, raise_on_error=True):
            nonlocal sync_calls
            assert raise_on_error is False
            sync_calls += 1
            sync_started.set()
            await release_sync.wait()
            tool_state._system_tool_sync_complete = True
            return 1

        monkeypatch.setattr(tool_state, "sync_system_tools_to_db", fake_sync)

        first = asyncio.create_task(tool_state.ensure_system_tools_synced(object(), raise_on_error=False))
        await sync_started.wait()
        second = asyncio.create_task(tool_state.ensure_system_tools_synced(object(), raise_on_error=False))
        release_sync.set()

        assert await asyncio.gather(first, second) == [1, 0]
        assert sync_calls == 1

    def test_resolve_effective_tools_for_agent_respects_global_system_tool_disable(self, tool_state):
        """A disabled tools row is the runtime ceiling even when decorators target an agent."""
        active_tool = _make_mock_tool("active_tool")
        disabled_tool = _make_mock_tool("disabled_tool")
        tool_state._tenant_active_assignments["active_tool"] = {"MainAgent"}

        tools = tool_state._resolve_effective_tools_for_agent(
            "MainAgent",
            code_tools={"active_tool": active_tool, "disabled_tool": disabled_tool},
        )

        assert [tool.name for tool in tools] == ["active_tool"]

    @pytest.mark.asyncio
    async def test_explicit_decorator_sync_raises_while_lazy_sync_degrades(self, tool_state, monkeypatch):
        """Bootstrap should see sync failures, while lazy tenant loading stays best-effort."""
        from framework.registry import tool_registry

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, *_args, **_kwargs):
                raise RuntimeError("database unavailable")

        class _Db:
            def async_session_factory(self):
                return _Session()

        from agents import tool_defaults

        monkeypatch.setattr(
            tool_defaults,
            "SYSTEM_AGENT_TOOL_DEFAULTS",
            {"MainAgent": frozenset({"sync_failure_tool"})},
        )
        with tool_registry._lock:
            original_tools = dict(tool_registry._tools_by_name)
            tool_registry._tools_by_name.clear()
            tool_registry._tools_by_name["sync_failure_tool"] = _make_mock_tool("sync_failure_tool")

        try:
            with pytest.raises(RuntimeError, match="database unavailable"):
                await tool_state.sync_system_tools_to_db(_Db())

            assert await tool_state.sync_system_tools_to_db(_Db(), raise_on_error=False) == 0
        finally:
            with tool_registry._lock:
                tool_registry._tools_by_name.clear()
                tool_registry._tools_by_name.update(original_tools)


class TestGlobalToolRegistryTenantState:
    """Verify GlobalToolRegistry manages per-tenant TenantToolState."""

    @pytest.fixture
    def tool_registry(self):
        from framework.registry import GlobalToolRegistry

        return GlobalToolRegistry()

    @pytest.mark.asyncio
    async def test_get_tenant_state_creates_per_tenant(self, tool_registry):
        """Each tenant gets its own TenantToolState."""

        async def fake_get_database():
            db = AsyncMock()
            db.async_session_factory = None
            return db

        with (
            patch("framework.registry.get_current_tenant", return_value="tenant_a"),
            patch("framework.database.connection.get_database", fake_get_database),
        ):
            state_a = await tool_registry.get_tenant_state()

        with (
            patch("framework.registry.get_current_tenant", return_value="tenant_b"),
            patch("framework.database.connection.get_database", fake_get_database),
        ):
            state_b = await tool_registry.get_tenant_state()

        assert state_a is not state_b
        assert "tenant_a" in tool_registry._tenant_states
        assert "tenant_b" in tool_registry._tenant_states

    @pytest.mark.asyncio
    async def test_managed_catalog_only_allows_explicit_tool_sync(self, tool_registry, monkeypatch):
        from framework.registry import TenantToolState

        db = object()
        sync = AsyncMock(return_value=2)
        monkeypatch.setattr("framework.registry.AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED", False)
        monkeypatch.setattr(TenantToolState, "sync_system_tools_to_db", sync)

        assert await tool_registry.ensure_system_tools_synced_to_db(db, raise_on_error=False) == 0
        sync.assert_not_awaited()
        assert await tool_registry.sync_system_tools_to_db(db) == 2
        sync.assert_awaited_once_with(db, raise_on_error=True)

    def test_invalidate_tenant_state_scoped_vs_global(self, tool_registry):
        """invalidate_tenant_state() scoped to current tenant; global clears all."""
        from framework.registry import TenantToolState

        state_a = TenantToolState()
        state_a._loaded = True
        state_b = TenantToolState()
        state_b._loaded = True
        tool_registry._tenant_states["tenant_a"] = state_a
        tool_registry._tenant_states["tenant_b"] = state_b

        with patch("framework.registry.get_current_tenant", return_value="tenant_a"):
            tool_registry.invalidate_tenant_state()

        assert "tenant_a" not in tool_registry._tenant_states
        assert "tenant_b" in tool_registry._tenant_states

        tool_registry._tenant_states["tenant_a"] = TenantToolState()
        tool_registry.invalidate_tenant_state(global_invalidation=True)
        assert len(tool_registry._tenant_states) == 0

    def test_idempotent_registration_has_no_consumer_state(self, tool_registry):
        scoped_tool = _make_mock_tool("scoped_tool")
        global_tool = _make_mock_tool("scoped_tool")

        tool_registry.register_tool(scoped_tool)
        tool_registry.register_tool(global_tool)

        assert tool_registry.get_tool("scoped_tool") is scoped_tool

    def test_internal_reflection_capability_is_not_a_catalog_definition(self, tool_registry):
        from tools.internal.reflection import get_reflection_tool

        reflection = get_reflection_tool()

        assert reflection.name == "reflection"
        assert tool_registry.get_tool("reflection") is None
        assert tool_registry._code_tool_snapshot() == {}


# ===========================================================================
# Phase 3: Tenant-Scoped Knowledge Bases
# ===========================================================================


class TestKnowledgeBaseTenantIsolation:
    """Verify kb_registry tenant-scoped registries work correctly."""

    @pytest.fixture(autouse=True)
    def clean_kb_registry(self):
        """Clear kb_registry storage before/after each test."""
        from framework.knowledge import kb_registry

        kb_registry._knowledge_bases.clear()
        kb_registry._name_to_id.clear()
        yield
        kb_registry._knowledge_bases.clear()
        kb_registry._name_to_id.clear()

    def _make_mock_kb(self, name: str, kb_id: str) -> Mock:
        """Create a minimal mock KnowledgeBase."""
        kb = Mock()
        kb.id = kb_id
        kb.name = name
        kb.initialize = AsyncMock()
        return kb

    @pytest.mark.asyncio
    async def test_register_scoped_to_tenant(self):
        """KBs registered under tenant A are not visible from tenant B."""
        from framework.knowledge import kb_registry

        kb_a = self._make_mock_kb("docs", "kb-a")
        kb_b = self._make_mock_kb("docs", "kb-b")

        with patch(
            "framework.knowledge.kb_registry._tenant_key",
            return_value="tenant_a",
        ):
            await kb_registry.register(kb_a, auto_initialize=False)
            assert kb_registry.get_by_name("docs") is kb_a

        with patch(
            "framework.knowledge.kb_registry._tenant_key",
            return_value="tenant_b",
        ):
            assert kb_registry.get_by_name("docs") is None

            await kb_registry.register(kb_b, auto_initialize=False)
            assert kb_registry.get_by_name("docs") is kb_b

        with patch(
            "framework.knowledge.kb_registry._tenant_key",
            return_value="tenant_a",
        ):
            assert kb_registry.get_by_name("docs") is kb_a

    def test_clear_scoped_to_tenant(self):
        from framework.knowledge import kb_registry

        kb_registry._knowledge_bases["tenant_a"] = {"kb-a": Mock()}
        kb_registry._knowledge_bases["tenant_b"] = {"kb-b": Mock()}
        kb_registry._name_to_id["tenant_a"] = {"A": "kb-a"}
        kb_registry._name_to_id["tenant_b"] = {"B": "kb-b"}

        with patch(
            "framework.knowledge.kb_registry._tenant_key",
            return_value="tenant_a",
        ):
            kb_registry.clear()

        assert "tenant_a" not in kb_registry._knowledge_bases
        assert "tenant_a" not in kb_registry._name_to_id
        assert "kb-b" in kb_registry._knowledge_bases["tenant_b"]

    def test_clear_global(self):
        from framework.knowledge import kb_registry

        kb_registry._knowledge_bases["tenant_a"] = {"kb-a": Mock()}
        kb_registry._knowledge_bases["tenant_b"] = {"kb-b": Mock()}

        kb_registry.clear(global_clear=True)
        assert len(kb_registry._knowledge_bases) == 0
        assert len(kb_registry._name_to_id) == 0


# ===========================================================================
# Phase 4: Tenant-Agnostic Startup
# ===========================================================================


class TestTenantAgnosticStartup:
    """Verify Application.startup() works with and without TENANT env var."""

    @pytest.mark.asyncio
    async def test_startup_without_tenant_succeeds(self):
        """App should start without TENANT env var — no DB, no pre-warming."""
        from framework.bootstrap.startup import Application

        app = Application()

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("framework.agents.agent_factory.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations"),
            patch("framework.content_validation.validate_and_summarize"),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
            patch.object(app, "_validate_composed_registries"),
        ):
            mock_factory.list_implementations.return_value = {}

            await app.startup()

            assert app.is_initialized()
            assert app.main_agent is None
            assert app.startup_tenant_readiness() == {}
            assert app.registry is not None

    @pytest.mark.asyncio
    async def test_startup_without_database_fails_in_production(self):
        """Production startup must fail fast when no database configuration exists."""
        from framework.bootstrap.startup import Application

        app = Application()

        with (
            patch.dict("os.environ", {"ENVIRONMENT": "prod"}, clear=True),
            pytest.raises(RuntimeError, match="Database configuration is required"),
        ):
            await app.startup()

    @pytest.mark.asyncio
    async def test_startup_without_database_allows_explicit_docs_mode(self):
        """Operators can intentionally boot docs/local mode without a database."""
        from framework.bootstrap.startup import Application

        app = Application()

        with (
            patch.dict(
                "os.environ",
                {"ENVIRONMENT": "prod", "AGENTFLOW_ALLOW_NO_DATABASE": "true"},
                clear=True,
            ),
            patch("framework.agents.agent_factory.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations"),
            patch("framework.content_validation.validate_and_summarize"),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
            patch.object(app, "_validate_composed_registries"),
        ):
            mock_factory.list_implementations.return_value = {}

            await app.startup()

            assert app.is_initialized()
            assert app.registry is not None

    @pytest.mark.asyncio
    async def test_startup_fails_when_configured_startup_tenant_is_unready(self):
        """A configured startup tenant is required, so prewarm failure must fail startup."""
        from framework.bootstrap.startup import Application

        app = Application()

        async def record_unready_tenant(tenant_name: str) -> None:
            app._record_tenant_unready(tenant_name, "database health check failed")

        with (
            patch.dict(
                "os.environ",
                {
                    "DATABASE_URL": "postgresql+asyncpg://user:pass@localhost:5432/agentflow",
                    "TENANT": "agentflow",
                },
                clear=True,
            ),
            patch("framework.agents.agent_factory.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations"),
            patch("framework.content_validation.validate_and_summarize"),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
            patch.object(app, "_validate_composed_registries"),
            patch.object(app, "_prewarm_tenant", side_effect=record_unready_tenant),
            pytest.raises(RuntimeError, match=r"Startup tenant pre-warming failed: agentflow"),
        ):
            mock_factory.list_implementations.return_value = {}

            await app.startup()

        assert not app.is_initialized()
        assert app.startup_tenant_readiness() == {
            "agentflow": {
                "ready": False,
                "reason": "database health check failed",
            }
        }

    @pytest.mark.asyncio
    async def test_startup_calls_content_validator_after_agent_registration(self):
        """Phase 1 must register agent implementations BEFORE content validation,
        otherwise ``_validate_targeting`` would warn on every block since no
        agents would be known yet."""
        from framework.bootstrap.startup import Application

        app = Application()
        call_order: list[str] = []

        def _track_register():
            call_order.append("register_agent_implementations")

        def _track_validate(*, strict: bool):
            call_order.append("validate_and_summarize")

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("framework.agents.agent_factory.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations", side_effect=_track_register),
            patch("framework.content_validation.validate_and_summarize", side_effect=_track_validate),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
            patch.object(app, "_validate_composed_registries"),
        ):
            mock_factory.list_implementations.return_value = {}

            await app.startup()

        assert call_order == ["register_agent_implementations", "validate_and_summarize"]


# ===========================================================================
# Cross-cutting: Backward Compatibility
# ===========================================================================


class TestBackwardCompatibility:
    """Verify single-tenant deployments (using _default) still work."""

    def test_default_tenant_fallback(self):
        """When no tenant is set, _default is used consistently."""
        from framework.agents.database_registry import DatabaseBackedRegistry

        reg = DatabaseBackedRegistry()
        with patch("framework.agents.database_registry.get_current_tenant", return_value=None):
            assert reg._tenant_key() == "_default"

    @pytest.mark.asyncio
    async def test_invalidate_cache_with_agent_id_backward_compat(self):
        """Calling invalidate_cache(agent_id) (old positional arg) still works."""
        from framework.agents.database_registry import DatabaseBackedRegistry

        reg = DatabaseBackedRegistry()
        agent_mock = _make_mock_agent("X", "x-id")
        reg._cache["_default"] = {
            "x-id": agent_mock,
            "y-id": agent_mock,
        }

        with patch("framework.agents.database_registry.get_current_tenant", return_value=None):
            await reg.invalidate_cache("x-id")

        assert "x-id" not in reg._cache["_default"]
        assert "y-id" in reg._cache["_default"]
