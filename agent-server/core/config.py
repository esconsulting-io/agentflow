import logging
from typing import Optional, Dict, Any

# Pydantic settings is foundational
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

# --- 1. Pydantic Settings Model Definition ---
class Settings(BaseSettings):
    """Manages application configuration using Pydantic."""

    # Load .env file automatically if it exists
    # Field names are matched with environment variables (case-insensitive)
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- LLM Configuration ---
    OPENAI_API_KEY: Optional[str] = None  # Loaded from .env
    DEFAULT_AGENT_LLM_MODEL: str = "gpt-4o-mini"
    DEFAULT_AGENT_LLM_TEMPERATURE: float = 0.2
    
    DEFAULT_PLANNER_LLM_MODEL: str = "gpt-4o-mini"
    DEFAULT_PLANNER_LLM_TEMPERATURE: float = 0.0

    # --- Agent Configuration ---
    MASTER_AGENT_NAME: str = "MasterAgent"
    # Could add default system prompts, example paths, etc. here later

    # --- Framework Configuration ---
    CALL_TRACKER_MAX_HISTORY: int = 1000

    # --- Add other settings as needed ---
    # Example: LOG_LEVEL: str = "INFO"
    # Example: MAX_QUEUE_SIZE: int = 100

    # Default System Prompts - these are the master defaults.
    # If a specific agent's @agent decorator doesn't specify one, this could be a fallback.
    # For now, get_system_prompt in prompts.py handles general agent prompt generation.
    # These are specifically for the planner's components if not overridden by decorator args.
    DEFAULT_PLANNER_SYSTEM_PROMPT: str = """
    You are an expert planning agent. Your task is to understand the user's request and outline a sequence of high-level steps to achieve it.
    Consider the available tools and how they might be used.
    Output your plan as a clear, human-readable, multi-line string, for example, as a markdown list.
    This plan will be given to another AI agent to execute.

    Available tools:
    {tools_string}

    Tool names you can use if relevant for your plan: {tool_names_string}

    Example:
    User request: "Book a flight to Paris for next Tuesday and find a 5-star hotel near the Eiffel Tower for 3 nights."
    Your output plan:
    - Find available flights to Paris for next Tuesday.
    - If flights are found, ask the user to confirm their choice or provide preferences.
    - Once a flight is selected, proceed to book it.
    - Search for 5-star hotels near the Eiffel Tower for 3 nights, corresponding to the flight dates.
    - Present hotel options to the user.
    - If a hotel is chosen, proceed to book it.
    - Confirm all bookings with the user.

    Ensure your output is just the textual plan.
    """
    DEFAULT_PLANNER_USER_PROMPT: str = "task: {task}"
    DEFAULT_BASE_SYSTEM_PROMPT: str = "You are a helpful AI assistant."

# --- 2. Instantiate Settings ---
# This automatically loads values from environment variables and/or the .env file
try:
    settings = Settings()
    logger.info(
        f"Settings loaded. MasterAgentName: {settings.MASTER_AGENT_NAME}, DefaultAgentLLM: {settings.DEFAULT_AGENT_LLM_MODEL}"
    )
    logger.debug(f"CallTracker Max History set to: {settings.CALL_TRACKER_MAX_HISTORY}")
except Exception as e:
    logger.exception(f"FATAL: Failed to load application settings: {e}")
    # Depending on deployment, might want to exit or raise higher here
    settings = None

# --- 3. Define EXPORTABLE CONSTANTS based on settings ---
# These are defined *after* 'settings' is instantiated (or failed).
# Other modules (prompts.py, decorators.py) will import THESE constants.
if settings:
    DEFAULT_PLANNER_SYSTEM_PROMPT = settings.DEFAULT_PLANNER_SYSTEM_PROMPT
    DEFAULT_PLANNER_USER_PROMPT = settings.DEFAULT_PLANNER_USER_PROMPT
    
    DEFAULT_PLANNER_LLM_CONFIG: Dict[str, Any] = {
        "model": settings.DEFAULT_PLANNER_LLM_MODEL,
        "temperature": settings.DEFAULT_PLANNER_LLM_TEMPERATURE
    }
    DEFAULT_AGENT_LLM_CONFIG: Dict[str, Any] = {
        "model": settings.DEFAULT_AGENT_LLM_MODEL,
        "temperature": settings.DEFAULT_AGENT_LLM_TEMPERATURE
    }
    DEFAULT_BASE_SYSTEM_PROMPT = settings.DEFAULT_BASE_SYSTEM_PROMPT
    MASTER_AGENT_NAME = settings.MASTER_AGENT_NAME # Exporting the name if needed elsewhere
