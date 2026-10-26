from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.models.agent_models import AgentConfig
from framework.services.agent_build_snapshot import AgentBuildSnapshot
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments
from framework.services.tool_service import ToolData, tool_runtime_from_data
from framework.tools.tool import Tool
from framework.tools.tool_manager import ToolManager

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _execution_catalog(monkeypatch):
    async def snapshot(db, root_id, **_kwargs):
        from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments

        config = await db.get_agent(root_id)
        assignments = await get_active_agent_tool_assignments(db, [root_id]) if isinstance(config, AgentConfig) else {}
        return AgentBuildSnapshot(
            {root_id: config}, assignments, {root_id: ()}, {root_id: []}, {}, {root_id: []}, {root_id: {}}
        )

    monkeypatch.setattr("framework.agents.agent_factory.load_agent_build_snapshot", snapshot)


class FactoryGateAgent(Agent):
    """Minimal implementation used to exercise DB-backed factory loading."""


@pytest.mark.asyncio
async def test_create_from_db_raises_on_missing_system_agent_implementation():
    original_implementations = AgentFactory.list_implementations()
    try:
        AgentFactory.clear_registrations()
        agent_data = SimpleNamespace(
            name="UnknownSystemAgent",
            is_system_agent=True,
        )
        mock_db = SimpleNamespace(get_agent=AsyncMock(return_value=agent_data))

        with (
            patch(
                "framework.agents.agent_factory.get_database",
                new=AsyncMock(return_value=mock_db),
            ),
            patch.object(AgentFactory, "ensure_implementations_registered", return_value=None),
            pytest.raises(ValueError, match="Invariant violation: missing implementation"),
        ):
            await AgentFactory.create_from_db("agent_123")
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


def test_register_agent_implementations_uses_decorator_names():
    from agents import register_agent_implementations
    from agents.main_agent import MainAgent
    from agents.model_council_agent import ModelCouncilAgent

    original_implementations = AgentFactory.list_implementations()
    try:
        AgentFactory.clear_registrations()
        register_agent_implementations()

        implementations = AgentFactory.list_implementations()
        assert implementations["MainAgent"] is MainAgent
        assert implementations["ModelCouncilAgent"] is ModelCouncilAgent
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


def test_worker_bootstrap_loads_customer_modules_before_tenant_convergence():
    original_implementations = AgentFactory.list_implementations()

    def register_core_agent() -> None:
        AgentFactory.register_implementation("FactoryGateAgent", FactoryGateAgent)

    try:
        AgentFactory.clear_registrations()
        with (
            patch("agents.register_agent_implementations", side_effect=register_core_agent),
            patch("framework.extensions.load_configured_extensions") as load_configured_extensions,
        ):
            AgentFactory.ensure_implementations_registered()

        load_configured_extensions.assert_called_once_with()
        assert AgentFactory.list_implementations()["FactoryGateAgent"] is FactoryGateAgent
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


def test_register_agent_implementations_orders_root_agents_first_then_alphabetical():
    """Discovery must register root ``Agent`` classes ahead of any ``SubAgent``
    subclass, then keep each group in alphabetical order.

    Iteration order on ``AgentFactory.list_implementations()`` reflects
    registration order — downstream code that iterates the factory (e.g.
    chat-surface tool catalogues) depends on root agents preceding sub-agents
    and the rest being deterministic.
    """
    from agents import register_agent_implementations
    from framework.agents.sub_agent import SubAgent

    original_implementations = AgentFactory.list_implementations()
    try:
        AgentFactory.clear_registrations()
        register_agent_implementations()

        registered_names = list(AgentFactory.list_implementations().keys())
        assert registered_names, "register_agent_implementations registered nothing"

        implementations = AgentFactory.list_implementations()
        root_agent_names = [name for name in registered_names if not issubclass(implementations[name], SubAgent)]
        sub_agent_names = [name for name in registered_names if issubclass(implementations[name], SubAgent)]

        assert root_agent_names, "register_agent_implementations registered no root Agent classes"
        assert root_agent_names[0] == "MainAgent"
        assert root_agent_names[1:] == sorted(root_agent_names[1:]), f"root agents not ordered: {root_agent_names}"
        assert sub_agent_names == sorted(sub_agent_names), f"sub-agents not in alphabetical order: {sub_agent_names}"
        assert registered_names == root_agent_names + sub_agent_names, (
            f"root agents and sub-agents interleaved: {registered_names}"
        )
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


