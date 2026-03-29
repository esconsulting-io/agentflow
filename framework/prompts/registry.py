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
        "tool_guidance",
        "available_skills",
        "cached_results",
        "error_handling",
        "ui_core",
        "artifact_draft_email",
        "artifact_draft_meeting_invite",
        "artifact_draft_slack_message",
        "artifact_slack_channel_history",
        "artifact_slack_thread_history",
        "artifact_records_table",
        "artifact_company_news",
        "artifact_account_summary",
        "artifact_account_recommendations",
        "artifact_account_health",
    ],
    "SalesforceAgent": [
        "role",
        "sub_agent_context",
        "tool_guidance",
        "crm_operations",
        "available_skills",
        "cached_results",
        "error_handling",
    ],
    "MeetingsAgent": [
        "role",
        "sub_agent_context",
        "tool_guidance",
        "artifact_draft_meeting_invite",
        "available_skills",
        "cached_results",
        "error_handling",
    ],
    "EmailsAgent": [
        "role",
        "sub_agent_context",
        "tool_guidance",
        "artifact_draft_email",
        "available_skills",
        "cached_results",
        "error_handling",
    ],
    "RecordsAgent": [
        "role",
        "sub_agent_context",
        "tool_guidance",
        "available_skills",
        "cached_results",
        "error_handling",
    ],
    "TasksAgent": [
        "role",
        "sub_agent_context",
        "tool_guidance",
        "available_skills",
        "artifact_draft_scheduled_task",
        "artifact_draft_task",
        "cached_results",
        "error_handling",
    ],
    "ResearchAgent": [
        "role",
        "sub_agent_context",
        "tool_guidance",
        "available_skills",
        "artifact_company_news",
        "artifact_account_summary",
        "artifact_account_recommendations",
        "artifact_account_health",
        "cached_results",
        "error_handling",
    ],
    "SubAgent": [
        "soul",
        "role",
        "constitution",
        "communication",
        "tool_guidance",
        "available_skills",
        "cached_results",
        "error_handling",
        "ui_core",
        "artifact_draft_email",
        "artifact_draft_meeting_invite",
        "artifact_draft_slack_message",
        "artifact_slack_channel_history",
        "artifact_slack_thread_history",
        "artifact_records_table",
        "artifact_company_news",
        "artifact_account_summary",
        "artifact_account_recommendations",
        "artifact_account_health",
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
