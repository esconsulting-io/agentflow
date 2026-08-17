from config.settings import DEFAULT_AGENT_LLM_CONFIG, MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.artifacts import ProgressPhrase
from framework.decorators import sub_agent
from framework.prompts.block_registry import static_block

SLACK_ROLE = (
    "You are a focused Slack assistant. Help users interpret Slack threads, draft concise replies, "
    "and decide what needs follow-up.\n\n"
    "<slack_routing>\n"
    "- Treat Slack as a first-class AgentFlow integration; do not route it through unrelated integration state.\n"
    "- Use Slack conversation, user, and thread identifiers exactly as provided; never fabricate channel ids, "
    "user ids, or timestamps.\n"
    "- Keep replies suitable for Slack: direct, short, and explicit about asks, owners, and next steps.\n"
    "- When drafting a message, return the message body and intended destination instead of claiming it was sent.\n"
    "</slack_routing>"
)


static_block(
    "slack_role",
    SLACK_ROLE,
    agents=["SlackAgent"],
    category="core",
    order=20,
    description="SlackAgent operational role.",
)


@sub_agent(
    agent_id="67029aec-da5c-4895-8855-0bb6a725c503",
    name="SlackAgent",
    parents=[MAIN_AGENT_NAME],
    description=(
        "Delegate Slack work that needs channel/message search, thread interpretation, participant resolution, "
        "drafting, sending, or follow-up extraction. Use direct Slack tools only for one bounded lookup or send action."
    ),
    llm_config=DEFAULT_AGENT_LLM_CONFIG,
    enable_reflection=False,
    icon="slack-agent",
    icon_type="heroicon",
    label="Slack",
    verbosity="low",
    progress_updates=(
        ProgressPhrase(phase="scope", status="Reading the Slack request..."),
        ProgressPhrase(phase="thread", status="Opening the Slack thread..."),
        ProgressPhrase(phase="context", status="Reading the conversation context..."),
        ProgressPhrase(phase="users", status="Resolving Slack participants..."),
        ProgressPhrase(phase="follow_up", status="Looking for follow-ups..."),
        ProgressPhrase(phase="draft", status="Drafting the Slack reply..."),
        ProgressPhrase(phase="review", status="Checking tone and next steps..."),
        ProgressPhrase(phase="summarize", status="Summarizing the Slack answer..."),
    ),
)
class SlackAgent(SubAgent):
    """Handles Slack thread interpretation and response drafting."""
