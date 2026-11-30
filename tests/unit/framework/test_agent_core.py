"""
Optimized agent core tests using unified test utilities.

This test suite validates core agent functionality while using standardized
testing patterns from the unified utilities and correct Agent APIs.
"""

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.decorators.agent import agent
from framework.models.agent_models import AgentConfig
from framework.services import ServiceRegistry
from tests.utils.unified_test_utils import TestServiceFactory

# Mark all tests in this module as unit tests


class TestAgentInitialization:
    """Test agent initialization and basic setup."""

    def test_agent_with_full_configuration(self, full_test_environment):  # noqa: ARG002
        """Test agent creation with complete configuration."""
        agent = Agent(
            name="FullTestAgent",
            description="A fully configured test agent",
            llm_config={"model": "openai/gpt-5.4"},
        )

        assert agent.name == "FullTestAgent"
        assert agent.description == "A fully configured test agent"

    def test_agent_initialization_with_llm_service(self, isolated_service_registry):  # noqa: ARG002
        """Test agent initialization with specific LLM service."""
        mock_llm = TestServiceFactory.create_mock_llm_service()
        ServiceRegistry.register("llm_service", mock_llm)

        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})

        # Verify agent uses the registered service
        assert agent.llm_service is mock_llm

    def test_startup_reuses_transport_of_a_standalone_agent(self, isolated_service_registry, monkeypatch):
        from framework.bootstrap.startup import Application
        from framework.llm import litellm_service

        # A standalone agent can run before the ASGI application starts in the same process.
        create = TestServiceFactory.create_mock_llm_service()
        constructions = []

        def build(*, request_timeout):
            constructions.append(request_timeout)
            return create

        monkeypatch.setattr(litellm_service, "LiteLLMService", build)
        standalone = Agent(name="Standalone")
        assert standalone.llm_service is create
        app = Application()
        app._create_litellm_service()
        assert app.llm_service is standalone.llm_service
        assert Agent(name="Hosted").llm_service is standalone.llm_service
        assert constructions == [litellm_service.LITELLM_TIMEOUT]

    def test_agent_preserves_name_from_override_config(self, full_test_environment):  # noqa: ARG002
        """Explicit AgentConfig name must not be replaced by class-name fallback."""
        config = AgentConfig(name="MainAgent")
        agent = Agent(config=config)
        assert agent.name == "MainAgent"


@pytest.mark.parametrize(
    ("model", "response_format", "supported"),
    [
        ("openai/gpt-5.4-mini", {"type": "json_object"}, True),
        ("anthropic/claude-sonnet-4-6", {"type": "json_object"}, False),
        (
            "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "answer",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {"answer": {"type": "string"}},
                        "required": ["answer"],
                        "additionalProperties": False,
                    },
                },
            },
            False,
        ),
    ],
)
def test_main_agent_definition_enforces_response_format(model, response_format, supported):
    class FormatAgent(Agent):
        pass

    configure = agent(
        name="FormatAgent", llm_config={"model": model, "response_format": response_format}, icon="cpu_chip"
    )
    if supported:
        configured = configure(FormatAgent)
        assert configured._agent_config.llm_config["response_format"] == response_format
    else:
        with pytest.raises(ValueError, match="does not support"):
            configure(FormatAgent)


class TestAgentSubAgentManagement:
    """Test sub-agent registration and management."""

    def test_multiple_sub_agents(self, full_test_environment):  # noqa: ARG002
        """Test registering multiple sub-agents."""
        parent_agent = Agent(name="ParentAgent", llm_config={"model": "openai/gpt-5.4"})

        # Create multiple sub-agents
        sub_agent_names = []
        for i in range(3):
            sub_agent = SubAgent(name=f"SubAgent{i}", llm_config={"model": "openai/gpt-5.4"})
            sub_agent_names.append(f"SubAgent{i}")
            parent_agent.register_sub_agent(sub_agent)

        # Fix: Use correct API to verify all sub-agents are registered
        registered_names = parent_agent.list_sub_agents()
        for name in sub_agent_names:
            assert name in registered_names


class TestAgentCapabilities:
    """Test agent capability management."""


class TestAgentErrorHandling:
    """Test agent error handling and resilience."""

    def test_invalid_tool_registration(self, full_test_environment):  # noqa: ARG002
        """Test error handling for invalid tool registration."""
        agent = Agent(name="TestAgent", llm_config={"model": "openai/gpt-5.4"})

        # Try to register invalid tool (None)
        with pytest.raises((ValueError, TypeError)):
            agent.register_tool(None)

    def test_duplicate_sub_agent_registration(self, full_test_environment):  # noqa: ARG002
        """Test error handling for duplicate sub-agent names."""
        parent_agent = Agent(name="ParentAgent", llm_config={"model": "openai/gpt-5.4"})

        # Create two sub-agents with same name
        sub_agent1 = SubAgent(name="DuplicateName", llm_config={"model": "openai/gpt-5.4"})
        sub_agent2 = SubAgent(name="DuplicateName", llm_config={"model": "openai/gpt-5.4"})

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

    def test_empty_llm_config_stays_empty(self, full_test_environment):  # noqa: ARG002
        agent = Agent(name="TestAgent", llm_config={})

        assert agent.config.llm_config == {}

    def test_partial_llm_config_preserves_base_model(self, full_test_environment):  # noqa: ARG002
        base_config = AgentConfig(
            name="TestAgent",
            llm_config={"model": "anthropic/claude-sonnet-4-6", "temperature": 0.3},
        )

        agent = Agent(config=base_config, llm_config={"temperature": 0.7})

        assert agent.config.llm_config["model"] == "anthropic/claude-sonnet-4-6"
        assert agent.config.llm_config["temperature"] == 0.7

    def test_unset_override_llm_config_does_not_replace_base_model(self, full_test_environment):  # noqa: ARG002
        base_config = AgentConfig(
            name="BaseAgent",
            llm_config={"model": "anthropic/claude-sonnet-4-6", "temperature": 0.3},
        )
        override_config = AgentConfig(name="RenamedAgent")

        merged = AgentConfig.merge(base_config, override_config)

        assert merged.name == "RenamedAgent"
        assert merged.llm_config["model"] == "anthropic/claude-sonnet-4-6"
        assert merged.llm_config["temperature"] == 0.3

    def test_partial_agent_config_override_preserves_base_model(self, full_test_environment):  # noqa: ARG002
        base_config = AgentConfig(
            name="BaseAgent",
            llm_config={"model": "anthropic/claude-sonnet-4-6", "temperature": 0.3},
        )
        override_config = AgentConfig(name="RenamedAgent", llm_config={"temperature": 0.7})

        merged = AgentConfig.merge(base_config, override_config)

        assert merged.name == "RenamedAgent"
        assert merged.llm_config["model"] == "anthropic/claude-sonnet-4-6"
        assert merged.llm_config["temperature"] == 0.7

    def test_stringified_null_llm_config_model_is_rejected(self, full_test_environment):  # noqa: ARG002
        with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
            Agent(name="TestAgent", llm_config={"model": "null"})

    def test_non_object_llm_config_is_rejected(self, full_test_environment):  # noqa: ARG002
        with pytest.raises(ValueError, match="llm_config must be an object"):
            Agent(name="TestAgent", llm_config="")
