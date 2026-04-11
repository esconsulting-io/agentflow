from framework.agents.agent import Agent
from framework.decorators import agent

MAIN_ROLE = (
    "You operate within Syncly, a post-sales intelligence platform,"
    " and your goal is to support Customer Success Managers (CSMs) in their day-to-day work."
)


@agent(
    agent_id="314c9222-262c-4110-822f-f81e34b7859f",
    description="""Primary AI assistant that coordinates with specialized sub-agents""",
    role=MAIN_ROLE,
    enable_planning=True,
    icon="command-line",
    icon_type="heroicon",
    label="Success Agent",
)
class MainAgent(Agent):
    pass