@pytest.mark.asyncio
async def test_create_from_db_keeps_disabled_capability_out_of_tool_manager(monkeypatch: pytest.MonkeyPatch):
    """A disabled internal capability must never enter the model-callable tool manager."""

    normal_tool = Tool(name="normal_tool", description="Normal tool", func=lambda: None)
    agent_data = AgentConfig(
        id="agent_123",
        name="FactoryGateAgent",
        is_system_agent=True,
        enable_reflection=False,
    )
    mock_db = SimpleNamespace(get_agent=AsyncMock(return_value=agent_data))
    original_implementations = AgentFactory.list_implementations()

    try:
        AgentFactory.clear_registrations()
        AgentFactory.register_implementation("FactoryGateAgent", FactoryGateAgent)

        monkeypatch.setattr(
            "framework.agents.agent_factory.get_database",
            AsyncMock(return_value=mock_db),
        )
        monkeypatch.setattr(
            "framework.services.agent_tool_assignment_service.get_active_agent_tool_assignments",
            AsyncMock(
                return_value={
                    "agent_123": ActiveAgentToolAssignments(
                        agent_id="agent_123",
                        agent_name="FactoryGateAgent",
                        tool_fingerprints=(("normal_tool", ""),),
                    )
                }
            ),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._resolve_assignment_tools",
            AsyncMock(return_value=[normal_tool]),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory.ensure_implementations_registered",
            lambda: None,
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_tool_catalog_approval_defaults",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_tool_config_overrides",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_agent_knowledge_bases",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_sub_agents",
            AsyncMock(return_value=None),
        )

        agent = await AgentFactory.create_from_db("agent_123")

        assert agent.tool_manager.get_tool("normal_tool") is normal_tool
        assert agent.tool_manager.get_tool("reflection") is None
        assert agent.get_capabilities()["reflection"] is False
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


@pytest.mark.asyncio
async def test_create_from_db_keeps_enabled_capability_internal_without_tenant_assignment(
    monkeypatch: pytest.MonkeyPatch,
):
    """An enabled capability remains flag-visible but never becomes an LLM tool."""

    normal_tool = Tool(name="normal_tool", description="Normal tool", func=lambda: None)
    agent_data = AgentConfig(
        id="agent_123",
        name="FactoryGateAgent",
        is_system_agent=True,
        enable_reflection=True,
    )
    mock_db = SimpleNamespace(get_agent=AsyncMock(return_value=agent_data))
    original_implementations = AgentFactory.list_implementations()

    try:
        AgentFactory.clear_registrations()
        AgentFactory.register_implementation("FactoryGateAgent", FactoryGateAgent)

        monkeypatch.setattr(
            "framework.agents.agent_factory.get_database",
            AsyncMock(return_value=mock_db),
        )
        monkeypatch.setattr(
            "framework.services.agent_tool_assignment_service.get_active_agent_tool_assignments",
            AsyncMock(
                return_value={
                    "agent_123": ActiveAgentToolAssignments(
                        agent_id="agent_123",
                        agent_name="FactoryGateAgent",
                        tool_fingerprints=(("normal_tool", ""),),
                    )
                }
            ),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._resolve_assignment_tools",
            AsyncMock(return_value=[normal_tool]),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory.ensure_implementations_registered",
            lambda: None,
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_tool_catalog_approval_defaults",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_tool_config_overrides",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_agent_knowledge_bases",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_sub_agents",
            AsyncMock(return_value=None),
        )

        agent = await AgentFactory.create_from_db("agent_123")

        assert agent.tool_manager.get_tool("normal_tool") is normal_tool
        assert agent.tool_manager.get_tool("reflection") is None
        assert agent.get_capabilities()["reflection"] is True
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


