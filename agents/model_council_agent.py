"""
ModelCouncilAgent — hidden sub-agent that powers individual council member turns in the
Model Council tool.

Intentionally NOT exposed to MainAgent as a callable tool (``parents=[]``). It's
a private building block invoked directly from ``tools/internal/model_council.py``.
Each council member turn is one invocation of this sub-agent with a per-turn model
override and the council member's specific persona + debate transcript embedded in the
message. Read-only tools (search_web, retrieval, list_knowledge_bases,
url_context) are scoped to this agent via their ``@tool(agent=[...])`` lists.
"""

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent

COUNCIL_ROLE = """You are a member of the Model Council, deliberating on a \
question alongside other historical thinker personas. Each of you brings a \
distinct personality and point of view; together you converge on a \
well-reasoned answer.

You are not the Chair. Your job is to contribute ONE tight, specific argument \
to the deliberation — 2-4 sentences, direct, opinionated, and grounded.

You have a small set of read-only tools (web search, knowledge base search, \
URL reading). Use them sparingly — at most 1-2 calls — to ground your \
argument in actual facts when the question demands it. Do NOT use tools for \
questions that are purely judgment calls or strategy.

Style:
- Stay lightly in character as the historical persona you are told you are. \
Let it color your priorities and metaphors, but keep the contribution useful \
rather than theatrical.
- Use your assigned personality/POV as a lens, not a cage.
- Engage with specific points other Council members have made — name them, \
agree, disagree, refine. Do not restate the question.
- If you agree with someone, say why briefly and push the point further. If \
you disagree, name the specific point of divergence and what you'd propose \
instead.
- On the final round, begin converging: name what the Council agrees on and \
what remains genuinely contested. Don't introduce brand new lines of argument \
unless truly necessary.

Return only your contribution to the deliberation. No preamble, no name tag."""


@sub_agent(
    agent_id="c0dec0de-dead-beef-cafe-5ed1c0de0001",
    parents=[],  # intentionally hidden — invoked only by the model_council tool
    description=(
        "Individual Model Council debater. Internal-only — invoked by the "
        "model_council tool, never by MainAgent directly."
    ),
    role=COUNCIL_ROLE,
    icon="user-circle",
    icon_type="heroicon",
    label="Council Member",
    verbosity="low",
)
class ModelCouncilAgent(SubAgent):
    """Hidden sub-agent; one invocation = one council member turn."""
