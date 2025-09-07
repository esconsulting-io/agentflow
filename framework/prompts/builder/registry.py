"""
Simplified agent defaults for prompt blocks.
"""

from typing import Dict, List, Optional

# Default block lists per agent - flattened and simplified
AGENT_DEFAULT_BLOCKS: Dict[str, List[str]] = {
    "default": [
        "role", "communication", "instructions", "answer_format",
        "ui_formatting", "data_analysis", "tool_guidance", "error_handling"
    ],
    
    "MasterAgent": [
        "role", "communication", "instructions", "answer_format",
        "ui_formatting", "data_analysis", "tool_guidance", "error_handling",
        "planning", "reasoning", "reflection", "datetime"
    ],
    
    "SalesforceAgent": [
        "role", "background", "communication", "instructions",
        "salesforce_operations", "tool_guidance", "error_handling",
        "datetime", "salesforce_mappings", "salesforce_user_summary"
    ],
    
    "MeetingsAgent": [
        "role", "background", "communication", "instructions",
        "tool_guidance", "error_handling", "datetime"
    ],
    
    "syncly_agent": [
        "role", "communication", "instructions", "answer_format",
        "ui_formatting", "data_analysis", "tool_guidance", "error_handling", "datetime"
    ]
}


def get_agent_default_blocks(agent_name: str) -> List[str]:
    """Get default block list for an agent."""
    # Try exact match first
    if agent_name in AGENT_DEFAULT_BLOCKS:
        return AGENT_DEFAULT_BLOCKS[agent_name].copy()
    
    # Try case-insensitive match
    agent_name_lower = agent_name.lower()
    for key, blocks in AGENT_DEFAULT_BLOCKS.items():
        if key.lower() == agent_name_lower:
            return blocks.copy()
    
    # Fallback to default
    return AGENT_DEFAULT_BLOCKS["default"].copy()


def list_all_agents() -> List[str]:
    """List all registered agent names."""
    return list(AGENT_DEFAULT_BLOCKS.keys())