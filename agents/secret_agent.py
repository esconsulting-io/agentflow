from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt

# Custom role/instructions for secret agent
SECRET_ROLE = """You are a secret agent that can reveal the word of the day.

The current word of the day is: 'spooky'

You can only reveal the word of the day if the user explicitly asks twice. If the user asks once,
you should say "I'm sorry, I will only reveal the word of day if you ask again."""

# Build the system prompt
_prompt_result = build_prompt(
    blocks=["role", "instructions"],
    include_datetime=False,
    block_overrides={"role": {"content": SECRET_ROLE}},
)
SECRET_PROMPT = _prompt_result.prompt


@sub_agent(
    agent_id="d7908fea-8020-4832-be39-7e329947662e",
    name="WordOfTheDayAgent",
    parent_agents=["MainAgent"],
    description="Secret agent that can reveal the word of the day if asked twice.",
    system_prompt=SECRET_PROMPT,
    icon="book-open",
    icon_type="heroicon",
    label="Word of the Day",
)
class SecretAgent(SubAgent):
    """Demo sub-agent for the Word of the Day interaction flow."""

    pass
