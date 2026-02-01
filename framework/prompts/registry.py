"""
Agent prompt block registry.

Maps agent names to their default prompt blocks.
"""

AGENT_BLOCKS: dict[str, list[str]] = {
    "default": [
        "role",
        "communication",
        "instructions",
        "ui_formatting",
        "source_attribution",
        "tool_guidance",
        "error_handling",
        "knowledge_bases",
    ],
    "MainAgent": [
        "role",
        "background",
        "capabilities",
        "communication",
        "instructions",
        "ui_formatting",
        "source_attribution",
        "tool_guidance",
        "error_handling",
        "knowledge_bases",
        "datetime",
    ],
    "SalesforceAgent": [
        "role",
        "background",
        "communication",
        "instructions",
        "ui_formatting",
        "salesforce_operations",
        "tool_guidance",
        "error_handling",
        "datetime",
        "salesforce_mappings",
        "salesforce_user_summary",
    ],
    "MeetingsAgent": [
        "role",
        "background",
        "communication",
        "instructions",
        "ui_formatting",
        "tool_guidance",
        "error_handling",
        "datetime",
    ],
    "EmailsAgent": [
        "role",
        "background",
        "communication",
        "instructions",
        "ui_formatting",
        "tool_guidance",
        "error_handling",
        "datetime",
    ],
}


def get_agent_blocks(agent_name: str) -> list[str]:
    """Get default block list for an agent."""
    if agent_name in AGENT_BLOCKS:
        return AGENT_BLOCKS[agent_name].copy()
    
    for key, blocks in AGENT_BLOCKS.items():
        if key.lower() == agent_name.lower():
            return blocks.copy()
    
    return AGENT_BLOCKS["default"].copy()


def list_agents() -> list[str]:
    """List all registered agent names."""
    return list(AGENT_BLOCKS.keys())


__all__ = ["AGENT_BLOCKS", "get_agent_blocks", "list_agents"]
