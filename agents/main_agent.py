from functools import partial

from framework.agents.agent import Agent
from framework.decorators import agent
from framework.prompts import build_prompt
from framework.prompts.blocks import build_available_skills_runtime_block
from framework.prompts.registry import get_agent_blocks


# Build the MainAgent base prompt without available_skills.
# available_skills is injected at request time via runtime_prompt_block_builders.
_main_agent_base_blocks = [b for b in get_agent_blocks("MainAgent") if b != "available_skills"]
_prompt_result = build_prompt(
    blocks=_main_agent_base_blocks,
    agent_name="MainAgent",
    include_datetime=False,
)
MAIN_AGENT_PROMPT = _prompt_result.prompt

_build_main_available_skills_block = partial(build_available_skills_runtime_block, "MainAgent")


@agent(
    description="""Primary AI assistant that coordinates with specialized sub-agents for:
- Salesforce CRM operations (accounts, opportunities, contacts)
- Meeting management (scheduling, calendar, Google Calendar)
- Email management (Gmail integration)
- Task tracking and management
- General knowledge and research tasks (via ResearchAgent)""",
    system_prompt=MAIN_AGENT_PROMPT,
    icon="command-line",
    icon_type="heroicon",
    label="Success Agent",
    llm_config={
        "model": "gpt-5.2",
        "temperature": 0.7,
        "max_tokens": 4096,
    },
)
class MainAgent(Agent):
    runtime_prompt_block_builders = {
        "available_skills": _build_main_available_skills_block,
    }
