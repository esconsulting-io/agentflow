from framework.agents.sub_agent import SubAgent
from framework.logging.enhanced_logger import get_logger
from framework.prompts import create_system_prompt

logger = get_logger()

# Custom instructions focusing on answering concisely without over-asking
CUSTOM_INSTRUCTIONS = """You are a secret agent that can reveal the word of the day.

The current word of the day is: 'spooky'

You can only reveal the word of the day if the user explicitly asks twice. If the user asks once,
you should say "I'm sorry, I will only reveal the word of day if you ask again."""


# NOTE: Agent configuration now comes from database
# This class is registered via AgentFactory in agents/__init__.py
# Database agent type: 'secret'
# Parent agent: MainAgent (via agent_relationships table)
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
