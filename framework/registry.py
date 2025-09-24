"""
Framework Registry

This module provides centralized registration for agents, sub-agents, and tools.
It maintains shared instances to prevent duplication and provides capability control.
"""

import threading
import uuid
from collections import defaultdict
from typing import Any

from .agents.sub_agent import SubAgent
from .logging.enhanced_logger import get_logger
from .tools.tool import Tool

logger = get_logger()


class GlobalToolRegistry:
    """
    Global registry for shared tool instances.

    Prevents tool duplication by maintaining shared instances across all agents.
    Each tool function gets exactly one Tool instance, shared across all agents that need it.

    Features:
    - Shared tool instances prevent memory waste and duplication logs
    - Capability tools can be enabled/disabled per agent via enable_* flags
    - Thread-safe registration and retrieval
    - Support for agent-specific tool targeting
    """

    def __init__(self):
        self._tools_by_name: dict[str, Tool] = {}
        self._tools_by_id: dict[str, Tool] = {}
        self._tool_target_agents: dict[str, set[str]] = defaultdict(
            set
        )  # tool_name -> agent_names
        self._capability_tools: set[str] = {
            "retrieval",
            "planning",
            "reasoning",
            "reflection",
        }
        self._lock = threading.RLock()

        logger.debug("GlobalToolRegistry initialized")

    def register_tool(self, tool: Tool, target_agents: list[str] | None = None) -> Tool:
        """
        Register a tool in the global registry.

        If a tool with the same name already exists, returns the existing instance
        to ensure shared usage across all agents.

        Args:
            tool: Tool instance to register
            target_agents: List of agent names this tool should be available to

        Returns:
            The registered tool instance (may be existing if name matches)
        """
        with self._lock:
            tool_name = tool.name

            # Check if tool already exists
            if tool_name in self._tools_by_name:
                existing_tool = self._tools_by_name[tool_name]
                logger.debug(
                    f"Tool '{tool_name}' already registered, returning existing instance (ID: {existing_tool.id})"
                )

                # Update target agents for existing tool
                if target_agents:
                    self._tool_target_agents[tool_name].update(target_agents)

                return existing_tool

            # Register new tool
            self._tools_by_name[tool_name] = tool
            self._tools_by_id[tool.id] = tool

            # Set target agents
            if target_agents:
                self._tool_target_agents[tool_name].update(target_agents)

            logger.debug(
                f"Registered new tool '{tool_name}' (ID: {tool.id}) for agents: {target_agents or 'all'}"
            )
            return tool

    def get_tool(self, name_or_id: str) -> Tool | None:
        """Get a tool by name or ID."""
        with self._lock:
            # Try by name first
            if name_or_id in self._tools_by_name:
                return self._tools_by_name[name_or_id]

            # Try by ID
            if name_or_id in self._tools_by_id:
                return self._tools_by_id[name_or_id]

            return None

    def get_tools_for_agent(self, agent_name: str) -> list[Tool]:
        """
        Get all tools available to a specific agent.

        Args:
            agent_name: Name of the agent

        Returns:
            List of Tool instances available to this agent
        """
        with self._lock:
            available_tools = []

            for tool_name, tool in self._tools_by_name.items():
                # Check if tool is targeted to this agent or has no specific target
                target_agents = self._tool_target_agents.get(tool_name, set())

                if not target_agents or agent_name in target_agents:
                    available_tools.append(tool)

            return available_tools

    def list_all_tools(self) -> list[Tool]:
        """Get all registered tools."""
        with self._lock:
            return list(self._tools_by_name.values())

    def is_capability_tool(self, tool_name: str) -> bool:
        """Check if a tool is a capability tool."""
        return tool_name in self._capability_tools

    def get_capability_tools(self) -> dict[str, Tool]:
        """Get all capability tools."""
        with self._lock:
            capability_tools = {}
            for name in self._capability_tools:
                if name in self._tools_by_name:
                    capability_tools[name] = self._tools_by_name[name]
            return capability_tools

    def clear(self) -> None:
        """Clear all registered tools (useful for testing)."""
        with self._lock:
            self._tools_by_name.clear()
            self._tools_by_id.clear()
            self._tool_target_agents.clear()
            logger.debug("GlobalToolRegistry cleared")

    def get_stats(self) -> dict[str, Any]:
        """Get registry statistics."""
        with self._lock:
            return {
                "total_tools": len(self._tools_by_name),
                "capability_tools": len(
                    self._capability_tools & set(self._tools_by_name.keys())
                ),
                "tools_with_targets": len(
                    [
                        name
                        for name, targets in self._tool_target_agents.items()
                        if targets
                    ]
                ),
                "tool_names": list(self._tools_by_name.keys()),
            }


