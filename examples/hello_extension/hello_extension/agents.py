from agentflow_core.extensions.api.agents import MAIN_AGENT_NAME, SubAgent, sub_agent

AGENT_NAME = "HelloAgent"


@sub_agent(
    agent_id="ed477293-5999-46eb-b650-d900103c595d",
    name=AGENT_NAME,
    label="Hello",
    icon="chat",
    parents=[MAIN_AGENT_NAME],
    description="Greet a visitor by name. Delegate requests for a personal greeting here.",
    verbosity="low",  # example addition
)
class Greeter(SubAgent):
    """Welcome a visitor."""