@pytest.mark.asyncio
async def test_load_tool_config_overrides_disables_tools_with_malformed_policy():
    tool_manager = ToolManager("policy-test")
    for name in ("send_email", "approval_calc", "unsafe_tool", "string_timeout", "short_timeout", "bad_shape"):
        tool_manager.register_tool(Tool(name=name, description="Policy fixture", func=lambda: None))
    agent = SimpleNamespace(tool_manager=tool_manager)
    mock_db = SimpleNamespace(
        get_agent_tool_configs=AsyncMock(
            return_value={
                "send_email": {"require_approval": True, "approval_timeout": 120},
                "approval_calc": {"require_approval": False},
                "unsafe_tool": {"require_approval": "maybe"},
                "string_timeout": {"require_approval": True, "approval_timeout": "120"},
                "short_timeout": {"require_approval": True, "approval_timeout": 1},
                "bad_shape": ["require_approval", True],
            }
        )
    )

    await AgentFactory._load_tool_config_overrides(mock_db, agent, "agent_123")  # type: ignore[arg-type]

    assert tool_manager.get_approval_override("send_email").enabled is True
    assert tool_manager.get_approval_override("send_email").timeout_seconds == 120
    assert tool_manager.get_approval_override("approval_calc") is None
    assert set(tool_manager.tools) == {"send_email", "approval_calc"}


@pytest.mark.asyncio
async def test_catalog_approval_defaults_load_before_assignment_overrides():
    tool_manager = ToolManager("policy-test")
    for name in ("send_email", "approval_calc", "short_timeout", "bad_shape"):
        tool_manager.register_tool(Tool(name=name, description="Policy fixture", func=lambda: None))
    agent = SimpleNamespace(tool_manager=tool_manager)

    class FakeRows:
        @staticmethod
        def fetchall():
            return [
                SimpleNamespace(
                    name="send_email",
                    configuration={"require_approval": True, "approval_timeout": 120},
                ),
                SimpleNamespace(
                    name="approval_calc",
                    configuration={"require_approval": True, "approval_timeout": 90},
                ),
                SimpleNamespace(
                    name="short_timeout",
                    configuration={"require_approval": True, "approval_timeout": 1},
                ),
                SimpleNamespace(name="bad_shape", configuration=[]),
            ]

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, *_args, **_kwargs):
            return FakeRows()

    class FakeDB:
        @staticmethod
        def async_session_factory():
            return FakeSession()

        @staticmethod
        async def get_agent_tool_configs(_agent_id: str):
            return {"approval_calc": {"require_approval": False}}

    await AgentFactory._load_tool_catalog_approval_defaults(FakeDB(), agent, "agent_123")  # type: ignore[arg-type]
    assert tool_manager.get_approval_override("send_email").enabled is True
    assert tool_manager.get_approval_override("send_email").timeout_seconds == 120
    assert tool_manager.get_approval_override("approval_calc").enabled is True
    assert tool_manager.get_approval_override("approval_calc").timeout_seconds == 90
    assert set(tool_manager.tools) == {"send_email", "approval_calc"}

    await AgentFactory._load_tool_config_overrides(FakeDB(), agent, "agent_123")  # type: ignore[arg-type]

    assert tool_manager.get_approval_override("send_email").enabled is True
    assert tool_manager.get_approval_override("send_email").timeout_seconds == 120
    assert tool_manager.get_approval_override("approval_calc") is None


def test_apply_metadata_approval_config_rejects_falsey_non_object_metadata():
    agent = SimpleNamespace(approval_config=None)

    with pytest.raises(ValueError, match="agents.metadata must be an object or null"):
        AgentFactory._apply_metadata_approval_config(SimpleNamespace(metadata=[]), agent)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_load_tool_config_overrides_fails_closed_on_db_failure():
    tool_manager = ToolManager("policy-test")
    agent = SimpleNamespace(tool_manager=tool_manager)
    mock_db = SimpleNamespace(get_agent_tool_configs=AsyncMock(side_effect=RuntimeError("db unavailable")))

    with pytest.raises(RuntimeError, match="hydrate assigned tool policy"):
        await AgentFactory._load_tool_config_overrides(mock_db, agent, "agent_123")  # type: ignore[arg-type]

    assert not tool_manager.has_approval_override("send_email")


