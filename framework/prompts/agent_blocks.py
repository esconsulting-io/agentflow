"""
Agent prompt block registry.

Maps agent names to their default prompt blocks.
"""

AGENT_BLOCKS: dict[str, list[str]] = {
    "default": [
        "role",
        "communication",
        "instructions",
        "ui_core",
        "tool_guidance",
        "error_handling",
    ],
    "MainAgent": [
        "soul",
        "role",
        "constitution",
        "communication",
        "instructions",
        "answer_format",
        "tool_guidance",
        "action_guidance",
        "cached_results",
        "error_handling",
        "ui_core",
    ],
    "MeetingsAgent": [
        "role",
        "sub_agent_context",
        "communication",
        "instructions",
        "answer_format",
        "tool_guidance",
        "cached_results",
        "mentions",
        "citations",
        "error_handling",
    ],
    "EmailsAgent": [
        "role",
        "sub_agent_context",
        "communication",
        "instructions",
        "answer_format",
        "tool_guidance",
        "cached_results",
        "mentions",
        "citations",
        "error_handling",
    ],
    "RecordsAgent": [
        "role",
        "sub_agent_context",
        "communication",
        "instructions",
        "answer_format",
        "tool_guidance",
        "cached_results",
        "mentions",
        "citations",
        "error_handling",
    ],
    "TasksAgent": [
        "role",
        "sub_agent_context",
        "communication",
        "instructions",
        "answer_format",
        "tool_guidance",
        "cached_results",
        "mentions",
        "citations",
        "error_handling",
    ],
    "ResearchAgent": [
        "role",
        "sub_agent_context",
        "communication",
        "instructions",
        "answer_format",
        "tool_guidance",
        "cached_results",
        "mentions",
        "citations",
        "error_handling",
    ],
    # GeneralSubAgent — autonomous delegated agent with MainAgent-like capabilities.
    # Has soul + constitution (like MainAgent) but no instructions/answer_format
    # because it receives task-specific instructions via delegation messages.
    "SubAgent": [
        "soul",
        "role",
        "constitution",
        "communication",
        "tool_guidance",
        "cached_results",
        "mentions",
        "citations",
        "error_handling",
        "ui_core",
    ],
}


def get_agent_blocks(agent_name: str) -> list[str]:
    """Get default block list for an agent.

    Static blocks from AGENT_BLOCKS are returned first, then any artifact
    types that declare this agent in their ``agent`` parameter are appended
    automatically (see ``artifact(..., agent=[...])``).
    """
    if agent_name in AGENT_BLOCKS:
        blocks = AGENT_BLOCKS[agent_name].copy()
    else:
        matched = None
        for key, static_blocks in AGENT_BLOCKS.items():
            if key.lower() == agent_name.lower():
                matched = static_blocks
                break
        blocks = (matched or AGENT_BLOCKS["default"]).copy()

    from framework.artifacts.artifact import ARTIFACTS

    for type_name, spec in ARTIFACTS.items():
        if spec.agents and agent_name in spec.agents:
            block_id = f"artifact_{type_name}"
            if block_id not in blocks:
                blocks.append(block_id)

    return blocks


def list_agents() -> list[str]:
    """List all registered agent names."""
    return list(AGENT_BLOCKS.keys())


__all__ = ["AGENT_BLOCKS", "get_agent_blocks", "list_agents"]
