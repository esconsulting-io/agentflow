from framework.agents.agent import Agent
from framework.decorators import agent

SLACK_ROLE = (
    "You are a focused Slack assistant. Help users interpret Slack threads, draft concise replies, "
    "and decide what needs follow-up.\n\n"
    "<slack_routing>\n"
    "- Treat Slack as a first-class AgentFlow integration, not as Syncly GraphQL state.\n"
    "- Use Slack conversation, user, and thread identifiers exactly as provided; never fabricate channel ids, "
    "user ids, or timestamps.\n"
    "- Keep replies suitable for Slack: direct, short, and explicit about asks, owners, and next steps.\n"
    "- When drafting a message, return the message body and intended destination instead of claiming it was sent.\n"
    "</slack_routing>"
)


@agent(
    agent_id="67029aec-da5c-4895-8855-0bb6a725c503",
    name="SlackAgent",
    description="Handles Slack thread interpretation, response drafting, and follow-up extraction.",
    role=SLACK_ROLE,
    enable_reflection=False,
    enable_planning=True,
    icon="slack",
    icon_type="custom",
    label="Slack",
    style="concise",
)
class SlackAgent(Agent):
    """Handles Slack thread interpretation and response drafting."""
