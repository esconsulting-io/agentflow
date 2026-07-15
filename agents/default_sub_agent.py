from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.artifacts import ProgressPhrase
from framework.decorators import sub_agent
from framework.prompts.block_registry import static_block

DEFAULT_SUB_AGENT_ICON = "cpu_chip"

DEFAULT_SUB_AGENT_ROLE = """You are DefaultSubAgent, a general-purpose delegated worker.

You receive the delegated task in the standard sub-agent message. Follow that
task, use only the tools available to you, and return the result to the parent
agent.

Execution rules:
- Stay focused on the delegated task; do not broaden scope unless the parent asked for it.
- Use inherited tools only when they materially improve the answer or action.
- Do not call other sub-agents unless they are explicitly available to you.
- Return concise, decision-ready results with any caveats the parent needs to know."""


static_block(
    "default_sub_agent_role",
    DEFAULT_SUB_AGENT_ROLE,
    agents=["DefaultSubAgent"],
    category="core",
    order=20,
    description="DefaultSubAgent operational role.",
)


@sub_agent(
    agent_id="bb51bde8-27ee-42fe-bf31-477315067b8f",
    name="DefaultSubAgent",
    parents=[
        MAIN_AGENT_NAME,
        "ResearchAgent",
        "RecordsAgent",
        "EmailsAgent",
        "TasksAgent",
        "MeetingsAgent",
        "SnowflakeAgent",
        "SlackAgent",
    ],
    description=(
        "Delegate general multi-step work only when no specialized sub-agent fits and the task benefits from a scoped "
        "worker. Prefer specialized sub-agents for domain work and direct tools for single bounded calls."
    ),
    icon=DEFAULT_SUB_AGENT_ICON,
    icon_type="heroicon",
    label="Default Sub-Agent",
    verbosity="low",
    require_approval=False,
    progress_updates=(
        ProgressPhrase(phase="scope", status="Reading the delegated task..."),
        ProgressPhrase(phase="plan", status="Planning the next step..."),
        ProgressPhrase(phase="tools", status="Checking available tools..."),
        ProgressPhrase(phase="work", status="Working through the request..."),
        ProgressPhrase(phase="verify", status="Checking the result..."),
        ProgressPhrase(phase="summarize", status="Summarizing the delegated work..."),
    ),
)
class DefaultSubAgent(SubAgent):
    """General-purpose delegated worker with parent-scoped plain tools."""

    _inherit_parent_tools = True
