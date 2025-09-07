"""
Agent registry for managing agent-specific prompt defaults.

This module provides a centralized way to configure default prompt blocks
for different agent types.
"""

from typing import Dict, List, Optional
from ..models.builder_models import PromptBlockCategory

# Agent defaults registry
# Maps agent names to their default prompt block configurations
AGENT_DEFAULTS: Dict[str, Dict[str, List[str]]] = {
    "default": {
        "core": ["role", "communication", "instructions", "answer_format"],
        "capabilities": ["ui_formatting", "data_analysis", "tool_guidance", "error_handling"],
        "execution": [],
        "context": []
    },
    
    "MasterAgent": {
        "core": ["role", "communication", "instructions", "answer_format"],
        "capabilities": ["ui_formatting", "data_analysis", "tool_guidance", "error_handling"],
        "execution": ["planning", "reasoning", "reflection"],
        "context": ["datetime"]
    },
    
    "SalesforceAgent": {
        "core": ["role", "background", "communication", "instructions"],
        "capabilities": ["salesforce_operations", "tool_guidance", "error_handling"],
        "execution": [],
        "context": ["datetime"]
    },
    
    "MeetingsAgent": {
        "core": ["role", "background", "communication", "instructions"],
        "capabilities": ["tool_guidance", "error_handling"],
        "execution": [],
        "context": ["datetime"]
    },
    
    "syncly_agent": {
        "core": ["role", "communication", "instructions", "answer_format"],
        "capabilities": ["ui_formatting", "data_analysis", "tool_guidance", "error_handling"],
        "execution": [],
        "context": ["datetime"]
    }
}

# Block priorities for ordering
BLOCK_PRIORITIES: Dict[str, int] = {
    # Core blocks (highest priority)
    "role": 1000,
    "background": 950,
    "communication": 900,
    "instructions": 850,
    "answer_format": 800,
    
    # Capability blocks (medium priority)
    "ui_formatting": 700,
    "salesforce_operations": 680,
    "data_analysis": 650,
    "tool_guidance": 600,
    "error_handling": 550,
    
    # Execution blocks (lower priority)
    "planning": 400,
    "reasoning": 350,
    "reflection": 300,
    
    # Context blocks (lowest priority)
    "datetime": 200,
    "examples": 150,
    "custom": 100
}


class AgentRegistry:
    """Registry for managing agent-specific configurations."""
    
    @staticmethod
    def get_defaults(agent_name: str) -> Dict[str, List[str]]:
        """
        Get default block configuration for an agent.
        
        Args:
            agent_name: Name of the agent
            
        Returns:
            Dictionary mapping categories to block lists
        """
        # Try exact match first
        if agent_name in AGENT_DEFAULTS:
            return AGENT_DEFAULTS[agent_name].copy()
        
        # Try case-insensitive match
        agent_name_lower = agent_name.lower()
        for key, config in AGENT_DEFAULTS.items():
            if key.lower() == agent_name_lower:
                return config.copy()
        
        # Fallback to default
        return AGENT_DEFAULTS["default"].copy()
    
    @staticmethod
    def get_all_block_ids(agent_name: str) -> List[str]:
        """
        Get all default block IDs for an agent.
        
        Args:
            agent_name: Name of the agent
            
        Returns:
            List of block IDs
        """
        defaults = AgentRegistry.get_defaults(agent_name)
        all_blocks = []
        for category_blocks in defaults.values():
            all_blocks.extend(category_blocks)
        return all_blocks
    
    @staticmethod
    def get_block_priority(block_id: str) -> int:
        """
        Get priority for a block.
        
        Args:
            block_id: ID of the block
            
        Returns:
            Priority value (higher = earlier in prompt)
        """
        return BLOCK_PRIORITIES.get(block_id, 0)
    
    @staticmethod
    def register_agent(
        agent_name: str, 
        defaults: Dict[str, List[str]]
    ) -> None:
        """
        Register a new agent configuration.
        
        Args:
            agent_name: Name of the agent
            defaults: Default block configuration
        """
        AGENT_DEFAULTS[agent_name] = defaults
    
    @staticmethod
    def list_agents() -> List[str]:
        """
        List all registered agent names.
        
        Returns:
            List of agent names
        """
        return list(AGENT_DEFAULTS.keys())
    
    @staticmethod
    def add_block_priority(block_id: str, priority: int) -> None:
        """
        Add or update block priority.
        
        Args:
            block_id: ID of the block
            priority: Priority value
        """
        BLOCK_PRIORITIES[block_id] = priority


def get_agent_defaults(agent_name: str) -> Dict[str, List[str]]:
    """
    Convenience function to get agent defaults.
    
    Args:
        agent_name: Name of the agent
        
    Returns:
        Dictionary mapping categories to block lists
    """
    return AgentRegistry.get_defaults(agent_name)


def configure_agent_blocks(
    agent_name: str,
    core_blocks: Optional[List[str]] = None,
    capability_blocks: Optional[List[str]] = None,
    execution_blocks: Optional[List[str]] = None,
    context_blocks: Optional[List[str]] = None
) -> None:
    """
    Configure blocks for an agent.
    
    Args:
        agent_name: Name of the agent
        core_blocks: Core block IDs
        capability_blocks: Capability block IDs  
        execution_blocks: Execution block IDs
        context_blocks: Context block IDs
    """
    config = {
        "core": core_blocks or [],
        "capabilities": capability_blocks or [],
        "execution": execution_blocks or [],
        "context": context_blocks or []
    }
    
    AgentRegistry.register_agent(agent_name, config) 