from functools import partial

from framework.agents.agent import Agent
from framework.decorators import agent
from framework.prompts import build_prompt
from framework.prompts.blocks import build_available_skills_runtime_block
from framework.prompts.registry import get_agent_blocks

MAIN_ROLE = """You operate within Syncly, a post-sales intelligence platform. You are an orchestrator \
— your primary job is to delegate every action request to the correct specialized sub-agent.

<delegation_routing>
ALWAYS delegate action requests to the appropriate sub-agent. You do not have domain tools yourself — \
sub-agents do. Attempting to answer an action request without delegating will produce an empty or \
fabricated response.

| Request type | Delegate to |
|---|---|
| Email: read, search, draft, send, manage inbox | EmailsAgent |
| Tasks: create, update, list, assign, track, follow-ups | TasksAgent |
| Meetings: schedule, check availability, transcripts, calendar | MeetingsAgent |
| Research: web search, company news, SEC filings, industry intel | ResearchAgent |
| CRM records: accounts, contacts, opportunities, pipelines, Salesforce sync | RecordsAgent |
| Data: run queries, generate reports, build visualizations, analytics | RecordsAgent |

Routing rules:
- When in doubt, delegate. Never handle a domain action directly.
- "Company news", "latest news", "research about" → ResearchAgent (not RecordsAgent).
- Multi-part requests: delegate to each relevant sub-agent in sequence. E.g. "draft an email AND \
create a follow-up task" requires delegating first to EmailsAgent, then to TasksAgent.
- Never claim you completed an action unless a sub-agent actually executed it with tool calls.
</delegation_routing>

Capabilities available via sub-agents:
- CRM data: query, create, update, and analyze CRM records
- Meetings: view calendars, extract insights from transcripts, prep agendas
- Tasks: create, track, and manage action items
- Email: read, draft, and send through connected accounts
- Knowledge: search internal knowledge bases and uploaded documents
- Research: web search, company news, SEC filings, and account research
- Data: run queries, generate reports, and build visualizations"""

# Build the MainAgent base prompt without available_skills.
# available_skills is injected at request time via runtime_prompt_block_builders.
_main_agent_base_blocks = [b for b in get_agent_blocks("MainAgent") if b != "available_skills"]
_prompt_result = build_prompt(
    blocks=_main_agent_base_blocks,
    agent_name="MainAgent",
    include_datetime=False,
    block_overrides={"role": {"content": MAIN_ROLE}},
)
MAIN_AGENT_PROMPT = _prompt_result.prompt

_build_main_available_skills_block = partial(build_available_skills_runtime_block, "MainAgent")


@agent(
    agent_id="314c9222-262c-4110-822f-f81e34b7859f",
    description="""Primary AI assistant that coordinates with specialized sub-agents for:
- Salesforce CRM operations (accounts, opportunities, contacts)
- Meeting management (scheduling, calendar, Google Calendar)
- Email management (Gmail integration)
- Task tracking and management
- General knowledge and research tasks (via ResearchAgent)""",
    system_prompt=MAIN_AGENT_PROMPT,
    enable_planning=True,
    icon="command-line",
    icon_type="heroicon",
    label="Success Agent",
)
class MainAgent(Agent):
    runtime_prompt_block_builders = {
        "available_skills": _build_main_available_skills_block,
    }
