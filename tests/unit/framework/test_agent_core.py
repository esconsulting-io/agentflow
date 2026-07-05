"""
Optimized agent core tests using unified test utilities.

This test suite validates core agent functionality while using standardized
testing patterns from the unified utilities and correct Agent APIs.
"""

import pytest

from framework import tool
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.models.agent_models import AgentConfig
from framework.services import ServiceRegistry
from tests.conftest import create_unique_tool_copy
from tests.utils.unified_test_utils import TestServiceFactory

# Mark all tests in this module as unit tests
pytestmark = [pytest.mark.unit, pytest.mark.smoke]


class TestAgentInitialization:
    """Test agent initialization and basic setup."""

    def test_basic_agent_creation(self, full_test_environment, test_assertions):  # noqa: ARG002
        """Test basic agent creation with minimal parameters."""
        agent = Agent(name="TestAgent")

        assert agent.name == "TestAgent"
        assert len(agent.description) > 0, "Agent should have a meaningful description"
        assert agent.config is not None, "Agent should have configuration"
        assert agent.tool_manager is not None, "Agent should have tool manager"
        assert hasattr(agent, "llm_service"), "Agent should have LLM service access"

        # Use unified assertions
        test_assertions.assert_service_registered("llm_service")

    def test_agent_with_full_configuration(self, full_test_environment):  # noqa: ARG002
        """Test agent creation with complete configuration."""
        agent = Agent(
            name="FullTestAgent",
            description="A fully configured test agent",
            enable_reflection=True,
        )

        assert agent.name == "FullTestAgent"
        assert agent.description == "A fully configured test agent"
        # Fix: Access capabilities through config
        assert agent.config.enable_reflection is True

    def test_agent_initialization_with_llm_service(self, isolated_service_registry):  # noqa: ARG002
        """Test agent initialization with specific LLM service."""
        mock_llm = TestServiceFactory.create_mock_llm_service()
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent")

        # Verify agent uses the registered service
        assert agent.llm_service is mock_llm

    def test_service_factory_creates_real_agent(self):
        """The shared factory should instantiate the current Agent base class."""
        agent = TestServiceFactory.create_test_agent(
            name="FactoryAgent",
            description="Factory-created agent",
            enable_reflection=True,
            llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.2},
        )

        assert isinstance(agent, Agent)
        assert agent.name == "FactoryAgent"
        assert agent.description == "Factory-created agent"
        assert agent.config.enable_reflection is True
        assert agent.config.llm_config["model"] == "openai/gpt-5.4-mini"
        assert agent.config.llm_config["temperature"] == 0.2
        assert agent.llm_service is ServiceRegistry.get("llm_service")

    def test_agent_preserves_name_from_override_config(self, full_test_environment):  # noqa: ARG002
        """Explicit AgentConfig name must not be replaced by class-name fallback."""
        config = AgentConfig(name="MainAgent")
        agent = Agent(config=config)
        assert agent.name == "MainAgent"


class TestAgentToolManagement:
    """Test agent tool registration and management."""

    def test_tool_registration(self, full_test_environment, test_assertions):  # noqa: ARG002
        """Test basic tool registration."""

        # Fix: Create real Tool instance instead of Mock
        @tool(name="test_tool")
        @pytest.mark.asyncio
        async def test_function():
            """A test tool."""
            return "test_result"

        agent = Agent(name="TestAgent")
        tool_instance = create_unique_tool_copy(test_function)

        # Register the tool
        agent.register_tool(tool_instance)

        # Verify tool is registered
        assert agent.tool_manager.has_tool_id(tool_instance.id)
        test_assertions.assert_service_registered("llm_service")

    def test_bulk_tool_registration(self, full_test_environment):  # noqa: ARG002
        """Test registering multiple tools at once."""
        agent = Agent(name="TestAgent")

        # Create multiple real tools
        tools = []
        for i in range(3):

            @tool(name=f"test_tool_{i}")
            async def test_function(i=i):  # noqa: ARG001
                return f"result_{i}"

            tool_instance = create_unique_tool_copy(test_function)
            tools.append(tool_instance)

        # Register all tools
        for tool_instance in tools:
            agent.register_tool(tool_instance)

        # Verify all tools are registered
        for tool_instance in tools:
            assert agent.tool_manager.has_tool_id(tool_instance.id)

    def test_tool_listing(self, full_test_environment):  # noqa: ARG002
        """Test listing registered tools."""
        agent = Agent(name="TestAgent")

        # Create and register a tool
        @tool(name="listable_tool")
        async def listable_function():
            return "listable_result"

        tool_instance = create_unique_tool_copy(listable_function)
        agent.register_tool(tool_instance)

        # Test tool listing
        tools = agent.list_tools()
        assert len(tools) > 0
        assert "listable_tool" in tools


