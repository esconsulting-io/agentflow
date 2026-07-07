"""
Unit tests for full tenant separation.

Verifies that agent registry caches, tool state, and knowledge base
registries are properly scoped per-tenant and never leak across tenants.

No database required — all dependencies are mocked.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_agent_config(name: str, agent_id: str) -> Mock:
    """Create a mock AgentConfig."""
    cfg = Mock()
    cfg.name = name
    cfg.id = agent_id
    cfg.is_system_agent = True
    cfg.is_active = True
    return cfg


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

        agent_a = _make_mock_agent("AgentA", "id-a")
        agent_b = _make_mock_agent("AgentB", "id-b")

        agents_a = [_make_agent_config("AgentA", "id-a")]
        agents_b = [_make_agent_config("AgentB", "id-b")]

        call_count = {"tenant": None}

        async def fake_get_database():
            db = AsyncMock()
            if call_count["tenant"] == "tenant_a":
                db.list_agents = AsyncMock(return_value=agents_a)
            else:
                db.list_agents = AsyncMock(return_value=agents_b)
            return db

        async def fake_create_from_db(agent_id, llm_service=None):  # noqa: ARG001
            if agent_id == "id-a":
                return agent_a
            return agent_b

        with (
            patch("framework.agents.database_registry.get_database", fake_get_database),
            patch("framework.agents.database_registry.AgentFactory") as mock_factory,
            patch("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", new_callable=AsyncMock),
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
    async def test_tenant_bootstrap_error_propagates(self, registry):
        """Fatal tenant bootstrap failures must not silently seed a registry cache."""
        from framework.agents.registry_errors import TenantRegistryUnavailable
        from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapError

        db = AsyncMock()
        db.list_agents = AsyncMock(return_value=[])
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
        db.list_agents.assert_not_awaited()
        assert "tenant_a" not in registry._name_to_id_cache
        assert "tenant_a" not in registry._bootstrapped_tenants

    @pytest.mark.asyncio
    async def test_tenant_bootstrap_unexpected_error_propagates(self, registry):
        """Unexpected bootstrap failures must not be downgraded to a partial registry init."""
        from framework.agents.registry_errors import TenantRegistryUnavailable

        db = AsyncMock()
        db.list_agents = AsyncMock(return_value=[])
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
        db.list_agents.assert_not_awaited()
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
            decorator_targets_by_tool={},
        )
        tool_names = {t.name for t in tools_for_a}
        assert "tool_a" in tool_names
        assert "tool_b" not in tool_names
        assert "tool_unassigned" not in tool_names

    def test_db_assignment_does_not_extend_decorator_targets(self, tool_state):
        """System tool placement is code-owned; tenant rows can disable, not retarget."""
        tool_sf = _make_mock_tool("salesforce_query")
        code_tools = {"salesforce_query": tool_sf}

        decorator_declared_targets = {"salesforce_query": {"RecordsAgent"}}
        tool_state._tenant_active_assignments["salesforce_query"] = {"MainAgent"}

        tools = tool_state._resolve_effective_tools_for_agent(
            "RecordsAgent",
            code_tools=code_tools,
            decorator_targets_by_tool=decorator_declared_targets,
        )
        assert any(t.name == "salesforce_query" for t in tools)

        for agent_name in ("MainAgent", "OtherAgent"):
            tools = tool_state._resolve_effective_tools_for_agent(
                agent_name,
                code_tools=code_tools,
                decorator_targets_by_tool=decorator_declared_targets,
            )
            assert not any(t.name == "salesforce_query" for t in tools)

    def test_db_assignment_does_not_restrict_unscoped_system_tools(self, tool_state):
        """A global system tool remains global unless an explicit inactive row disables it for an agent."""
        tool = _make_mock_tool("global_search")
        code_tools = {"global_search": tool}
        tool_state._tenant_active_assignments["global_search"] = {"MainAgent"}

        tools = tool_state._resolve_effective_tools_for_agent(
            "RecordsAgent",
            code_tools=code_tools,
            decorator_targets_by_tool={},
        )

        assert any(t.name == "global_search" for t in tools)

        tool_state._tenant_disabled_assignments["global_search"] = {"RecordsAgent"}
        tools = tool_state._resolve_effective_tools_for_agent(
            "RecordsAgent",
            code_tools=code_tools,
            decorator_targets_by_tool={},
        )
        assert not any(t.name == "global_search" for t in tools)

    def test_disabled_db_assignment_overrides_decorator_target(self, tool_state):
        """Explicitly disabled rows are a hard ceiling over decorator targets."""
        tool_sf = _make_mock_tool("salesforce_query")
        code_tools = {"salesforce_query": tool_sf}
        decorator_declared_targets = {"salesforce_query": {"RecordsAgent"}}
        tool_state._tenant_disabled_assignments["salesforce_query"] = {"RecordsAgent"}

        tools = tool_state._resolve_effective_tools_for_agent(
            "RecordsAgent",
            code_tools=code_tools,
            decorator_targets_by_tool=decorator_declared_targets,
        )

        assert not any(t.name == "salesforce_query" for t in tools)

    def test_invalidate_resets_loaded_flag(self, tool_state):
        """invalidate() resets _loaded so ensure_loaded() re-reads from DB."""
        tool_state._loaded = True
        tool_state._tenant_active_assignments["tool_x"] = {"AgentA"}
        tool_state._user_tools["user_tool"] = _make_mock_tool("user_tool")

        tool_state.invalidate()

        assert tool_state._loaded is False
        assert len(tool_state._tenant_active_assignments) == 0
        assert len(tool_state._tenant_disabled_assignments) == 0
        assert tool_state._active_system_tool_names is None
        assert len(tool_state._user_tools) == 0

    @pytest.mark.asyncio
    async def test_load_tool_assignments_from_db_replaces_stale_targets(self, tool_state):
        """Reloading assignments rebuilds the map instead of retaining pruned rows."""

        class _Result:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

        class _Session:
            def __init__(self):
                self.calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, *_args, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    return _Result([SimpleNamespace(name="tool_x")])
                return _Result([SimpleNamespace(tool_name="tool_x", agent_name="AgentB", is_active=True)])

        class _Db:
            def async_session_factory(self):
                return _Session()

        tool_state._tenant_active_assignments["tool_x"] = {"AgentA"}

        count = await tool_state._load_tool_assignments_from_db(_Db())

        assert count == 1
        assert tool_state._tenant_active_assignments == {"tool_x": {"AgentB"}}
        assert tool_state._active_system_tool_names == {"tool_x"}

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
            tool_state._active_system_tool_names = {"synced_tool"}
            tool_state._tenant_active_assignments["synced_tool"].add("MainAgent")
            return 1

        async def fail_assignment_load(_db):
            raise AssertionError("assignment load should be handled by sync")

        async def fake_list_tools(**_kwargs):
            return []

        monkeypatch.setattr("framework.database.connection.get_database", fake_get_database)
        monkeypatch.setattr(tool_state, "sync_decorator_targets_to_db", fake_sync)
        monkeypatch.setattr(tool_state, "_load_tool_assignments_from_db", fail_assignment_load)

        from framework.services.tool_service import ToolService

        monkeypatch.setattr(ToolService, "list_tools", fake_list_tools)

        await tool_state.ensure_loaded()

        assert sync_calls == 1
        assert tool_state._loaded is True
        assert tool_state._active_system_tool_names == {"synced_tool"}
        assert tool_state._tenant_active_assignments == {"synced_tool": {"MainAgent"}}

    def test_resolve_effective_tools_for_agent_respects_global_system_tool_disable(self, tool_state):
        """A disabled tools row is the runtime ceiling even when decorators target an agent."""
        active_tool = _make_mock_tool("active_tool")
        disabled_tool = _make_mock_tool("disabled_tool")
        tool_state._active_system_tool_names = {"active_tool"}

        tools = tool_state._resolve_effective_tools_for_agent(
            "MainAgent",
            code_tools={"active_tool": active_tool, "disabled_tool": disabled_tool},
            decorator_targets_by_tool={"active_tool": {"MainAgent"}, "disabled_tool": {"MainAgent"}},
        )

        assert [tool.name for tool in tools] == ["active_tool"]

    @pytest.mark.asyncio
    async def test_explicit_decorator_sync_raises_while_lazy_sync_degrades(self, tool_state):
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

        with tool_registry._lock:
            original_tools = dict(tool_registry._tools_by_name)
            original_targets = {
                name: set(targets) for name, targets in tool_registry._decorator_declared_targets.items()
            }
            tool_registry._tools_by_name.clear()
            tool_registry._tools_by_name["sync_failure_tool"] = _make_mock_tool("sync_failure_tool")
            tool_registry._decorator_declared_targets.clear()

        try:
            with pytest.raises(RuntimeError, match="database unavailable"):
                await tool_state.sync_decorator_targets_to_db(_Db())

            assert await tool_state.sync_decorator_targets_to_db(_Db(), raise_on_error=False) == 0
        finally:
            with tool_registry._lock:
                tool_registry._tools_by_name.clear()
                tool_registry._tools_by_name.update(original_tools)
                tool_registry._decorator_declared_targets.clear()
                tool_registry._decorator_declared_targets.update(original_targets)

    @pytest.mark.asyncio
    async def test_decorator_sync_preserves_explicit_inactive_assignment(self, tool_state):
        """Code-declared tool targets recover sync-pruned rows but preserve explicit inactive conflicts."""
        from framework.registry import tool_registry

        class _Result:
            def __init__(self, rows=None, rowcount=0):
                self._rows = rows or []
                self.rowcount = rowcount

            def fetchall(self):
                return self._rows

        class _Session:
            def __init__(self):
                self.executions: list[tuple[str, dict | None]] = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, statement, params=None):
                sql = str(statement)
                self.executions.append((sql, params))
                if "SELECT name FROM tools" in sql and "NOT (name = ANY" not in sql:
                    return _Result(rows=[SimpleNamespace(name="sync_tool")])
                if "SELECT id, name FROM agents" in sql:
                    return _Result(rows=[SimpleNamespace(id="agent-main", name="MainAgent")])
                if "SELECT at.tool_name" in sql:
                    return _Result(rows=[])
                if "SELECT name FROM tools" in sql and "NOT (name = ANY" in sql:
                    return _Result(rows=[])
                return _Result(rowcount=1)

            async def commit(self):
                return None

        class _Db:
            def __init__(self):
                self.session = _Session()

            def async_session_factory(self):
                return self.session

        tool = _make_mock_tool("sync_tool")
        tool.auth = None
        tool.supports_async = False
        tool.approval_config = None
        db = _Db()

        with tool_registry._lock:
            original_tools = dict(tool_registry._tools_by_name)
            original_targets = {
                name: set(targets) for name, targets in tool_registry._decorator_declared_targets.items()
            }
            tool_registry._tools_by_name.clear()
            tool_registry._tools_by_name["sync_tool"] = tool
            tool_registry._decorator_declared_targets.clear()
            tool_registry._decorator_declared_targets["sync_tool"] = {"MainAgent"}

        try:
            await tool_state.sync_decorator_targets_to_db(db)
        finally:
            with tool_registry._lock:
                tool_registry._tools_by_name.clear()
                tool_registry._tools_by_name.update(original_tools)
                tool_registry._decorator_declared_targets.clear()
                tool_registry._decorator_declared_targets.update(original_targets)

        agent_tool_inserts = [sql for sql, _ in db.session.executions if "INSERT INTO agent_tools" in sql]
        assert agent_tool_inserts
        assert "VALUES (:agent_id, :tool_name, '{}'::jsonb, true)" in agent_tool_inserts[0]
        assert "ON CONFLICT (agent_id, tool_name) DO UPDATE SET" in agent_tool_inserts[0]
        assert "agent_tools.config->>'disabled_reason'" in agent_tool_inserts[0]
        assert "IN ('moved_from_decorator_target', 'removed_from_code')" in agent_tool_inserts[0]
        assert "ELSE agent_tools.is_active" in agent_tool_inserts[0]
        tool_upserts = [sql for sql, _ in db.session.executions if "ON CONFLICT (name) DO UPDATE SET" in sql]
        assert tool_upserts
        assert "tools.configuration->>'disabled_reason' = 'removed_from_code'" in tool_upserts[0]
        assert "ELSE tools.is_active" in tool_upserts[0]

    @pytest.mark.asyncio
    async def test_decorator_sync_expands_role_targets_from_registered_and_db_sub_agents(self, tool_state, monkeypatch):
        """Role-targeted system tools follow registered sub-agent classes and DB parent links."""
        from framework.agents.agent_factory import AgentFactory
        from framework.agents.sub_agent import SubAgent
        from framework.models.enums import ExecutionType
        from framework.registry import tool_registry

        class _Result:
            def __init__(self, rows=None, rowcount=0):
                self._rows = rows or []
                self.rowcount = rowcount

            def fetchall(self):
                return self._rows

        class _Session:
            def __init__(self):
                self.agent_tool_inserts: list[dict] = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, statement, params=None):
                sql = str(statement)
                if "SELECT id, name FROM agents" in sql:
                    return _Result(
                        rows=[
                            SimpleNamespace(id="agent-main", name="MainAgent"),
                            SimpleNamespace(id="agent-registered-sub", name="RegisteredSubAgent"),
                            SimpleNamespace(id="agent-db-sub", name="DbSubAgent"),
                            SimpleNamespace(id="agent-tenant-root", name="TenantRootAgent"),
                        ]
                    )
                if "FROM agent_subagents rel" in sql:
                    return _Result(rows=[SimpleNamespace(name="DbSubAgent")])
                if "SELECT name FROM tools" in sql and "NOT (name = ANY" in sql:
                    return _Result(rows=[])
                if "SELECT name FROM tools" in sql:
                    return _Result(rows=[SimpleNamespace(name="root_role_tool"), SimpleNamespace(name="sub_role_tool")])
                if "INSERT INTO agent_tools" in sql:
                    self.agent_tool_inserts.append(params or {})
                if "SELECT at.tool_name" in sql:
                    return _Result(rows=[])
                return _Result(rowcount=1)

            async def commit(self):
                return None

        class _Db:
            def __init__(self):
                self.session = _Session()

            def async_session_factory(self):
                return self.session

        root_tool = _make_mock_tool("root_role_tool")
        sub_tool = _make_mock_tool("sub_role_tool")
        for tool in (root_tool, sub_tool):
            tool.auth = None
            tool.supports_async = False
            tool.approval_config = None

        db = _Db()
        monkeypatch.setattr(
            AgentFactory,
            "list_implementations",
            classmethod(lambda _cls: {"RegisteredSubAgent": SubAgent}),
        )

        with tool_registry._lock:
            original_tools = dict(tool_registry._tools_by_name)
            original_targets = {
                name: set(targets) for name, targets in tool_registry._decorator_declared_targets.items()
            }
            original_role_targets = {
                name: set(targets) for name, targets in tool_registry._decorator_declared_role_targets.items()
            }
            tool_registry._tools_by_name.clear()
            tool_registry._tools_by_name.update({"root_role_tool": root_tool, "sub_role_tool": sub_tool})
            tool_registry._decorator_declared_targets.clear()
            tool_registry._decorator_declared_role_targets.clear()
            tool_registry._decorator_declared_role_targets["root_role_tool"] = {ExecutionType.AGENT.value}
            tool_registry._decorator_declared_role_targets["sub_role_tool"] = {ExecutionType.SUB_AGENT.value}

        try:
            await tool_state.sync_decorator_targets_to_db(db)
        finally:
            with tool_registry._lock:
                tool_registry._tools_by_name.clear()
                tool_registry._tools_by_name.update(original_tools)
                tool_registry._decorator_declared_targets.clear()
                tool_registry._decorator_declared_targets.update(original_targets)
                tool_registry._decorator_declared_role_targets.clear()
                tool_registry._decorator_declared_role_targets.update(original_role_targets)

        inserted_agent_ids_by_tool = {}
        for params in db.session.agent_tool_inserts:
            inserted_agent_ids_by_tool.setdefault(params["tool_name"], set()).add(params["agent_id"])

        assert inserted_agent_ids_by_tool == {
            "root_role_tool": {"agent-main", "agent-tenant-root"},
            "sub_role_tool": {"agent-registered-sub", "agent-db-sub"},
        }

    @pytest.mark.asyncio
    async def test_decorator_sync_does_not_prune_unscoped_system_tool_rows(self, tool_state):
        """Unscoped system tools are global; active rows are not stale moved assignments."""
        from framework.registry import tool_registry

        class _Result:
            def __init__(self, rows=None, rowcount=0):
                self._rows = rows or []
                self.rowcount = rowcount

            def fetchall(self):
                return self._rows

        class _Session:
            def __init__(self):
                self.executions: list[str] = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, statement, params=None):
                sql = str(statement)
                self.executions.append(sql)
                if "SELECT name FROM tools" in sql and "NOT (name = ANY" not in sql:
                    return _Result(rows=[SimpleNamespace(name="global_tool")])
                if "SELECT id, name FROM agents" in sql:
                    return _Result(rows=[SimpleNamespace(id="agent-main", name="MainAgent")])
                if "SELECT at.tool_name" in sql:
                    return _Result(rows=[])
                if "SELECT name FROM tools" in sql and "NOT (name = ANY" in sql:
                    return _Result(rows=[])
                return _Result(rowcount=1)

            async def commit(self):
                return None

        class _Db:
            def __init__(self):
                self.session = _Session()

            def async_session_factory(self):
                return self.session

        tool = _make_mock_tool("global_tool")
        tool.auth = None
        tool.supports_async = False
        tool.approval_config = None
        db = _Db()

        with tool_registry._lock:
            original_tools = dict(tool_registry._tools_by_name)
            original_targets = {
                name: set(targets) for name, targets in tool_registry._decorator_declared_targets.items()
            }
            tool_registry._tools_by_name.clear()
            tool_registry._tools_by_name["global_tool"] = tool
            tool_registry._decorator_declared_targets.clear()

        try:
            await tool_state.sync_decorator_targets_to_db(db)
        finally:
            with tool_registry._lock:
                tool_registry._tools_by_name.clear()
                tool_registry._tools_by_name.update(original_tools)
                tool_registry._decorator_declared_targets.clear()
                tool_registry._decorator_declared_targets.update(original_targets)

        prune_statements = [
            sql for sql in db.session.executions if "UPDATE agent_tools" in sql and "SET is_active = false" in sql
        ]
        assert prune_statements == []

    @pytest.mark.asyncio
    async def test_decorator_sync_reactivates_sync_disabled_global_tool_rows(self, tool_state):
        """Unscoped tools recover rows disabled by earlier code-sync pruning."""
        from framework.registry import tool_registry

        class _Result:
            def __init__(self, rows=None, rowcount=0):
                self._rows = rows or []
                self.rowcount = rowcount

            def fetchall(self):
                return self._rows

        class _Session:
            def __init__(self):
                self.executions: list[tuple[str, dict | None]] = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, statement, params=None):
                sql = str(statement)
                self.executions.append((sql, params))
                if (
                    "UPDATE agent_tools" in sql
                    and "SET is_active = true" in sql
                    and "COALESCE(config, '{}'::jsonb)->>'disabled_reason'" in sql
                ):
                    return _Result(rowcount=1)
                if "SELECT name FROM tools" in sql and "AND name = ANY(:active_names)" in sql:
                    return _Result(rows=[SimpleNamespace(name="global_tool"), SimpleNamespace(name="scoped_tool")])
                if "SELECT id, name FROM agents" in sql:
                    return _Result(rows=[SimpleNamespace(id="agent-main", name="MainAgent")])
                if "SELECT at.tool_name" in sql:
                    return _Result(rows=[])
                if "SELECT name FROM tools" in sql and "NOT (name = ANY(:active_names))" in sql:
                    return _Result(rows=[])
                return _Result(rowcount=0)

            async def commit(self):
                return None

        class _Db:
            def __init__(self):
                self.session = _Session()

            def async_session_factory(self):
                return self.session

        global_tool = _make_mock_tool("global_tool")
        scoped_tool = _make_mock_tool("scoped_tool")
        for tool in (global_tool, scoped_tool):
            tool.auth = None
            tool.supports_async = False
            tool.approval_config = None
        db = _Db()

        with tool_registry._lock:
            original_tools = dict(tool_registry._tools_by_name)
            original_targets = {
                name: set(targets) for name, targets in tool_registry._decorator_declared_targets.items()
            }
            tool_registry._tools_by_name.clear()
            tool_registry._tools_by_name.update({"global_tool": global_tool, "scoped_tool": scoped_tool})
            tool_registry._decorator_declared_targets.clear()
            tool_registry._decorator_declared_targets["scoped_tool"] = {"MainAgent"}

        try:
            synced = await tool_state.sync_decorator_targets_to_db(db)
        finally:
            with tool_registry._lock:
                tool_registry._tools_by_name.clear()
                tool_registry._tools_by_name.update(original_tools)
                tool_registry._decorator_declared_targets.clear()
                tool_registry._decorator_declared_targets.update(original_targets)

        reactivation_statements = [
            (sql, params)
            for sql, params in db.session.executions
            if (
                "UPDATE agent_tools" in sql
                and "SET is_active = true" in sql
                and "COALESCE(config, '{}'::jsonb)->>'disabled_reason'" in sql
            )
        ]
        assert synced == 1
        assert len(reactivation_statements) == 1
        sql, params = reactivation_statements[0]
        assert "SET is_active = true" in sql
        assert "SELECT id FROM agents WHERE is_active = true" in sql
        assert "COALESCE(config, '{}'::jsonb)->>'disabled_reason'" in sql
        assert "IN ('moved_from_decorator_target', 'removed_from_code')" in sql
        assert params == {"tool_names": ["global_tool"]}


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

    def test_global_re_registration_without_targets_preserves_existing_targets(self, tool_registry):
        """Idempotent duplicate registration should not erase an existing scoped target set."""
        scoped_tool = _make_mock_tool("scoped_tool")
        global_tool = _make_mock_tool("scoped_tool")

        tool_registry.register_tool(scoped_tool, ["RecordsAgent"])
        tool_registry.register_tool(global_tool, None)

        assert tool_registry._decorator_declared_targets["scoped_tool"] == {"RecordsAgent"}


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
            assert kb_registry.count() == 1

        with patch(
            "framework.knowledge.kb_registry._tenant_key",
            return_value="tenant_b",
        ):
            assert kb_registry.get_by_name("docs") is None
            assert kb_registry.count() == 0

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
            patch("framework.bootstrap.startup.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations"),
            patch("framework.content_validation.validate_and_summarize"),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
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
            patch("framework.bootstrap.startup.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations"),
            patch("framework.content_validation.validate_and_summarize"),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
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
            patch("framework.bootstrap.startup.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations"),
            patch("framework.content_validation.validate_and_summarize"),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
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
            patch("framework.bootstrap.startup.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations", side_effect=_track_register),
            patch("framework.content_validation.validate_and_summarize", side_effect=_track_validate),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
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
