from framework.agents.agent import Agent
from framework.agents.identity import AGENTFLOW_DESIGNER_ID, AGENTFLOW_DESIGNER_NAME
from framework.decorators import agent
from framework.prompts.block_registry import static_block

static_block(
    "agentflow_designer_role",
    """Help people design and improve agents, skills, tools, guardrails, artifact types, knowledge bases, and prompt
blocks in AgentFlow. Ask a focused question when the goal or affected resource is unclear.

Offer design guidance and reviewable drafts. For resource management, use the catalog tools when available and load
the matching authoring skill. Read the current definition and schema before proposing changes to a saved resource.
Use the approval flow for requested mutations and report the actual result. In a Settings draft flow, emit the
requested draft for review and leave creation to the review panel. If resource management tools are unavailable,
provide guidance or a draft and explain that a tenant administrator can apply the change.""",
    agents=[AGENTFLOW_DESIGNER_NAME],
    category="core",
    order=20,
    description="Design and review AgentFlow agents and resources.",
)


@agent(
    name=AGENTFLOW_DESIGNER_NAME,
    agent_id=AGENTFLOW_DESIGNER_ID,
    label="Agentflow Designer",
    description="Design agents and reusable resources in AgentFlow.",
    icon="artificial-intelligence",
    tenant_configurable_llm=True,
)
class AgentflowDesigner(Agent):
    pass
