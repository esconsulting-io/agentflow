"""Code-owned agent registrations, independent of database-backed tool loading."""

from __future__ import annotations

from agentflow_core.agent_catalog.definitions import agent_definitions
import agentflow_core.agents as agent_types
from agentflow_core.agents.discovery import register_agent_package
from agentflow_core.config.settings import AGENTFLOW_AGENT_PACKAGES
from agentflow_core.content_sources.registry import registering_report
from agentflow_core.installation import loader
from agentflow_core.models.agent_models import AgentAccess
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger(__name__)


class AgentImplementations:
    """Share registered implementations between access checks and the agent factory."""

    # Mapping of agent name to implementation class
    _implementations: dict[str, type[agent_types.Agent]] = {}
    _implementation_packages_loaded = False

    @classmethod
    def ensure_implementations_registered(cls) -> None:
        """
        Ensure system agent implementations are registered in this process.

        Worker processes do not run API lifespan startup, so they must bootstrap
        agent implementations explicitly before create_from_db().
        """

        # The loader caches completed compositions and preserves failures. Extension
        # callbacks may register individual agents before package discovery runs.
        loader.load_configured_extensions()
        if AgentImplementations._implementation_packages_loaded:
            return
        for package_name in AGENTFLOW_AGENT_PACKAGES:
            register_agent_package(package_name)
        if not cls._implementations:
            raise RuntimeError("Agent implementation bootstrap completed but no implementations were registered.")
        AgentImplementations._implementation_packages_loaded = True

    @classmethod
    def register_implementation(cls, agent_name: str, implementation_class: type[agent_types.Agent]) -> None:
        """
        Register an agent implementation class.

        Args:
            agent_name: The agent name (e.g., 'MainAgent', 'RecordsAgent')
            implementation_class: The Python class implementing this agent

        Raises:
            ValueError: If agent name is already registered
        """
        if agent_name in cls._implementations:
            existing = cls._implementations[agent_name]
            if existing != implementation_class:
                raise ValueError(f"Agent '{agent_name}' already registered to {existing.__name__}")
            # Same class, just return
            return

        cls._implementations[agent_name] = implementation_class
        if (report := registering_report.get()) is not None:
            report.add("agent", agent_name)
        logger.debug(f"Registered agent implementation: {agent_name} -> {implementation_class.__name__}")

    @classmethod
    def list_implementations(cls) -> dict[str, type[agent_types.Agent]]:
        """
        Get all registered implementations.

        Returns:
            Dictionary mapping agent names to implementation classes
        """
        return cls._implementations.copy()

    @classmethod
    def is_registered(cls, agent_name: str) -> bool:
        """
        Check if an agent has a registered implementation.

        Args:
            agent_name: Agent name to check

        Returns:
            True if registered, False otherwise
        """
        return agent_name in cls._implementations

    @classmethod
    def is_sub_agent(cls, agent_name: str) -> bool:
        """Return whether the registered code implementation is a sub-agent."""
        cls.ensure_implementations_registered()
        implementation = cls._implementations.get(agent_name)
        return implementation is not None and issubclass(implementation, agent_types.SubAgent)

    @classmethod
    def inherits_parent_tools(cls, agent_name: str) -> bool:
        """Return whether the agent's implementation class inherits its parent's tools.

        Agents flagged this way (e.g. ``DefaultSubAgent``) expose the
        dispatching parent's plain-tool scope; of their own assignments they
        keep only the background-only tools — so they are unusable as a
        conversation root. Only code-based system agents
        can set the flag; user-created sub-agents have no implementation class
        and always return ``False``.
        """
        cls.ensure_implementations_registered()
        impl_class = cls._implementations.get(agent_name)
        return bool(getattr(impl_class, "_inherit_parent_tools", False))

    @classmethod
    def agent_access(cls, agent_name: str) -> AgentAccess:
        """Read access restrictions from code, never mutable tenant metadata; database-only agents are open."""
        cls.ensure_implementations_registered()
        implementation = cls._implementations.get(agent_name)
        return "everyone" if implementation is None else implementation._agent_definition.access

    @classmethod
    def clear_registrations_for_testing(cls) -> None:
        """
        Clear all registered implementations.

        Useful for testing.
        """
        cls._implementations.clear()
        AgentImplementations._implementation_packages_loaded = False
        logger.debug("Cleared all agent implementations")


# Install the lookup only. Extension discovery stays lazy until a consumer asks for metadata.
agent_definitions.set(AgentImplementations)
