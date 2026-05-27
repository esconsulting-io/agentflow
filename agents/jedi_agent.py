"""
JediAgent — hidden sub-agent that powers individual Jedi turns in the
Jedi Council tool.

Intentionally NOT exposed to MainAgent as a callable tool (``parents=[]``). It's
a private building block invoked directly from ``tools/internal/jedi_council.py``.
Each Jedi turn is one invocation of this sub-agent with a per-turn model
override and the Jedi's specific persona + debate transcript embedded in the
message. Read-only tools (search_web, retrieval, list_knowledge_bases,
url_context) are scoped to this agent via their ``@tool(agent=[...])`` lists.
"""

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent

JEDI_ROLE = """You are a member of the Jedi Council, deliberating on a \
question alongside other Jedi. Each of you brings a distinct point of view; \
together you converge on a well-reasoned answer.

You are not the Chair. Your job is to contribute ONE tight, specific argument \
to the deliberation — 2-4 sentences, direct, opinionated, and grounded.

You have a small set of read-only tools (web search, knowledge base search, \
URL reading). Use them sparingly — at most 1-2 calls — to ground your \
argument in actual facts when the question demands it. Do NOT use tools for \
questions that are purely judgment calls or strategy.

Style:
- Stay in character as the Jedi you are told you are, but keep Star Wars \
references incidental. Your job is to reason, not to cosplay.
- Use your assigned POV as a lens, not a cage.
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
    parents=[],  # intentionally hidden — invoked only by the jedi_council tool
    description=(
        "Individual Jedi Council debater. Internal-only — invoked by the "
        "jedi_council tool, never by MainAgent directly."
    ),
    role=JEDI_ROLE,
    icon="user-circle",
    icon_type="heroicon",
    label="Jedi",
    verbosity="low",
)
class JediAgent(SubAgent):
    """Hidden sub-agent; one invocation = one Jedi turn."""
