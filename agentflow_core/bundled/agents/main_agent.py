from agentflow_core.agents.agent import Agent
from agentflow_core.decorators import agent


@agent(
    agent_id="314c9222-262c-4110-822f-f81e34b7859f",
    description="""Primary AI assistant that coordinates with specialized sub-agents""",
    icon="artificial-intelligence",
    label="AI Agent",
)
class MainAgent(Agent):
    configuration_cloneable = True
