"""
Unit tests for full tenant separation.

Verifies that agent registry caches, tool state, and knowledge base
registries are properly scoped per-tenant and never leak across tenants.

No database required — all dependencies are mocked.
"""

import time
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
    cfg.agent_id = agent_id
    cfg.implementation_type = "system"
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

        return DatabaseBackedRegistry(cache_ttl=300)

    @pytest.fixture
    def mock_db(self):
        """Mock database that returns different agents per tenant."""
        db = AsyncMock()
        db.health_check = AsyncMock(return_value=True)
        return db

    # -- _tenant_key ---

    def test_tenant_key_returns_default_when_no_tenant(self, registry):
        """When get_current_tenant() returns None, _tenant_key() returns '_default'."""
        with patch("framework.agents.database_registry.get_current_tenant", return_value=None):
            assert registry._tenant_key() == "_default"

    def test_tenant_key_returns_tenant_name(self, registry):
        """When get_current_tenant() returns a tenant name, _tenant_key() returns it."""
        with patch("framework.agents.database_registry.get_current_tenant", return_value="acme_corp"):
            assert registry._tenant_key() == "acme_corp"

    # -- is_initialized ---

    def test_not_initialized_for_unknown_tenant(self, registry):
        with patch("framework.agents.database_registry.get_current_tenant", return_value="new_tenant"):
            assert registry.is_initialized() is False

    # -- Cache isolation ---

    @pytest.mark.asyncio
    async def test_agent_cache_isolated_between_tenants(self, registry, mock_db):
        """Agents cached for tenant A must not be visible from tenant B's context."""

        agent_a = _make_mock_agent("AgentA", "id-a")
        agent_b = _make_mock_agent("AgentB", "id-b")

        # Tenant A has AgentA, Tenant B has AgentB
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

        async def fake_create_from_db(agent_id, llm_service=None):
            if agent_id == "id-a":
                return agent_a
            return agent_b

        with (
            patch("framework.agents.database_registry.get_database", fake_get_database),
            patch("framework.agents.database_registry.AgentFactory") as mock_factory,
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
                # Tenant B's cache should be empty
                assert "id-a" not in registry._cache.get("tenant_b", {})

    @pytest.mark.asyncio
    async def test_name_cache_isolated_between_tenants(self, registry, mock_db):
        """Name-to-ID mappings must be tenant-scoped."""

        agents_a = [_make_agent_config("MainAgent", "uuid-tenant-a")]
        agents_b = [_make_agent_config("MainAgent", "uuid-tenant-b")]

        async def fake_get_database_a():
            db = AsyncMock()
            db.list_agents = AsyncMock(return_value=agents_a)
            return db

        async def fake_get_database_b():
            db = AsyncMock()
            db.list_agents = AsyncMock(return_value=agents_b)
            return db

        # Initialize tenant_a
        with (
            patch("framework.agents.database_registry.get_database", fake_get_database_a),
            patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"),
        ):
            await registry._ensure_tenant_initialized()
            assert registry._name_to_id_cache["tenant_a"]["MainAgent"] == "uuid-tenant-a"

        # Initialize tenant_b — same name, different ID
        with (
            patch("framework.agents.database_registry.get_database", fake_get_database_b),
            patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_b"),
        ):
            await registry._ensure_tenant_initialized()
            assert registry._name_to_id_cache["tenant_b"]["MainAgent"] == "uuid-tenant-b"

        # Verify tenant_a's mapping is untouched
        assert registry._name_to_id_cache["tenant_a"]["MainAgent"] == "uuid-tenant-a"

    @pytest.mark.asyncio
    async def test_invalidate_cache_scoped_to_tenant(self, registry):
        """invalidate_cache() without global flag only clears current tenant."""

        # Manually populate caches
        agent_mock = _make_mock_agent("X", "x-id")
        registry._cache["tenant_a"] = {"x-id": (agent_mock, time.time())}
        registry._cache["tenant_b"] = {"y-id": (agent_mock, time.time())}

        # Invalidate tenant_a only
        with patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"):
            await registry.invalidate_cache()

        assert "tenant_a" not in registry._cache
        assert "y-id" in registry._cache["tenant_b"]

    @pytest.mark.asyncio
    async def test_invalidate_cache_global(self, registry):
        """invalidate_cache(global_invalidation=True) clears ALL tenants."""

        agent_mock = _make_mock_agent("X", "x-id")
        registry._cache["tenant_a"] = {"x-id": (agent_mock, time.time())}
        registry._cache["tenant_b"] = {"y-id": (agent_mock, time.time())}

        await registry.invalidate_cache(global_invalidation=True)
        assert len(registry._cache) == 0

    @pytest.mark.asyncio
    async def test_invalidate_cache_global_clears_name_cache(self, registry):
        """invalidate_cache(global_invalidation=True) also clears name-to-id cache."""
        registry._name_to_id_cache["tenant_a"] = {"AgentA": "id-a"}
        registry._name_to_id_cache["tenant_b"] = {"AgentB": "id-b"}

        await registry.invalidate_cache(global_invalidation=True)
        assert len(registry._name_to_id_cache) == 0

    @pytest.mark.asyncio
    async def test_invalidate_cache_tenant_clears_name_cache(self, registry):
        """invalidate_cache() without agent_id clears name cache for current tenant."""
        registry._name_to_id_cache["tenant_a"] = {"AgentA": "id-a"}
        registry._name_to_id_cache["tenant_b"] = {"AgentB": "id-b"}
        registry._cache["tenant_a"] = {}
        registry._cache["tenant_b"] = {}

        with patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"):
            await registry.invalidate_cache()

        assert "tenant_a" not in registry._name_to_id_cache
        assert "AgentB" in registry._name_to_id_cache["tenant_b"]

    @pytest.mark.asyncio
    async def test_refresh_name_cache_scoped_to_tenant(self, registry):
        """refresh_name_cache() only refreshes the current tenant."""

        # Pre-populate both tenants
        registry._name_to_id_cache["tenant_a"] = {"OldAgent": "old-id"}
        registry._name_to_id_cache["tenant_b"] = {"KeepAgent": "keep-id"}

        new_agents = [_make_agent_config("NewAgent", "new-id")]

        async def fake_get_database():
            db = AsyncMock()
            db.list_agents = AsyncMock(return_value=new_agents)
            return db

        with (
            patch("framework.agents.database_registry.get_database", fake_get_database),
            patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"),
        ):
            await registry.refresh_name_cache()

        # tenant_a updated
        assert "OldAgent" not in registry._name_to_id_cache["tenant_a"]
        assert registry._name_to_id_cache["tenant_a"]["NewAgent"] == "new-id"
        # tenant_b untouched
        assert registry._name_to_id_cache["tenant_b"]["KeepAgent"] == "keep-id"

    def test_cache_stats_scoped_to_tenant(self, registry):
        """get_cache_stats() reports stats for the current tenant only."""

        agent_mock = _make_mock_agent("X", "x-id")
        registry._cache["tenant_a"] = {"x-id": (agent_mock, time.time())}
        registry._cache["tenant_b"] = {
            "y-id": (agent_mock, time.time()),
            "z-id": (agent_mock, time.time()),
        }

        with patch("framework.agents.database_registry.get_current_tenant", return_value="tenant_a"):
            stats = registry.get_cache_stats()
            assert stats["tenant"] == "tenant_a"
            assert stats["total_cached"] == 1
            assert stats["total_tenants_cached"] == 2


# ===========================================================================
# Phase 2: Tenant-Scoped Tool State
# ===========================================================================


class TestTenantToolState:
    """Verify TenantToolState loads and isolates per-tenant."""

    @pytest.fixture
    def tool_state(self):
        from framework.registry import TenantToolState

        return TenantToolState()

    def test_get_tools_for_agent_with_assignments(self, tool_state):
        """Tools with agent assignments only go to those agents."""
        tool_a = _make_mock_tool("tool_a")
        tool_b = _make_mock_tool("tool_b")
        tool_all = _make_mock_tool("tool_all")

        code_tools = {
            "tool_a": tool_a,
            "tool_b": tool_b,
            "tool_all": tool_all,
        }

        tool_state._tool_target_agents["tool_a"] = {"AgentA"}
        tool_state._tool_target_agents["tool_b"] = {"AgentB"}
        # tool_all has no assignment — available to everyone

        tools_for_a = tool_state.get_tools_for_agent("AgentA", code_tools)
        tool_names = {t.name for t in tools_for_a}
        assert "tool_a" in tool_names
        assert "tool_all" in tool_names
        assert "tool_b" not in tool_names

    def test_decorator_targets_respected_with_no_db_assignment(self, tool_state):
        """Tools with decorator targets but no DB assignment should still be restricted."""
        tool_sf = _make_mock_tool("salesforce_query")
        tool_all = _make_mock_tool("general_tool")

        code_tools = {"salesforce_query": tool_sf, "general_tool": tool_all}

        # No tenant DB assignments (empty _tool_target_agents)
        # But decorator says salesforce_query is only for SalesforceAgent
        global_targets = {"salesforce_query": {"SalesforceAgent"}}

        # SalesforceAgent should get both tools
        tools = tool_state.get_tools_for_agent("SalesforceAgent", code_tools, global_targets)
        assert {t.name for t in tools} == {"salesforce_query", "general_tool"}

        # MainAgent should NOT get salesforce_query (decorator restricts it)
        tools = tool_state.get_tools_for_agent("MainAgent", code_tools, global_targets)
        assert {t.name for t in tools} == {"general_tool"}

    def test_db_assignment_extends_decorator_targets(self, tool_state):
        """DB assignments can extend decorator targets to additional agents."""
        tool_sf = _make_mock_tool("salesforce_query")
        code_tools = {"salesforce_query": tool_sf}

        # Decorator says SalesforceAgent only
        global_targets = {"salesforce_query": {"SalesforceAgent"}}
        # DB adds MainAgent as well
        tool_state._tool_target_agents["salesforce_query"] = {"MainAgent"}

        # Both agents should get it (union of decorator + DB)
        for agent_name in ("SalesforceAgent", "MainAgent"):
            tools = tool_state.get_tools_for_agent(agent_name, code_tools, global_targets)
            assert any(t.name == "salesforce_query" for t in tools)

        # Random agent should NOT
        tools = tool_state.get_tools_for_agent("OtherAgent", code_tools, global_targets)
        assert not any(t.name == "salesforce_query" for t in tools)

    def test_user_tools_included_in_agent_tools(self, tool_state):
        """User-created tools are included for agents they're assigned to."""
        user_tool = _make_mock_tool("user_tool_1")
        tool_state._user_tools["user_tool_1"] = user_tool
        tool_state._tool_target_agents["user_tool_1"] = {"AgentA"}

        tools_for_a = tool_state.get_tools_for_agent("AgentA", {})
        assert any(t.name == "user_tool_1" for t in tools_for_a)

        tools_for_b = tool_state.get_tools_for_agent("AgentB", {})
        assert not any(t.name == "user_tool_1" for t in tools_for_b)

    def test_get_user_tool_by_name(self, tool_state):
        user_tool = _make_mock_tool("my_tool")
        tool_state._user_tools["my_tool"] = user_tool

        assert tool_state.get_user_tool("my_tool") is user_tool
        assert tool_state.get_user_tool("nonexistent") is None

    def test_invalidate_resets_loaded_flag(self, tool_state):
        """invalidate() resets _loaded so ensure_loaded() re-reads from DB."""
        tool_state._loaded = True
        tool_state._tool_target_agents["tool_x"] = {"AgentA"}
        tool_state._user_tools["user_tool"] = _make_mock_tool("user_tool")

        tool_state.invalidate()

        assert tool_state._loaded is False
        assert len(tool_state._tool_target_agents) == 0
        assert len(tool_state._user_tools) == 0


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
            db.async_session_factory = None  # Triggers early return in ensure_loaded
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
    async def test_list_all_tools_scoped_includes_user_tools(self, tool_registry):
        """list_all_tools_scoped() includes tenant's user tools."""
        code_tool = _make_mock_tool("code_tool")
        tool_registry.register_tool(code_tool)

        user_tool = _make_mock_tool("user_tool")

        # Create a pre-loaded tenant state
        from framework.registry import TenantToolState

        state = TenantToolState()
        state._loaded = True
        state._user_tools["user_tool"] = user_tool

        with patch("framework.registry.get_current_tenant", return_value="test_tenant"):
            tool_registry._tenant_states["test_tenant"] = state
            all_tools = await tool_registry.list_all_tools_scoped()

        tool_names = {t.name for t in all_tools}
        assert "code_tool" in tool_names
        assert "user_tool" in tool_names

    def test_clear_removes_tenant_states(self, tool_registry):
        """clear() removes all tenant states."""
        from framework.registry import TenantToolState

        tool_registry._tenant_states["t1"] = TenantToolState()
        tool_registry._tenant_states["t2"] = TenantToolState()

        tool_registry.clear()
        assert len(tool_registry._tenant_states) == 0

    def test_invalidate_tenant_state_current_tenant(self, tool_registry):
        """invalidate_tenant_state() removes current tenant's state."""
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

    def test_invalidate_tenant_state_global(self, tool_registry):
        """invalidate_tenant_state(global_invalidation=True) clears all."""
        from framework.registry import TenantToolState

        tool_registry._tenant_states["t1"] = TenantToolState()
        tool_registry._tenant_states["t2"] = TenantToolState()

        tool_registry.invalidate_tenant_state(global_invalidation=True)
        assert len(tool_registry._tenant_states) == 0


# ===========================================================================
# Phase 3: Tenant-Scoped Knowledge Bases
# ===========================================================================


class TestKnowledgeBaseTenantIsolation:
    """Verify KnowledgeBase class-level registries are tenant-scoped."""

    @pytest.fixture(autouse=True)
    def clean_kb_registry(self):
        """Clear KnowledgeBase class-level registries before/after each test."""
        from framework.knowledge.knowledge_base import KnowledgeBase

        KnowledgeBase._knowledge_bases.clear()
        KnowledgeBase._name_to_id.clear()
        yield
        KnowledgeBase._knowledge_bases.clear()
        KnowledgeBase._name_to_id.clear()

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
        from framework.knowledge.knowledge_base import KnowledgeBase

        kb_a = self._make_mock_kb("docs", "kb-a")
        kb_b = self._make_mock_kb("docs", "kb-b")

        # Register under tenant_a
        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase._tenant_key",
            return_value="tenant_a",
        ):
            await KnowledgeBase.register(kb_a, auto_initialize=False)
            assert KnowledgeBase.get_by_name("docs") is kb_a
            assert KnowledgeBase.count() == 1

        # Switch to tenant_b — should not see kb_a
        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase._tenant_key",
            return_value="tenant_b",
        ):
            assert KnowledgeBase.get_by_name("docs") is None
            assert KnowledgeBase.count() == 0

            # Register a different KB with the same name for tenant_b
            await KnowledgeBase.register(kb_b, auto_initialize=False)
            assert KnowledgeBase.get_by_name("docs") is kb_b

        # Verify tenant_a's KB is unchanged
        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase._tenant_key",
            return_value="tenant_a",
        ):
            assert KnowledgeBase.get_by_name("docs") is kb_a

    def test_get_by_id_scoped(self):
        from framework.knowledge.knowledge_base import KnowledgeBase

        KnowledgeBase._knowledge_bases["tenant_a"] = {"kb-1": Mock(name="KB1")}
        KnowledgeBase._knowledge_bases["tenant_b"] = {"kb-2": Mock(name="KB2")}

        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase._tenant_key",
            return_value="tenant_a",
        ):
            assert KnowledgeBase.get_by_id("kb-1") is not None
            assert KnowledgeBase.get_by_id("kb-2") is None

    def test_get_all_scoped(self):
        from framework.knowledge.knowledge_base import KnowledgeBase

        mock_a = Mock(name="A")
        mock_b = Mock(name="B")
        KnowledgeBase._knowledge_bases["tenant_a"] = {"kb-a": mock_a}
        KnowledgeBase._knowledge_bases["tenant_b"] = {"kb-b": mock_b}

        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase._tenant_key",
            return_value="tenant_a",
        ):
            kbs = KnowledgeBase.get_all()
            assert len(kbs) == 1
            assert kbs[0] is mock_a

    def test_clear_scoped_to_tenant(self):
        from framework.knowledge.knowledge_base import KnowledgeBase

        KnowledgeBase._knowledge_bases["tenant_a"] = {"kb-a": Mock()}
        KnowledgeBase._knowledge_bases["tenant_b"] = {"kb-b": Mock()}
        KnowledgeBase._name_to_id["tenant_a"] = {"A": "kb-a"}
        KnowledgeBase._name_to_id["tenant_b"] = {"B": "kb-b"}

        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase._tenant_key",
            return_value="tenant_a",
        ):
            KnowledgeBase.clear()

        # tenant_a cleared
        assert "tenant_a" not in KnowledgeBase._knowledge_bases
        assert "tenant_a" not in KnowledgeBase._name_to_id
        # tenant_b untouched
        assert "kb-b" in KnowledgeBase._knowledge_bases["tenant_b"]

    def test_clear_global(self):
        from framework.knowledge.knowledge_base import KnowledgeBase

        KnowledgeBase._knowledge_bases["tenant_a"] = {"kb-a": Mock()}
        KnowledgeBase._knowledge_bases["tenant_b"] = {"kb-b": Mock()}

        KnowledgeBase.clear(global_clear=True)
        assert len(KnowledgeBase._knowledge_bases) == 0
        assert len(KnowledgeBase._name_to_id) == 0

    def test_is_registered_scoped(self):
        from framework.knowledge.knowledge_base import KnowledgeBase

        KnowledgeBase._name_to_id["tenant_a"] = {"MyKB": "kb-1"}

        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase._tenant_key",
            return_value="tenant_a",
        ):
            assert KnowledgeBase.is_registered("MyKB") is True

        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase._tenant_key",
            return_value="tenant_b",
        ):
            assert KnowledgeBase.is_registered("MyKB") is False