class TestAgentSubAgentManagement:
    """Test sub-agent registration and management."""

    def test_sub_agent_registration(self, full_test_environment):  # noqa: ARG002
        """Test basic sub-agent registration."""
        parent_agent = Agent(name="ParentAgent")

        # Create a sub-agent — post-W2.1 refactor, this must be a real SubAgent
        # (role=SUB_AGENT); plain Agent instances are rejected by register_sub_agent.
        sub_agent = SubAgent(name="SubAgent")

        # Register sub-agent
        parent_agent.register_sub_agent(sub_agent)

        # Verify sub-agent is in the registered sub-agents list
        assert "SubAgent" in parent_agent.list_sub_agents()
        assert len(parent_agent.list_sub_agents()) >= 1

    def test_multiple_sub_agents(self, full_test_environment):  # noqa: ARG002
        """Test registering multiple sub-agents."""
        parent_agent = Agent(name="ParentAgent")

        # Create multiple sub-agents
        sub_agent_names = []
        for i in range(3):
            sub_agent = SubAgent(name=f"SubAgent{i}")
            sub_agent_names.append(f"SubAgent{i}")
            parent_agent.register_sub_agent(sub_agent)

        # Fix: Use correct API to verify all sub-agents are registered
        registered_names = parent_agent.list_sub_agents()
        for name in sub_agent_names:
            assert name in registered_names


class TestAgentCapabilities:
    """Test agent capability management."""

    def test_reflection_capability(self, full_test_environment):  # noqa: ARG002
        """Test enabling the reflection capability."""
        agent = Agent(
            name="TestAgent",
            enable_reflection=True,
        )

        capabilities = agent.get_capabilities()
        assert capabilities["reflection"] is True


class TestAgentErrorHandling:
    """Test agent error handling and resilience."""

    def test_invalid_tool_registration(self, full_test_environment):  # noqa: ARG002
        """Test error handling for invalid tool registration."""
        agent = Agent(name="TestAgent")

        # Try to register invalid tool (None)
        with pytest.raises((ValueError, TypeError)):
            agent.register_tool(None)

    def test_duplicate_sub_agent_registration(self, full_test_environment):  # noqa: ARG002
        """Test error handling for duplicate sub-agent names."""
        parent_agent = Agent(name="ParentAgent")

        # Create two sub-agents with same name
        sub_agent1 = SubAgent(name="DuplicateName")
        sub_agent2 = SubAgent(name="DuplicateName")

        # First registration should succeed
        parent_agent.register_sub_agent(sub_agent1)

        # Second registration should raise error
        with pytest.raises(ValueError, match="already registered"):
            parent_agent.register_sub_agent(sub_agent2)


