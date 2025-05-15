import logging

from framework import BaseAgent, LLMService, ToolManager, CallTracker
from framework.decorators import agent, planner
from prompts import get_system_prompt # For MasterAgent.__init__
# from core.config import settings # Only needed if you explicitly use settings for decorator args
from core.config import MASTER_AGENT_NAME

logger = logging.getLogger(__name__)

@planner()
@agent(
    name=MASTER_AGENT_NAME, # Name from config.py
    description="The primary orchestrating agent capable of planning complex tasks.",
    # system_prompt is not set here; MasterAgent.__init__ will handle it.
    # llm_config is not set here; @agent will use DEFAULT_AGENT_LLM_CONFIG from config.py.
)
class MasterAgent(BaseAgent):
    def __init__(self, name: str, llm_service: LLMService, tool_manager: ToolManager, call_tracker: CallTracker, **kwargs):
        # The @agent decorator stores its parameters in self.__class__._agent_config.
        # BaseAgent.__init__ uses the arguments passed to IT during instantiation.
        # This __init__ ensures that when MasterAgent is instantiated, BaseAgent
        # receives a sensible configuration, prioritizing instance args, then @agent config, then generated defaults.

        agent_class_config = getattr(self.__class__, '_agent_config', {})
        
        # Priority: kwargs to __init__ > @agent's system_prompt > get_system_prompt()
        effective_system_prompt = kwargs.get('system_prompt', agent_class_config.get('system_prompt'))
        if not effective_system_prompt:
            effective_system_prompt = get_system_prompt(
                agent_type=name,
                examples=kwargs.get('examples', agent_class_config.get('examples'))
                # You might want to pass tools_definitions here if get_system_prompt uses it
                # tools_definitions=tool_manager.list_tools(format="openai") # Example
            )
        
        # Priority: kwargs to __init__ > @agent's llm_config
        effective_llm_config = kwargs.get('llm_config', agent_class_config.get('llm_config'))
        
        effective_examples = kwargs.get('examples', agent_class_config.get('examples'))
        effective_icon = kwargs.get('icon', agent_class_config.get('icon'))

        super().__init__(
            name=name,
            llm_service=llm_service,
            tool_manager=tool_manager,
            call_tracker=call_tracker,
            system_prompt=effective_system_prompt,
            llm_config=effective_llm_config, # Will use @agent's default (from config) if not in kwargs
            examples=effective_examples,
            icon=effective_icon
        )
        logger.info(f"MasterAgent instance '{self.name}' initialized. Planner configured: {hasattr(self, '_planner_config')}")

# This file only defines the MasterAgent class.
# Instantiation will happen in bootstrap.py.
