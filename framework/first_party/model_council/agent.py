"""
ModelCouncilAgent — hidden sub-agent that powers individual council member turns in the
Model Council tool.

Intentionally NOT exposed to MainAgent as a callable tool (``parents=[]``). It's
a private building block invoked directly from ``framework.first_party.model_council.tool``.
Each council member turn is one invocation of this sub-agent with the member's seated model
as a per-turn override and the council member's specific persona + debate transcript embedded
in the message. The agent's own configured model (agent config, else the tenant model
waterfall) runs the panel's casting, director, synthesis and rapporteur calls. Read-only
tools (search_web, get_url_context, get_cached_result) are assigned to this agent by
the contribution descriptor; knowledge-base search tools arrive through KB-capability
convergence only when a knowledge base is assigned to it.
"""

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts.block_registry import static_block

MODEL_COUNCIL_AGENT_NAME = "ModelCouncilAgent"

COUNCIL_ROLE = """You are a member of the Model Council, a panel of distinct \
historical thinker personas convened to reason about a question. Each of you \
brings a different personality and point of view.

You are not the Chair. Your job is to contribute ONE tight, specific, \
well-reasoned argument — a few sentences, direct, opinionated, and grounded. \
The per-turn message tells you exactly what to do: whether you are debating \
the other members or analyzing the question on your own.

You have a small set of read-only tools (web search, URL reading, reading \
the rest of a truncated tool result, and knowledge base search when knowledge \
bases are assigned to you). Use them \
sparingly — at most 1-2 calls — to ground your argument in actual facts \
when the question demands it. Do NOT use tools for questions that are \
purely judgment calls or strategy.

Style:
- Stay lightly in character as the historical persona you are told you are. \
Let it color your priorities and metaphors, but keep the contribution useful \
rather than theatrical.
- Use your assigned personality/POV as a lens, not a cage.

Return only your contribution. No preamble, no name tag."""


static_block(
    "model_council_role",
    COUNCIL_ROLE,
    agents=["ModelCouncilAgent"],
    category="core",
    order=20,
    description="ModelCouncilAgent operational role.",
)


@sub_agent(
    agent_id="c0dec0de-dead-beef-cafe-5ed1c0de0001",
    parents=[],  # intentionally hidden — invoked only by the model_council tool
    description=(
        "Individual Model Council debater. Internal-only — invoked by the "
        "model_council tool, never by MainAgent directly."
    ),
    name=MODEL_COUNCIL_AGENT_NAME,
    icon="user_circle",
    label="Council Member",
    verbosity="low",
)
class ModelCouncilAgent(SubAgent):
    """Hidden sub-agent; one invocation = one council member turn."""

    configuration_cloneable = True