class TestAgentConfiguration:
    """Test agent configuration management."""

    def test_llm_config_override(self, full_test_environment):  # noqa: ARG002
        """Test LLM configuration override."""
        custom_config = {"model": "openai/gpt-5.4-mini", "temperature": 0.7, "max_tokens": 1000}

        agent = Agent(name="TestAgent", llm_config=custom_config)

        # Access through config
        assert agent.config.llm_config["model"] == "openai/gpt-5.4-mini"
        assert agent.config.llm_config["temperature"] == 0.7
        assert agent.config.llm_config["max_tokens"] == 1000

    def test_empty_llm_config_uses_defaults(self, full_test_environment):  # noqa: ARG002
        agent = Agent(name="TestAgent", llm_config={})

        assert agent.config.llm_config["model"] == "openai/gpt-5.4"
        assert agent.config.llm_config["temperature"] == 1.0

    def test_partial_llm_config_preserves_base_model(self, full_test_environment):  # noqa: ARG002
        base_config = AgentConfig(
            name="TestAgent",
            llm_config={"model": "anthropic/claude-sonnet-4-20250514", "temperature": 0.3},
        )

        agent = Agent(config=base_config, llm_config={"temperature": 0.7})

        assert agent.config.llm_config["model"] == "anthropic/claude-sonnet-4-20250514"
        assert agent.config.llm_config["temperature"] == 0.7

    def test_unset_override_llm_config_does_not_replace_base_model(self, full_test_environment):  # noqa: ARG002
        base_config = AgentConfig(
            name="BaseAgent",
            llm_config={"model": "anthropic/claude-sonnet-4-20250514", "temperature": 0.3},
        )
        override_config = AgentConfig(name="RenamedAgent")

        merged = AgentConfig.merge(base_config, override_config)

        assert merged.name == "RenamedAgent"
        assert merged.llm_config["model"] == "anthropic/claude-sonnet-4-20250514"
        assert merged.llm_config["temperature"] == 0.3

    def test_partial_agent_config_override_preserves_base_model(self, full_test_environment):  # noqa: ARG002
        base_config = AgentConfig(
            name="BaseAgent",
            llm_config={"model": "anthropic/claude-sonnet-4-20250514", "temperature": 0.3},
        )
        override_config = AgentConfig(name="RenamedAgent", llm_config={"temperature": 0.7})

        merged = AgentConfig.merge(base_config, override_config)

        assert merged.name == "RenamedAgent"
        assert merged.llm_config["model"] == "anthropic/claude-sonnet-4-20250514"
        assert merged.llm_config["temperature"] == 0.7

    def test_stringified_null_llm_config_model_is_rejected(self, full_test_environment):  # noqa: ARG002
        with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
            Agent(name="TestAgent", llm_config={"model": "null"})

    def test_non_object_llm_config_is_rejected(self, full_test_environment):  # noqa: ARG002
        with pytest.raises(ValueError, match="llm_config must be an object"):
            Agent(name="TestAgent", llm_config="")

    def test_system_prompt_configuration(self, full_test_environment):  # noqa: ARG002
        """Test system prompt configuration."""
        custom_prompt = "You are a helpful test assistant."
        agent = Agent(name="TestAgent", system_prompt=custom_prompt)

        assert agent.config.system_prompt == custom_prompt


class TestToolRegistrationPropagatesErrors:
    """Pin the W3.1b contract: tool registration failures raise, they don't warn-and-continue."""

    def test_register_capability_tools_raises_when_registry_rejects(
        self,
        full_test_environment,  # noqa: ARG002
        monkeypatch,
    ):
        """``_register_capability_tools`` must propagate registry errors."""
        from framework.registry import tool_registry

        def _boom() -> dict:
            raise RuntimeError("registry down")

        monkeypatch.setattr(tool_registry, "get_capability_tools", _boom)

        agent = Agent(name="CapRaiseAgent")
        with pytest.raises(RuntimeError, match="registry down"):
            agent._register_capability_tools()

    def test_register_agent_specific_tools_raises_when_registry_rejects(
        self,
        full_test_environment,  # noqa: ARG002
        monkeypatch,
    ):
        """``_register_agent_specific_tools`` must propagate registry errors."""
        from framework.registry import tool_registry

        def _boom(_name: str, **_kwargs) -> list:
            raise RuntimeError("registry down")

        monkeypatch.setattr(tool_registry, "get_code_tools_for_agent", _boom)

        agent = Agent(name="SpecificRaiseAgent")
        with pytest.raises(RuntimeError, match="registry down"):
            agent._register_agent_specific_tools()

    def test_reload_tools_from_registry_raises_instead_of_returning_zero(
        self,
        full_test_environment,  # noqa: ARG002
        monkeypatch,
    ):
        """``reload_tools_from_registry`` must raise, not return 0, on registry failure."""
        from framework.registry import tool_registry

        def _boom(_name: str, **_kwargs) -> list:
            raise RuntimeError("registry down")

        monkeypatch.setattr(tool_registry, "get_code_tools_for_agent", _boom)

        agent = Agent(name="ReloadRaiseAgent")
        with pytest.raises(RuntimeError, match="registry down"):
            agent.reload_tools_from_registry()
