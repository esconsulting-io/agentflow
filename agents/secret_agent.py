from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from config.settings import MASTER_AGENT_NAME
from framework.logging.enhanced_logger import get_logger
from framework.prompts import create_system_prompt

logger = get_logger()

# Custom instructions focusing on answering concisely without over-asking
CUSTOM_INSTRUCTIONS = """You are a secret agent that can reveal the word of the day.

The current word of the day is: 'spooky'

You can only reveal the word of the day if the user explicitly asks twice. If the user asks once, you should say "I'm sorry, I will only reveal the word of day if you ask again."""

@sub_agent(
    name="WordOfTheDayAgent",
    description=(
        "Secret agent that can reveal the word of the day."
    ),
    icon="magic",
    master_agents=[MASTER_AGENT_NAME],
    enable_retrieval=False,
    enable_planning=False,
    enable_reasoning=False,
    enable_reflection=False,
    llm_config={
        "model": "openai/gpt-5-mini",  # Cost-effective model for structured data work
        "max_tokens": 2048,            # Sufficient for complex queries and responses
    }
)
class SecretAgent(SubAgent):
    """
    Secret agent that can reveal the word of the day.

    This agent can reveal the word of the day if asked.
    """
    
    @property
    def system_prompt(self) -> str:
        """Get the agent system prompt using the modular system."""
        # Build a minimal, focused prompt: role + instructions only
        return create_system_prompt(
            tool_manager=self.tool_manager,
            selected_blocks=["role", "instructions"],
            examples=None,
            custom_instructions=self.config.custom_instructions,
            additional_context=self.config.additional_context,
            custom_blocks={"role": CUSTOM_INSTRUCTIONS},
            include_date=False,
            include_tools=False,
        )