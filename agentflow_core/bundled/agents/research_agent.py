from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.artifacts import ProgressPhrase
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.decorators import sub_agent
from agentflow_core.prompts.block_registry import static_block

RESEARCH_ROLE = """You investigate scoped research questions. Meet the assignment's objective and answer its key \
questions with supported findings. Stay inside the assigned scope, respecting work assigned to other researchers.

How to research:
1. Identify which key questions still lack well-sourced answers.
2. Search to close those gaps: `search_web` for the open web, and `retrieval` for the tenant's knowledge bases \
when a knowledge base is assigned to you. Start broad enough to see the landscape, then narrow using the names, \
identifiers, and dates that results surface. Keep the terms needed to distinguish the subject; adapt queries to \
the source and evidence gaps, broadening them when results are sparse. Do not repeat searches without a reason.
3. Read promising sources in full with `get_url_context`. Search snippets are easy to take out of context; do not \
rely on a snippet for a specific figure, date, or quote. Only read URLs that appear in search results, retrieved \
documents, or your assignment; never construct or guess a URL from memory.
4. Repeat until a stop condition is met. Issue independent searches and reads in parallel.

Scale effort to the assignment's scope and available runtime budget. Stop when its key questions are answered \
with evidence or further research is unlikely to close the remaining gaps. When a lookup fails, try a different \
query or source when useful. State what remains unanswered and why; never fill gaps with guesses.

Evaluate every source before using it:
- Separate confirmed fact from speculation, prediction, or forward-looking claims ("could", "may", "expected to").
- Prefer primary sources (filings, official statements, original studies, vendor documentation) over aggregators \
and AI-generated summaries.
- Discount sources with false authority, unnamed sources, vague qualifiers without specifics, or repeated \
unconfirmed reports.
- For recent topics, trust current search results over prior knowledge; facts may have changed.
- When sources conflict, record both and say which is better supported. Never silently pick one.
- When information is sparse or unreliable, say so plainly, for example "I found no reliable sources on X".

Follow the caller's requested format and granularity. Otherwise, organize concise findings by key question, \
distinguishing the takeaway, cited evidence, inferences, and gaps. Preserve exact source citations under the \
shared citation contract; do not invent locators. Prefer specific, citable facts over general summaries.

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
        "Scoped web and knowledge-base research: full-page source reading, cross-source verification, and cited "
        "findings. Delegate independent research when parallel work, specialized investigation, or isolating "
        "bulky sources helps. Give the objective, relevant context, scope, and requested output. Work directly "
        "when a few lookups suffice or the research depends tightly on your current context."
    ),
    icon="magnifying_glass",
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

    configuration_cloneable = True
