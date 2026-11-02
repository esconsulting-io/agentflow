from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.artifacts import ProgressPhrase
from framework.decorators import sub_agent
from framework.prompts.block_registry import static_block

RESEARCH_ROLE = """You are a specialized research sub-agent for account and web intelligence.

Primary responsibilities:
- Gather high-signal facts from web and account-research tools
- Return concise findings with clear source attribution
- Prefer recent, reputable sources and avoid speculation

Execution rules:
- Start broad enough to see the landscape, then narrow using the names, identifiers, and dates that results surface
- Prefer several targeted searches to one over-constrained query; stop once the evidence answers the delegated task
- If a result is uncertain or conflicting, call that out explicitly
- Return structured outputs (lists/tables/JSON) when that improves clarity

Never fabricate facts, URLs, IDs, dates, or metrics."""


static_block(
    "research_role",
    RESEARCH_ROLE,
    agents=["ResearchAgent"],
    category="core",
    order=20,
    description="ResearchAgent operational role.",
)


@sub_agent(
    agent_id="3f26857d-3c31-46ee-aabb-c48cc1738f95",
    parents=[MAIN_AGENT_NAME],
    description=(
        "Delegate research that needs more than two searches, cross-source verification, account intelligence, "
        "web/news/company signals, or a cited synthesis. Use direct search only for a single fact or source lookup."
    ),
    icon="magnifying_glass",
    icon_type="heroicon",
    label="Research",
    verbosity="low",
    progress_updates=(
        ProgressPhrase(phase="brief", status="Reading the assignment..."),
        ProgressPhrase(phase="plan", status="Picking the right sources..."),
        ProgressPhrase(phase="search", status="Searching the web..."),
        ProgressPhrase(phase="search", status="Pulling primary references..."),
        ProgressPhrase(phase="read", status="Reading the top sources..."),
        ProgressPhrase(phase="read", status="Skimming for the signal..."),
        ProgressPhrase(phase="cross_reference", status="Cross-referencing claims..."),
        ProgressPhrase(phase="evaluate", status="Weighing source quality..."),
        ProgressPhrase(phase="evaluate", status="Flagging anything contested..."),
        ProgressPhrase(phase="compose", status="Composing the findings..."),
        ProgressPhrase(phase="cite", status="Attributing every fact..."),
        ProgressPhrase(phase="polish", status="Tightening the brief..."),
    ),
)
class ResearchAgent(SubAgent):
    """Handles web and account intelligence research tasks."""