# ===========================================================================
# Phase 4: Tenant-Agnostic Startup
# ===========================================================================


class TestTenantAgnosticStartup:
    """Verify Application.startup() works with and without TENANT env var."""

    @pytest.mark.asyncio
    async def test_startup_without_tenant_succeeds(self):
        """App should start without TENANT env var — no DB, no pre-warming."""
        from core.startup import Application

        app = Application()

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("core.startup.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations"),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
            patch.object(app, "_initialize_services", new_callable=AsyncMock),
        ):
            mock_factory.list_implementations.return_value = {}

            await app.startup()

            assert app.is_initialized()
            assert app.main_agent is None  # No pre-warming
            assert app._startup_tenant is None
            assert app.registry is not None

    @pytest.mark.asyncio
    async def test_startup_with_tenant_prewarms(self):
        """When TENANT is set, app pre-warms caches for that tenant."""
        from core.startup import Application

        app = Application()
        mock_agent = _make_mock_agent("MainAgent", "main-id")

        mock_db = AsyncMock()
        mock_db.health_check = AsyncMock(return_value=True)

        from framework.registry import TenantToolState

        mock_state = TenantToolState()
        mock_state._loaded = True

        with (
            patch.dict("os.environ", {"TENANT": "acme_db"}, clear=True),
            patch("core.startup.AgentFactory") as mock_factory,
            patch("agents.register_agent_implementations"),
            patch.object(app, "_create_litellm_service", new_callable=AsyncMock),
            patch.object(app, "_load_application_tools", new_callable=AsyncMock),
            patch.object(app, "_initialize_services", new_callable=AsyncMock),
            patch("core.startup.get_database", return_value=mock_db),
            patch("core.startup.set_current_tenant"),
        ):
            mock_factory.list_implementations.return_value = {"MainAgent": Mock}

            # Mock registry methods
            mock_registry = AsyncMock()
            mock_registry.get_agent_count = AsyncMock(return_value=3)
            mock_registry.get_agent_by_name = AsyncMock(return_value=mock_agent)

            with (
                patch("core.startup.DatabaseBackedRegistry", return_value=mock_registry),
                patch(
                    "framework.registry.global_tool_registry.get_tenant_state",
                    new_callable=AsyncMock,
                    return_value=mock_state,
                ),
            ):
                await app.startup()

            assert app.is_initialized()
            assert app._startup_tenant == "acme_db"
            assert app.main_agent is mock_agent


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

    def test_kb_default_tenant_fallback(self):
        """KB registry uses _default when no tenant is set."""
        from framework.knowledge.knowledge_base import KnowledgeBase

        with patch("framework.database.connection.get_current_tenant", return_value=None):
            assert KnowledgeBase._tenant_key() == "_default"

    @pytest.mark.asyncio
    async def test_invalidate_cache_no_args_backward_compat(self):
        """Calling invalidate_cache() with no args (old signature) still works."""
        from framework.agents.database_registry import DatabaseBackedRegistry

        reg = DatabaseBackedRegistry()
        agent_mock = _make_mock_agent("X", "x-id")
        reg._cache["_default"] = {"x-id": (agent_mock, time.time())}

        with patch("framework.agents.database_registry.get_current_tenant", return_value=None):
            # Old usage: invalidate_cache() with no args
            await reg.invalidate_cache()

        assert "_default" not in reg._cache

    @pytest.mark.asyncio
    async def test_invalidate_cache_with_agent_id_backward_compat(self):
        """Calling invalidate_cache(agent_id) (old positional arg) still works."""
        from framework.agents.database_registry import DatabaseBackedRegistry

        reg = DatabaseBackedRegistry()
        agent_mock = _make_mock_agent("X", "x-id")
        reg._cache["_default"] = {
            "x-id": (agent_mock, time.time()),
            "y-id": (agent_mock, time.time()),
        }

        with patch("framework.agents.database_registry.get_current_tenant", return_value=None):
            await reg.invalidate_cache("x-id")

        assert "x-id" not in reg._cache["_default"]
        assert "y-id" in reg._cache["_default"]

    def test_kb_clear_no_args_backward_compat(self):
        """KnowledgeBase.clear() with no args clears current tenant only."""
        from framework.knowledge.knowledge_base import KnowledgeBase

        KnowledgeBase._knowledge_bases["_default"] = {"kb-1": Mock()}
        KnowledgeBase._name_to_id["_default"] = {"KB": "kb-1"}

        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase._tenant_key",
            return_value="_default",
        ):
            KnowledgeBase.clear()  # No args — old behavior

        assert "_default" not in KnowledgeBase._knowledge_bases