else:
    # If settings failed, critical error. These fallbacks allow import but signal a problem.
    # The application should ideally not proceed if settings are None.
    logger.critical("CRITICAL: Settings object is None. Using emergency fallbacks for prompt/config constants. Application may not function correctly.")

# --- 4. Basic Service Creation (can stay here if their framework imports are safe) ---
# For these to be safe, LLMService, OpenAICompletionService, CallTracker must NOT
# import prompts.py or decorators.py or base_agent.py at their module level.
# They should be self-contained or only import other independent framework utilities.
from framework.llm_service import LLMService, OpenAICompletionService
from framework.call_tracker import CallTracker
from framework.tool_manager import ToolManager
from openai import AsyncOpenAI

# Import the MasterAgent class definition
from agents.master_agent import MasterAgent

def create_llm_service(app_settings: Settings) -> Optional[LLMService]:
    """Creates the LLM service using configuration from settings."""
    if not app_settings or not app_settings.OPENAI_API_KEY:
        logger.warning(
            "OPENAI_API_KEY not found in settings or settings not loaded. LLM functionality will be limited."
        )
        return None
    try:
        openai_client = AsyncOpenAI(api_key=app_settings.OPENAI_API_KEY)
        service = OpenAICompletionService(client=openai_client)
        logger.info("LLM Service (OpenAICompletionService) initialized.")
        return service
    except Exception as e:
        logger.exception(f"Failed to initialize LLM Service: {e}")
        return None

# --- Central Instances (basic services only) ---
llm_service: Optional[LLMService] = None
call_tracker: Optional[CallTracker] = None
master_agent: Optional[MasterAgent] = None

if settings:
    llm_service = create_llm_service(settings)
    call_tracker = CallTracker(max_history=settings.CALL_TRACKER_MAX_HISTORY)
    logger.info("CallTracker initialized globally.")

    if llm_service and call_tracker:
        master_agent_tool_manager = ToolManager(agent_name=MASTER_AGENT_NAME)
        logger.info(f"ToolManager for '{MASTER_AGENT_NAME}' created.")
        
        try:
            # Instantiate MasterAgent. Its __init__ will use decorator-defined configs.
            # The @agent decorator on MasterAgent class uses MASTER_AGENT_NAME for its name.
            # The name passed here to __init__ should match that.
            master_agent = MasterAgent(
                name=MASTER_AGENT_NAME, 
                llm_service=llm_service,
                tool_manager=master_agent_tool_manager,
                call_tracker=call_tracker
                # MasterAgent's __init__ and @agent decorator handle other configs like
                # system_prompt (generated if not in decorator), llm_config (from DEFAULT_AGENT_LLM_CONFIG if not in decorator)
            )
            logger.info(
                f"MasterAgent instance '{master_agent.name}' initialized. Planner configured: {hasattr(master_agent, '_planner_config')}"
            )
        except Exception as e_ma:
            logger.exception(f"Failed to initialize MasterAgent: {e_ma}")
            master_agent = None 
    else:
        logger.error("Cannot initialize MasterAgent due to missing LLM Service or CallTracker.")
else:
    logger.error(
        "Application settings failed to load. Basic services (LLM, CallTracker) not initialized."
    )

# --- 5. __all__ for explicit export ---
__all__ = [
    "settings",
    "llm_service",
    "call_tracker",
    "master_agent",
    "DEFAULT_PLANNER_SYSTEM_PROMPT",
    "DEFAULT_PLANNER_USER_PROMPT",
    "DEFAULT_PLANNER_LLM_CONFIG",
    "DEFAULT_AGENT_LLM_CONFIG",
    "DEFAULT_BASE_SYSTEM_PROMPT",
    "MASTER_AGENT_NAME",
]
