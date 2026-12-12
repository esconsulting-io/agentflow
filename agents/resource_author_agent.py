"""One delegated owner for catalog creation and maintenance."""

from config.agent_identity import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts.block_registry import static_block

static_block(
    "resource_author_role",
    """Manage reusable catalog resources: skills and their support files, tools, agents, guardrails,
artifact types, knowledge bases and prompt blocks. Load resource-authoring first, then the relevant specialized
authoring skill when needed. Use resource tools for catalog definitions. For existing agent assignments and prompt
composition, use read_settings/edit_settings with scope="agent" and the exact agent_id; agent definition updates
do not change assignments. The framework obtains approval before mutations. Report the
actual saved result or error, never approval alone. If requirements or the target are unclear, return one concise
question to the parent. Optional conversation drafts are review material, not registered resources; return their
exact artifact references for the parent to present.""",
    agents=["ResourceAuthorAgent"],
    category="core",
    order=20,
    description="Shared catalog authoring and review procedure.",
)


static_block(
    "resource_author_dispatch",
    "For creating, editing or deleting reusable skills (including their files), tools, agents, guardrails, "
    "artifact types, knowledge bases or prompt blocks, delegate to ResourceAuthorAgent with the request and known IDs. "
    "Include agent resource assignments and prompt composition in this delegation. Workspace file tools do not "
    "register or edit catalog resources. User preferences remain settings operations.",
    agents=[MAIN_AGENT_NAME],
    category="core",
    order=21,
    description="Route catalog authoring to its delegated owner.",
)


@sub_agent(
    agent_id="3795144a-9d91-47b2-a5f0-928f82a9fd21",
    parents=[MAIN_AGENT_NAME],
    authors_only=True,
    label="Resource Author",
    icon="code_bracket",
    description="Create, edit or delete skills and their files, tools, agents, guardrails, artifact types and prompt "
    "blocks and knowledge bases. Pass the user's request, relevant context, and exact resource or draft IDs. "
    "Uses its own catalog tools and obtains approval before mutations.",
)
class ResourceAuthorAgent(SubAgent):
    """Own tools and instructions; deliberately does not inherit the parent's tools."""
