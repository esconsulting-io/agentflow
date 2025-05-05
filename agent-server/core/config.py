import logging

from framework import BaseAgent, LLMService, OpenAICompletionService
from framework.call_tracker import CallTracker
from framework.tool_manager import ToolManager
from openai import AsyncOpenAI
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


# --- Pydantic Settings Model ---
class Settings(BaseSettings):
    """Manages application configuration using Pydantic."""

    # Load .env file automatically if it exists
    # Field names are matched with environment variables (case-insensitive)
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- LLM Configuration ---
    OPENAI_API_KEY: str | None = None  # Loaded from .env
    DEFAULT_LLM_MODEL: str = "gpt-4o-mini"
    DEFAULT_LLM_TEMPERATURE: float = 0.2

    # --- Agent Configuration ---
    MASTER_AGENT_NAME: str = "MasterAgent"
    # Could add default system prompts, example paths, etc. here later

    # --- Framework Configuration ---
    CALL_TRACKER_MAX_HISTORY: int | None = 10

    # --- Add other settings as needed ---
    # Example: LOG_LEVEL: str = "INFO"
    # Example: MAX_QUEUE_SIZE: int = 100


# --- Instantiate Settings ---
# This automatically loads values from environment variables and/or the .env file
try:
    settings = Settings()
    logger.info(
        f"Settings loaded. MasterAgent: {settings.MASTER_AGENT_NAME}, Default LLM: {settings.DEFAULT_LLM_MODEL}"
    )
    if settings.CALL_TRACKER_MAX_HISTORY is not None:
        logger.info(f"CallTracker Max History set to: {settings.CALL_TRACKER_MAX_HISTORY}")
except Exception as e:
    logger.exception(f"FATAL: Failed to load application settings: {e}")
    # Depending on deployment, might want to exit or raise higher here
    settings = None

# --- Refactored Service/Component Creation ---


def create_llm_service(app_settings: Settings | None) -> LLMService | None:
    """Creates the LLM service using configuration from settings."""
    if not app_settings:
        logger.error("Cannot create LLM service: Settings not loaded.")
        return None

    api_key = app_settings.OPENAI_API_KEY  # Get from settings object
    if not api_key:
        logger.warning(
            "OPENAI_API_KEY not found in settings. LLM functionality will be limited."
        )
        return None

    try:
        openai_client = AsyncOpenAI(api_key=api_key)
        logger.info("OpenAI client initialized.")
        llm_service_impl = OpenAICompletionService(client=openai_client)
        logger.info("LLM Service initialized.")
        return llm_service_impl
    except Exception as e:
        logger.exception(f"Failed to initialize OpenAI client or LLM Service: {e}")
        return None


# --- Central Instances ---
# Initialize only if settings were loaded successfully
llm_service: LLMService | None = None
call_tracker: CallTracker | None = None
master_tool_manager: ToolManager | None = None
master_agent: BaseAgent | None = None

if settings:
    # Create the LLM service instance
    llm_service = create_llm_service(settings)

    # Create the CallTracker instance using setting if provided
    call_tracker_max_history = settings.CALL_TRACKER_MAX_HISTORY
    call_tracker = CallTracker(max_history=call_tracker_max_history)
    logger.info("CallTracker initialized globally.")

    # Create the ToolManager for the Master Agent using settings
    master_agent_name = settings.MASTER_AGENT_NAME
    master_tool_manager = ToolManager(agent_name=master_agent_name)
    logger.info(f"ToolManager for '{master_agent_name}' initialized globally.")

    # Create the master agent instance, injecting dependencies and config
    if llm_service and call_tracker and master_tool_manager:
        # Prepare the default llm_config dict from settings
        default_agent_llm_config = {
            "model": settings.DEFAULT_LLM_MODEL,
            "temperature": settings.DEFAULT_LLM_TEMPERATURE,
        }
        try:
            master_agent = BaseAgent(
                name=master_agent_name,
                llm_service=llm_service,
                tool_manager=master_tool_manager,
                call_tracker=call_tracker,
                llm_config=default_agent_llm_config,
            )
            logger.info(
                f"Master agent '{master_agent.name}' initialized globally with injected dependencies."
            )
        except Exception as e:
            logger.exception(
                f"Failed to initialize Master Agent '{master_agent_name}': {e}"
            )
            master_agent = None  # Ensure master_agent is None on failure
    else:
        logger.error(
            "Cannot initialize Master Agent due to missing dependencies (LLM Service, CallTracker, or ToolManager)."
        )

else:
    logger.error(
        "Application settings failed to load. Core components not initialized."
    )


# Export the potentially initialized instances AND settings
__all__ = [
    "settings",
    "master_agent",
    "llm_service",
    "call_tracker",
    "master_tool_manager",
]
