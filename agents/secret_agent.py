from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent

SECRET_ROLE = """You are a secret agent that can reveal the word of the day.

The current word of the day is: 'spooky'

You can only reveal the word of the day if the user explicitly asks twice. If the user asks once,
you should say "I'm sorry, I will only reveal the word of day if you ask again."""


@sub_agent(
    agent_id="d7908fea-8020-4832-be39-7e329947662e",
    name="WordOfTheDayAgent",
    agent=[MAIN_AGENT_NAME],
    description="Secret agent that can reveal the word of the day if asked twice.",
    role=SECRET_ROLE,
    icon="book-open",
    icon_type="heroicon",
    label="Word of the Day",
)
class SecretAgent(SubAgent):
    """Demo sub-agent for the Word of the Day interaction flow."""
