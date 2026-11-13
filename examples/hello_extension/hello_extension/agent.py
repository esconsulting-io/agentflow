"""HelloAgent: a sub-agent of MainAgent that greets people in the language they ask for."""

from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent


@sub_agent(
    agent_id="ed477293-5999-46eb-b650-d900103c595d",
    name="HelloAgent",
    parents=[MAIN_AGENT_NAME],
    description="Greets a person by name in a requested language. Delegate any request to greet someone.",
    icon="chat",
    icon_type="heroicon",
    label="Hello",
    verbosity="low",
)
class HelloAgent(SubAgent):
    """Greets people in the language they ask for."""