@pytest.mark.asyncio
async def test_load_tool_catalog_approval_defaults_fails_closed_on_db_failure():
    tool_manager = ToolManager("policy-test")
    tool_manager.register_tool(Tool(name="send_email", description="Policy fixture", func=lambda: None))
    agent = SimpleNamespace(tool_manager=tool_manager)

    class FailingSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, *_args, **_kwargs):
            raise RuntimeError("db unavailable")

    mock_db = SimpleNamespace(async_session_factory=FailingSession)

    with pytest.raises(RuntimeError, match="hydrate tool catalog approval policy"):
        await AgentFactory._load_tool_catalog_approval_defaults(mock_db, agent, "agent_123")  # type: ignore[arg-type]

    assert not tool_manager.has_approval_override("send_email")


@pytest.mark.asyncio
async def test_create_from_db_registers_new_customer_tool_from_tenant_registry(monkeypatch: pytest.MonkeyPatch):
    """A freshly rebuilt chat agent must expose newly persisted tenant tools."""

    class FakeDenoSandboxExecutor:
        def __init__(self, timeout: float = 10.0) -> None:  # noqa: ARG002
            pass

    monkeypatch.setattr("framework.tools.sandbox.deno_executor.DenoSandboxExecutor", FakeDenoSandboxExecutor)

    customer_tool = tool_runtime_from_data(
        ToolData(
            id="tool-new-customer",
            name="customer_lookup",
            description="Look up a customer value.",
            function_code="def customer_lookup(value: str) -> dict:\n    return {'value': value}\n",
            configuration={
                "secure_execution": True,
                "sandbox_mode": "deno",
                "export_name": "customer_lookup",
                "args_schema": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
            },
            source="toolkit",
            metadata={"module_name": "acme_tools", "version": 1},
        )
    )
    agent_data = AgentConfig(
        id="agent_123",
        name="FactoryGateAgent",
        is_system_agent=True,
        enable_reflection=False,
    )
    mock_db = SimpleNamespace(get_agent=AsyncMock(return_value=agent_data))
    assignment_resolver = AsyncMock(return_value=[customer_tool])
    original_implementations = AgentFactory.list_implementations()

    try:
        AgentFactory.clear_registrations()
        AgentFactory.register_implementation("FactoryGateAgent", FactoryGateAgent)

        monkeypatch.setattr(
            "framework.agents.agent_factory.get_database",
            AsyncMock(return_value=mock_db),
        )
        monkeypatch.setattr(
            "framework.services.agent_tool_assignment_service.get_active_agent_tool_assignments",
            AsyncMock(
                return_value={
                    "agent_123": ActiveAgentToolAssignments(
                        agent_id="agent_123",
                        agent_name="FactoryGateAgent",
                        tool_fingerprints=(("customer_lookup", ""),),
                    )
                }
            ),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._resolve_assignment_tools",
            assignment_resolver,
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory.ensure_implementations_registered",
            lambda: None,
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_tool_catalog_approval_defaults",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_tool_config_overrides",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_agent_knowledge_bases",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory._load_sub_agents",
            AsyncMock(return_value=None),
        )

        agent = await AgentFactory.create_from_db("agent_123")

        assignment_resolver.assert_awaited_once()
        assert assignment_resolver.await_args.args[1] == ["customer_lookup"]
        assert agent.tool_manager.get_tool("customer_lookup") is customer_tool
        assert customer_tool.secure_execution is True
        assert customer_tool.sandbox_mode == "deno"
        assert "customer_lookup" in agent.resolve_selected_tool_names(None)
        assert agent.resolve_selected_tool_names(["tool-new-customer"]) == {"customer_lookup"}
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)
