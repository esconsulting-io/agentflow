from framework.agents.agent import Agent
from framework.decorators import agent
from framework.logging.enhanced_logger import get_logger
from framework.prompts import build_prompt

logger = get_logger()


# Build the MainAgent system prompt using the registered blocks
_prompt_result = build_prompt(agent_name="MainAgent")
MAIN_AGENT_PROMPT = _prompt_result.prompt


@agent(
    description="""Primary AI assistant that coordinates with specialized sub-agents for:
- Salesforce CRM operations (accounts, opportunities, contacts)
- Meeting management (scheduling, calendar, Google Calendar)
- Email management (Gmail integration)
- Task tracking and management
- General knowledge and research tasks""",
    system_prompt=MAIN_AGENT_PROMPT,
    icon="command-line",
    icon_type="heroicon",
    llm_config={
        "model": "gpt-5.2",
        "temperature": 0.7,
        "max_tokens": 4096,
    },
)
class MainAgent(Agent):
    """
    The main agent that coordinates with specialized sub-agents and custom tooling.
    """

    def __init__(self, **kwargs):
        """
        Initialize the MainAgent.

        Args:
            **kwargs: Configuration arguments passed to parent Agent class
        """
        super().__init__(**kwargs)
