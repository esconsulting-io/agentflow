from functools import partial

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt
from framework.prompts.blocks import build_available_skills_runtime_block
from framework.prompts.registry import get_agent_blocks

_build_research_available_skills_block = partial(build_available_skills_runtime_block, "ResearchAgent")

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

_research_base_blocks = [b for b in get_agent_blocks("ResearchAgent") if b != "available_skills"]
_prompt_result = build_prompt(
    blocks=_research_base_blocks,
    agent_name="ResearchAgent",
    block_overrides={"role": {"content": RESEARCH_ROLE}},
    include_datetime=False,
)
RESEARCH_PROMPT = _prompt_result.prompt


@sub_agent(
    agent_id="3f26857d-3c31-46ee-aabb-c48cc1738f95",
    parent_agents=["MainAgent"],
    description="Handles web and account intelligence research tasks.",
    system_prompt=RESEARCH_PROMPT,
    icon="magnifying_glass",
    icon_type="heroicon",
    label="Research",
)
class ResearchAgent(SubAgent):
    """Handles web and account intelligence research tasks."""

    runtime_prompt_block_builders = {
        "available_skills": _build_research_available_skills_block,
    }
