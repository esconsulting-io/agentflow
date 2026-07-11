from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.models.agent_models import AgentConfig
from framework.services.tool_service import ToolData, tool_runtime_from_data
from framework.tools.tool import Tool

pytestmark = pytest.mark.unit


class FactoryGateAgent(Agent):
    """Minimal implementation used to exercise DB-backed factory loading."""


class _ApprovalToolManager:
    def __init__(self) -> None:
        self.removed: list[str] = []
        self.overrides: dict[str, object] = {}
        self.tools: dict[str, object] = {}

    def set_approval_override(self, tool_name: str, config: object | None) -> None:
        self.overrides[tool_name] = config

    def remove_tool(self, tool_name: str) -> None:
        self.removed.append(tool_name)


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
        assert root_agent_names == sorted(root_agent_names), (
            f"root agents not in alphabetical order: {root_agent_names}"
        )
        assert sub_agent_names == sorted(sub_agent_names), f"sub-agents not in alphabetical order: {sub_agent_names}"
        assert registered_names == root_agent_names + sub_agent_names, (
            f"root agents and sub-agents interleaved: {registered_names}"
        )
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


@pytest.mark.asyncio
async def test_create_from_db_filters_disabled_capability_tools(monkeypatch: pytest.MonkeyPatch):
    """DB-scoped tool loading must not re-add capability tools disabled by config."""

    reflection_tool = Tool(name="reflection", description="Reflect on work", func=lambda: None)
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
            "framework.agents.agent.tool_registry.get_capability_tools",
            lambda: {"reflection": reflection_tool},
        )
        monkeypatch.setattr(
            "framework.agents.agent.tool_registry.get_code_tools_for_agent", lambda _agent_name, **_kwargs: []
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.tool_registry.get_effective_tools_for_agent",
            AsyncMock(return_value=[reflection_tool, normal_tool]),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory.ensure_implementations_registered",
            lambda: None,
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
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


@pytest.mark.asyncio
async def test_create_from_db_preserves_enabled_capability_tools_without_tenant_assignment(
    monkeypatch: pytest.MonkeyPatch,
):
    """Capability flags, not tenant tool assignments, gate built-in capability tools."""

    reflection_tool = Tool(name="reflection", description="Reflect on work", func=lambda: None)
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
            "framework.agents.agent.tool_registry.get_capability_tools",
            lambda: {"reflection": reflection_tool},
        )
        monkeypatch.setattr(
            "framework.agents.agent.tool_registry.get_code_tools_for_agent", lambda _agent_name, **_kwargs: []
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.tool_registry.get_effective_tools_for_agent",
            AsyncMock(return_value=[normal_tool]),
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory.ensure_implementations_registered",
            lambda: None,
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
        assert agent.tool_manager.get_tool("reflection") is reflection_tool
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


@pytest.mark.asyncio
async def test_load_tool_config_overrides_disables_tools_with_malformed_policy():
    tool_manager = _ApprovalToolManager()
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

    assert tool_manager.overrides["send_email"].enabled is True
    assert tool_manager.overrides["send_email"].timeout_seconds == 120
    assert tool_manager.overrides["approval_calc"] is None
    assert set(tool_manager.removed) == {"unsafe_tool", "string_timeout", "short_timeout", "bad_shape"}


@pytest.mark.asyncio
async def test_catalog_approval_defaults_load_before_assignment_overrides():
    tool_manager = _ApprovalToolManager()
    tool_manager.tools = {"send_email": object(), "approval_calc": object(), "short_timeout": object()}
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
    assert tool_manager.overrides["send_email"].enabled is True
    assert tool_manager.overrides["send_email"].timeout_seconds == 120
    assert tool_manager.overrides["approval_calc"].enabled is True
    assert tool_manager.overrides["approval_calc"].timeout_seconds == 90
    assert tool_manager.removed == ["short_timeout"]

    await AgentFactory._load_tool_config_overrides(FakeDB(), agent, "agent_123")  # type: ignore[arg-type]

    assert tool_manager.overrides["send_email"].enabled is True
    assert tool_manager.overrides["send_email"].timeout_seconds == 120
    assert tool_manager.overrides["approval_calc"] is None


@pytest.mark.asyncio
async def test_load_tool_config_overrides_does_not_block_agent_creation_on_db_failure():
    tool_manager = _ApprovalToolManager()
    agent = SimpleNamespace(tool_manager=tool_manager)
    mock_db = SimpleNamespace(get_agent_tool_configs=AsyncMock(side_effect=RuntimeError("db unavailable")))

    await AgentFactory._load_tool_config_overrides(mock_db, agent, "agent_123")  # type: ignore[arg-type]

    assert tool_manager.overrides == {}
    assert tool_manager.removed == []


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
            tool_type="customer_toolkit",
            metadata={"origin": "customer_toolkit", "toolkit_id": "acme_tools", "version": 1},
        )
    )
    agent_data = AgentConfig(
        id="agent_123",
        name="FactoryGateAgent",
        is_system_agent=True,
        enable_reflection=False,
    )
    mock_db = SimpleNamespace(get_agent=AsyncMock(return_value=agent_data))
    scoped_lookup = AsyncMock(return_value=[customer_tool])
    original_implementations = AgentFactory.list_implementations()

    try:
        AgentFactory.clear_registrations()
        AgentFactory.register_implementation("FactoryGateAgent", FactoryGateAgent)

        monkeypatch.setattr(
            "framework.agents.agent_factory.get_database",
            AsyncMock(return_value=mock_db),
        )
        monkeypatch.setattr("framework.agents.agent.tool_registry.get_capability_tools", lambda: {})
        monkeypatch.setattr(
            "framework.agents.agent.tool_registry.get_code_tools_for_agent", lambda _agent_name, **_kwargs: []
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.tool_registry.get_effective_tools_for_agent",
            scoped_lookup,
        )
        monkeypatch.setattr(
            "framework.agents.agent_factory.AgentFactory.ensure_implementations_registered",
            lambda: None,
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

        scoped_lookup.assert_awaited_once_with("FactoryGateAgent")
        assert agent.tool_manager.get_tool("customer_lookup") is customer_tool
        assert customer_tool.secure_execution is True
        assert customer_tool.sandbox_mode == "deno"
        assert "customer_lookup" in agent.resolve_selected_tool_names(None)
        assert agent.resolve_selected_tool_names(["tool-new-customer"]) == {"customer_lookup"}
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


@pytest.mark.asyncio
async def test_create_from_db_user_agent_reloads_assigned_code_tool_without_duplicate_registration(
    monkeypatch: pytest.MonkeyPatch,
):
    """Persisted assignments replace provisional decorator registrations for user agents."""

    assigned_tool = Tool(name="assigned_code_tool", description="Assigned code tool", func=lambda: None)
    agent_data = AgentConfig(
        id="agent_123",
        name="UserConfiguredAgent",
        is_system_agent=False,
        enable_reflection=False,
    )

    class AssignmentRows:
        @staticmethod
        def fetchall():
            return [(assigned_tool.name,)]

    class AssignmentSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, *_args, **_kwargs):
            return AssignmentRows()

    mock_db = SimpleNamespace(
        get_agent=AsyncMock(return_value=agent_data),
        async_session_factory=lambda: AssignmentSession(),
    )

    monkeypatch.setattr("framework.agents.agent_factory.get_database", AsyncMock(return_value=mock_db))
    monkeypatch.setattr("framework.agents.agent.tool_registry.get_capability_tools", lambda: {})
    monkeypatch.setattr(
        "framework.agents.agent.tool_registry.get_code_tools_for_agent",
        lambda _agent_name, **_kwargs: [assigned_tool],
    )
    monkeypatch.setattr(
        "framework.agents.agent_factory.tool_registry.get_tool",
        lambda name: assigned_tool if name == assigned_tool.name else None,
    )
    monkeypatch.setattr(AgentFactory, "_load_tool_catalog_approval_defaults", AsyncMock(return_value=None))
    monkeypatch.setattr(AgentFactory, "_load_tool_config_overrides", AsyncMock(return_value=None))
    monkeypatch.setattr(AgentFactory, "_load_agent_knowledge_bases", AsyncMock(return_value=None))
    monkeypatch.setattr(AgentFactory, "_load_sub_agents", AsyncMock(return_value=None))

    agent = await AgentFactory.create_from_db("agent_123")

    assert agent.tool_manager.get_tool("assigned_code_tool") is assigned_tool
