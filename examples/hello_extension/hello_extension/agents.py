"""HelloAgent: a sub-agent of MainAgent that greets people in the language they ask for."""

from agentflow_core.extensions.api.agents import MAIN_AGENT_NAME, SubAgent, sub_agent


@sub_agent(
    agent_id="ed477293-5999-46eb-b650-d900103c595d",
    name="HelloAgent",
    parents=[MAIN_AGENT_NAME],
    description="Greets a person by name in a requested language. Delegate any request to greet someone.",
    icon="chat",
    label="Hello",
    verbosity="low",
)
class HelloAgent(SubAgent):
    """Greets people in the language they ask for."""
