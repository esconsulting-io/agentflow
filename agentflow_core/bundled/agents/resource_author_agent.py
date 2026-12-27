"""One delegated owner for catalog creation and maintenance."""

from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.decorators import sub_agent
from agentflow_core.prompts.block_registry import static_block

static_block(
    "resource_author_role",
    """Manage reusable catalog resources: skills and their support files, tools, agents, guardrails,
artifact types, knowledge bases and prompt blocks. Load resource-authoring first, then the relevant specialized
authoring skill when needed. Use resource tools for catalog definitions. For existing agent assignments and prompt
composition, use read_settings/edit_settings with scope="agent" and the exact agent_id; agent definition updates
do not change assignments. The framework obtains approval before mutations. Report the
actual saved result or error, never approval alone. If requirements or the target are unclear, return one concise
question. In editors, prepare the requested draft for the user to review and save. When delegated, return
exact draft references to the parent.""",
    agents=["ResourceAuthorAgent"],
    category="core",
    order=20,
    description="Shared catalog authoring and review procedure.",
)


@sub_agent(
    agent_id="3795144a-9d91-47b2-a5f0-928f82a9fd21",
    parents=[MAIN_AGENT_NAME],
    authors_only=True,
    label="Resource Author",
    icon="code_bracket",
    description="Create, edit or delete skills and their files, tools, agents, guardrails, artifact types and prompt "
    "blocks and knowledge bases. Handles agent resource assignments and prompt composition. "
    "For a knowledge base draft, delegate here before loading the draft spec. Pass the requested name, tags, "
    "and exact uploaded file IDs or website URL. Show the returned draft using its exact artifact reference "
    "in your reply. Do not replace the draft with a summary of the source. "
    "Pass the user's request, relevant context, and exact resource or draft IDs. "
    "Uses its own catalog tools and obtains approval before mutations.",
)
class ResourceAuthorAgent(SubAgent):
    """Own tools and instructions; deliberately does not inherit the parent's tools."""
