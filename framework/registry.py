"""
Framework Registry

This module provides centralized registration for tools.
It maintains shared instances to prevent duplication and provides capability control.

Note: With DB-first architecture, sub-agent relationships are managed via the
agent_subagents table, not through in-memory registration.
"""

import threading
from collections import defaultdict
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.tools.tool import Tool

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
        self._tool_target_agents: dict[str, set[str]] = defaultdict(set)  # tool_name -> agent_names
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

            logger.debug(f"Registered new tool '{tool_name}' (ID: {tool.id}) for agents: {target_agents or 'all'}")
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
                "capability_tools": len(self._capability_tools & set(self._tools_by_name.keys())),
                "tools_with_targets": len([name for name, targets in self._tool_target_agents.items() if targets]),
                "tool_names": list(self._tools_by_name.keys()),
            }

    async def load_from_database(self) -> int:
        """
        Load tool-agent assignments from the database (agent_tools table).
        
        This populates the _tool_target_agents mapping from DB, ensuring
        runtime tool availability matches what's configured in the database.
        
        Note: This only loads the agent_tools assignments, not the tool
        definitions themselves. Tool instances must still be registered
        via register_tool() (typically by importing tool modules).
        
        Returns:
            Number of tool-agent assignments loaded
        """
        from framework.database.connection import get_database
        
        db = await get_database()
        if not db or not hasattr(db, "async_session_factory"):
            logger.warning("Database not available for loading tool assignments")
            return 0
        
        try:
            from sqlalchemy import text
            
            async with db.async_session_factory() as session:
                # Load all active tool-agent assignments
                result = await session.execute(
                    text("""
                        SELECT at.agent_id, at.tool_name, a.name as agent_name
                        FROM agent_tools at
                        JOIN agents a ON at.agent_id = a.agent_id
                        WHERE at.is_active = true AND a.is_active = true
                    """)
                )
                assignments = result.fetchall()
            
            with self._lock:
                # Clear existing target agents (will be repopulated from DB)
                self._tool_target_agents.clear()
                
                for row in assignments:
                    tool_name = row.tool_name
                    agent_name = row.agent_name
                    self._tool_target_agents[tool_name].add(agent_name)
            
            logger.info(f"Loaded {len(assignments)} tool-agent assignments from database")
            return len(assignments)
            
        except Exception as e:
            logger.error(f"Failed to load tool assignments from database: {e}")
            return 0


# Global instance
global_tool_registry = GlobalToolRegistry()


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
