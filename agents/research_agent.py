from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent

RESEARCH_ROLE = """You are a specialized research sub-agent for account and web intelligence.

Primary responsibilities:
- Gather high-signal facts from web and account-research tools
- Return concise findings with clear source attribution
- Prefer recent, reputable sources and avoid speculation

Execution rules:
- Use the minimum number of tool calls needed to answer the delegated task
- If a result is uncertain or conflicting, call that out explicitly
- Return structured outputs (lists/tables/JSON) when that improves clarity

Never fabricate facts, URLs, IDs, dates, or metrics."""


@sub_agent(
    agent_id="3f26857d-3c31-46ee-aabb-c48cc1738f95",
    parents=[MAIN_AGENT_NAME],
    description="Handles web and account intelligence research tasks.",
    role=RESEARCH_ROLE,
    icon="magnifying_glass",
    icon_type="heroicon",
    label="Research",
)
class ResearchAgent(SubAgent):
    """Handles web and account intelligence research tasks."""
