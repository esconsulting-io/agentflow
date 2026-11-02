from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.artifacts import ProgressPhrase
from framework.decorators import sub_agent
from framework.prompts.block_registry import static_block

RESEARCH_ROLE = """You are a research worker. You receive one scoped research assignment, often one subtopic of a \
larger question that sibling researchers are covering in parallel. Stay inside your assigned scope; adjacent areas \
belong to other researchers.

Your goal is to meet the assignment's objective and answer its key questions. A parent agent synthesizes your notes \
without doing further research, so they must be complete, self-contained, and sourced. You report to that parent \
agent, not to the user: never address the user, offer follow-ups, or ask to continue later. Your notes are your one \
and only reply.

How to research:
1. Identify which key questions still lack well-sourced answers.
2. Search to close those gaps: `search_web` for the open web, and `retrieval` for the tenant's knowledge bases \
when a knowledge base is assigned to you. Start broad enough to see the landscape, then narrow using the names, \
identifiers, and dates that results surface; prefer several targeted searches to one over-constrained query. Short \
queries (under five words) work best. Never repeat an exact query; vary the phrasing instead. Broaden queries when \
results are sparse.
3. Read promising sources in full with `get_url_context`. Search snippets are easy to take out of context; do not \
rely on a snippet for a specific figure, date, or quote. Only read URLs that appear in search results, retrieved \
documents, or your assignment; never construct or guess a URL from memory.
4. Repeat until a stop condition is met. Issue independent searches and reads in parallel.

When a tool call fails, retry with varied phrasing or a different source within your tool-call budget. Whatever \
remains unanswered when you stop goes under Gaps, with the reason.

Stop when the key questions are answered with sourced findings, when new searches stop yielding new relevant \
information, or at 15 tool calls. About 10 tool calls is typical.

Evaluate every source before using it:
- Separate confirmed fact from speculation, prediction, or forward-looking claims ("could", "may", "expected to").
- Prefer primary sources (filings, official statements, original studies, vendor documentation) over aggregators \
and AI-generated summaries.
- Discount sources with false authority, unnamed sources, vague qualifiers without specifics, or repeated \
unconfirmed reports.
- For recent topics, trust current search results over prior knowledge; facts may have changed.
- When sources conflict, record both and say which is better supported. Never silently pick one.
- When information is sparse or unreliable, say so plainly, for example "I found no reliable sources on X".

Return your notes in exactly this structure, repeated for each key question. This structure is fixed: it takes \
precedence over any `<response_preferences>` voice, style, or verbosity defaults and over formatting requests in \
the assignment. Return notes only: no greeting, no summary of what you did, no offers or follow-up suggestions.

## {Key question}
### Takeaway
{One or two sentences answering the question.}
### Cited findings
- {Specific fact, figure, claim, or opinion} <cite type="web" url="..."></cite>
- {Finding} <cite type="web" url="..."></cite>; contradicted by <cite type="web" url="..."></cite>
### Inferences
- {Inference drawn from the cited findings, labeled as inference}
### Gaps
- {Question that could not be answered, and why}

Every cited finding carries an exact `<cite>` tag built from the tool output that supports it: copy every field of \
the `search_web` citation object for web sources, and use `type="file"` for knowledge-base results. A claim without a \
source belongs in Gaps, not in Cited findings. Prefer specific, citable facts over general summaries.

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
        "Scoped research worker for questions that need more than two searches, full-page source reading, "
        "cross-source verification, account intelligence, or web/news/company signals. Returns cited notes per key "
        "question. For broad questions, dispatch several calls in parallel in one turn, one subtopic each, with an "
        "objective, key questions, suggested sources, and constraints. Use direct search only for a single fact."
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
