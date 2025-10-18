"""
Simplified agent defaults for prompt blocks.
"""

# Default block lists per agent - flattened and simplified
AGENT_DEFAULT_BLOCKS: dict[str, list[str]] = {
    "default": [
        "role",
        "communication",
        "instructions",
        "answer_format",
        "ui_formatting",
        "data_analysis",
        "tool_guidance",
        "error_handling",
    ],
    "MasterAgent": [
        "role",
        "communication",
        "instructions",
        "answer_format",
        "ui_formatting",
        "data_analysis",
        "tool_guidance",
        "error_handling",
        "datetime",
    ],
    "SalesforceAgent": [
        "role",
        "background",
        "communication",
        "instructions",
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
        "tool_guidance",
        "error_handling",
        "datetime",
    ],
    "syncly_agent": [
        "role",
        "communication",
        "instructions",
        "answer_format",
        "ui_formatting",
        "data_analysis",
        "tool_guidance",
        "error_handling",
        "datetime",
    ],
}


def get_agent_default_blocks(agent_name: str) -> list[str]:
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


def list_all_agents() -> list[str]:
    """List all registered agent names."""
    return list(AGENT_DEFAULT_BLOCKS.keys())


# Backwards-compatibility shim for older tests expecting a registry class
class PromptTemplateRegistry:
    _registry: dict[str, dict[str, list[str]]] = {
        name: {
            "core": blocks,
            "capabilities": [b for b in blocks if b not in ("role", "communication", "instructions", "answer_format")],
            "execution": [],
            "context": [
                b
                for b in blocks
                if b
                in (
                    "datetime",
                    "salesforce_mappings",
                    "salesforce_user_summary",
                    "salesforce_fiscal_quarters",
                    "salesforce_rep_hierarchy",
                )
            ],
        }
        for name, blocks in AGENT_DEFAULT_BLOCKS.items()
    }

    @classmethod
    def get_defaults(cls, agent_name: str) -> dict[str, list[str]]:
        agent_name_lower = agent_name.lower()
        for key, config in cls._registry.items():
            if key.lower() == agent_name_lower:
                return {
                    "core": config.get("core", []).copy(),
                    "capabilities": config.get("capabilities", []).copy(),
                    "execution": config.get("execution", []).copy(),
                    "context": config.get("context", []).copy(),
                }
        # Fallback to default
        return cls.get_defaults("default")

    @classmethod
    def get_all_block_ids(cls, agent_name: str) -> list[str]:
        defaults = cls.get_defaults(agent_name)
        # Merge all categories preserving order: core -> capabilities -> execution -> context
        result: list[str] = []
        for category in ("core", "capabilities", "execution", "context"):
            for block in defaults.get(category, []):
                if block not in result:
                    result.append(block)
        return result

    @classmethod
    def register_agent(cls, agent_name: str, config: dict[str, list[str]]) -> None:
        # Minimal validation and registration
        cls._registry[agent_name] = {
            "core": list(config.get("core", [])),
            "capabilities": list(config.get("capabilities", [])),
            "execution": list(config.get("execution", [])),
            "context": list(config.get("context", [])),
        }


# Older API alias used by tests
def get_agent_defaults(agent_name: str) -> dict[str, list[str]]:
    return PromptTemplateRegistry.get_defaults(agent_name)


# Backwards compatibility - old name
AgentRegistry = PromptTemplateRegistry