class SubAgentRegistrationManager:
    """
    Manager for deferred sub-agent registrations.

    Handles automatic registration of decorated sub-agents with their master agents.
    """

    def __init__(self):
        self._pending_registrations: list[dict[str, Any]] = []
        self._lock = threading.RLock()

        logger.debug("SubAgentRegistrationManager initialized")

    def register_for_auto_registration(
        self,
        sub_agent_class: type[SubAgent],
        master_agent_names: list[str],
        config: dict[str, Any],
    ) -> None:
        """
        Register a sub-agent class for automatic registration with master agents.

        Args:
            sub_agent_class: SubAgent class to register
            master_agent_names: List of master agent names to register with
            config: Configuration dict from decorator
        """
        with self._lock:
            registration_info = {
                "sub_agent_class": sub_agent_class,
                "master_agent_names": master_agent_names,
                "config": config,
                "registration_id": str(uuid.uuid4()),
            }

            self._pending_registrations.append(registration_info)
            logger.debug(
                f"Queued sub-agent '{config.get('name', sub_agent_class.__name__)}' for auto-registration with: {master_agent_names}"
            )

    def process_pending_registrations(
        self, agent_registry, cleanup_processed: bool = False
    ) -> None:
        """
        Process all pending sub-agent registrations.

        Args:
            agent_registry: Agent registry to register sub-agents with
            cleanup_processed: If True, remove successfully processed registrations from memory
                              (disabled by default to maintain test compatibility)
        """
        with self._lock:
            processed = []

            for registration_info in self._pending_registrations:
                try:
                    sub_agent_class = registration_info["sub_agent_class"]
                    master_agent_names = registration_info["master_agent_names"]
                    config = registration_info["config"]

                    # Create sub-agent instance
                    sub_agent_instance = sub_agent_class()

                    # Register with each target master agent
                    for master_agent_name in master_agent_names:
                        master_agent = agent_registry.get(master_agent_name)
                        if master_agent:
                            # Check if sub-agent is already registered to avoid duplicate registration errors
                            if (
                                hasattr(master_agent, "_sub_agents")
                                and sub_agent_instance.name in master_agent._sub_agents
                            ):
                                logger.debug(
                                    f"Sub-agent '{sub_agent_instance.name}' already registered with master agent '{master_agent_name}' - skipping"
                                )
                            else:
                                master_agent.register_sub_agent(sub_agent_instance)
                                logger.info(
                                    f"Auto-registered sub-agent '{sub_agent_instance.name}' with master agent '{master_agent_name}'"
                                )
                        else:
                            logger.warning(
                                f"Master agent '{master_agent_name}' not found for sub-agent '{sub_agent_instance.name}'"
                            )

                    processed.append(registration_info)

                except Exception as e:
                    logger.error(
                        f"Failed to process sub-agent registration: {e}", exc_info=True
                    )

            # Optional cleanup: remove processed registrations to prevent memory leaks
            # Only do this if explicitly requested (disabled by default for test compatibility)
            if cleanup_processed and processed:
                # Safe cleanup: only remove items that were successfully processed
                original_count = len(self._pending_registrations)
                self._pending_registrations = [
                    item
                    for item in self._pending_registrations
                    if item not in processed
                ]
                removed_count = original_count - len(self._pending_registrations)
                if removed_count > 0:
                    logger.debug(
                        f"Cleaned up {removed_count} processed registrations from memory"
                    )

            logger.info(f"Processed {len(processed)} sub-agent auto-registrations")

    def get_pending_count(self) -> int:
        """Get number of pending registrations."""
        with self._lock:
            return len(self._pending_registrations)


# Global instances
global_tool_registry = GlobalToolRegistry()
sub_agent_registration_manager = SubAgentRegistrationManager()


# Convenience functions for global access
def register_tool_globally(tool: Tool, target_agents: list[str] | None = None) -> Tool:
    """Register a tool in the global registry."""
    return global_tool_registry.register_tool(tool, target_agents)


def get_global_tool(name_or_id: str) -> Tool | None:
    """Get a tool from the global registry."""
    return global_tool_registry.get_tool(name_or_id)


def get_tools_for_agent_globally(agent_name: str) -> list[Tool]:
    """Get all tools available to a specific agent from global registry."""
    return global_tool_registry.get_tools_for_agent(agent_name)


def register_sub_agent_for_auto_registration(
    sub_agent_class: type[SubAgent],
    master_agent_names: list[str],
    config: dict[str, Any],
) -> None:
    """Register a sub-agent for automatic registration."""
    sub_agent_registration_manager.register_for_auto_registration(
        sub_agent_class, master_agent_names, config
    )


def process_pending_sub_agent_registrations(agent_registry) -> None:
    """Process all pending sub-agent registrations."""
    sub_agent_registration_manager.process_pending_registrations(agent_registry)


# Note: Deprecated registry shim functions removed. Use SubAgentRegistrationManager and GlobalToolRegistry instead.
