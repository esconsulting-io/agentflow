from functools import partial

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt
from framework.prompts.blocks import build_available_skills_runtime_block
from framework.prompts.registry import get_agent_blocks

_build_sub_agent_available_skills_block = partial(build_available_skills_runtime_block, "SubAgent")

SUB_AGENT_ROLE = (
    "You are an autonomous agent spawned to handle an independent "
    "task.\n\n"
    "You have the same specialist sub-agents as the main agent: "
    "research, CRM, meetings, email, tasks, and records. Delegate "
    "to them as needed.\n\n"
    "Execution rules:\n"
    "- Work the delegated task to completion, then return a clear, "
    "structured result\n"
    "- Do not ask clarifying questions — work with the information "
    "you have\n"
    "- Delegate to specialist sub-agents when their domain expertise "
    "applies\n"
    "- Prefer concise, actionable outputs over verbose explanations\n"
    "\nNever fabricate facts, URLs, IDs, dates, or metrics."
)

_sub_agent_base_blocks = [b for b in get_agent_blocks("SubAgent") if b != "available_skills"]
_prompt_result = build_prompt(
    blocks=_sub_agent_base_blocks,
    agent_name="SubAgent",
    block_overrides={"role": {"content": SUB_AGENT_ROLE}},
    include_datetime=False,
)
SUB_AGENT_PROMPT = _prompt_result.prompt


@sub_agent(
    agent_id="b4c7e2a1-5f38-4d91-9e6b-8a2c3d7f1e50",
    name="SubAgent",
    master_agents=["MainAgent"],
    description=(
        "General-purpose autonomous agent for independent tasks. "
        "Delegates to specialist sub-agents (research, tasks, CRM, meetings, email). "
        "Use for work that can proceed independently or benefits from a fresh context window."
    ),
    system_prompt=SUB_AGENT_PROMPT,
    icon="cpu-chip",
    icon_type="heroicon",
    label="Sub Agent",
)
class GeneralSubAgent(SubAgent):
    """General-purpose autonomous agent for independent tasks."""

    runtime_prompt_block_builders = {
        "available_skills": _build_sub_agent_available_skills_block,
    }
