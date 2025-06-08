"""
Application configuration.
Constants are defined BEFORE imports to avoid circular dependencies.
"""

from typing import Dict, Any, Optional

# ============ CONSTANTS  ============
# These can be imported by decorators.py without causing circular imports
DEFAULT_AGENT_LLM_MODEL = "gpt-4o"
DEFAULT_AGENT_LLM_TEMPERATURE = 0.1
# DEFAULT_AGENT_MAX_TOKENS = 2048 # Example: Add if you want a default max_tokens

DEFAULT_ENABLE_REFLECTION = False
DEFAULT_REFLECTION_LLM_MODEL = "gpt-4o"
DEFAULT_REFLECTION_LLM_TEMPERATURE = 0.0
DEFAULT_MAX_REFLECTION_ATTEMPTS = 1
# DEFAULT_REFLECTION_MAX_TOKENS = 1024

DEFAULT_ENABLE_PLANNING = False
DEFAULT_PLANNING_LLM_MODEL = "gpt-4o"
DEFAULT_PLANNING_LLM_TEMPERATURE = 0.5
# DEFAULT_PLANNING_MAX_TOKENS = 768

DEFAULT_ENABLE_THINKING = False
DEFAULT_THINKING_LLM_MODEL = "gpt-4o"
DEFAULT_THINKING_LLM_TEMPERATURE = 1.0

MASTER_AGENT_NAME = "MasterAgent"
CALL_TRACKER_MAX_HISTORY = 1000

# Export these for backward compatibility & direct use
DEFAULT_AGENT_LLM_CONFIG: Dict[str, Any] = { # Added type hint
    "model": DEFAULT_AGENT_LLM_MODEL,
    "temperature": DEFAULT_AGENT_LLM_TEMPERATURE,
    # "max_tokens": DEFAULT_AGENT_MAX_TOKENS, # Uncomment if using
}

DEFAULT_REFLECTION_LLM_CONFIG: Dict[str, Any] = { # Added type hint
    "model": DEFAULT_REFLECTION_LLM_MODEL,
    "temperature": DEFAULT_REFLECTION_LLM_TEMPERATURE,
    # "max_tokens": DEFAULT_REFLECTION_MAX_TOKENS, # Uncomment if using
}

DEFAULT_PLANNING_LLM_CONFIG: Dict[str, Any] = { # Added type hint
    "model": DEFAULT_PLANNING_LLM_MODEL,
    "temperature": DEFAULT_PLANNING_LLM_TEMPERATURE,
    # "max_tokens": DEFAULT_PLANNING_MAX_TOKENS, # Uncomment if using
}

DEFAULT_THINKING_LLM_CONFIG: Dict[str, Any] = {
    "model": DEFAULT_THINKING_LLM_MODEL,
    "temperature": DEFAULT_THINKING_LLM_TEMPERATURE,
}

# Research Tool Configuration
DEFAULT_RESEARCH_MAX_ITERATIONS = 2
DEFAULT_RESEARCH_QUALITY_THRESHOLD = 0.8
DEFAULT_RESEARCH_SOURCES_PER_ITERATION = 3

# Research Phase LLM Configurations
DEFAULT_RESEARCH_PLANNING_LLM_CONFIG: Dict[str, Any] = {
    "model": "gpt-4",
    "temperature": 0.5,  # Creative for diverse search strategies
}

DEFAULT_RESEARCH_THINKING_LLM_CONFIG: Dict[str, Any] = {
    "model": "gpt-4",
    "temperature": 0.3,  # Focused for analysis
}

DEFAULT_RESEARCH_REFLECTION_LLM_CONFIG: Dict[str, Any] = {
    "model": "gpt-4", 
    "temperature": 0.1,  # Conservative for evaluation
}

DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG: Dict[str, Any] = {
    "model": "gpt-4",
    "temperature": 0.2,  # Balanced for synthesis
}

# ERROR RECOVERY CONFIGURATION (TODO: Implement in BaseAgent)
# When enabled, agents will use planning to recover from tool/sub-agent errors
# DEFAULT_ERROR_RECOVERY_LLM_CONFIG = {
#     "model": "gpt-4o-mini",  
#     "temperature": 0.3,
# }
# DEFAULT_ERROR_RECOVERY_MAX_ATTEMPTS = 1
# DEFAULT_ERROR_RECOVERY_PROMPT = """
# You are an error recovery specialist. A tool or sub-agent has failed with the following error:

# Error Type: {error_type}
# Error Message: {error_message}
# Tool/Agent Name: {tool_name}
# Original Task: {original_task}
# Number of Attempts: {attempts}

# Analyze this error and determine the best recovery strategy:
# 1. Can this be resolved by modifying the input parameters?
# 2. Is there an alternative tool or approach that could accomplish the same goal?
# 3. Should we break down the task into smaller steps?
# 4. Is this a permanent failure that requires user intervention?

# Provide your analysis and recommended next steps.
# """

# ============ NOW SAFE TO IMPORT ============
import os
from pydantic_settings import BaseSettings, SettingsConfigDict

# Only import logger AFTER constants are defined
from framework.enhanced_logger import get_logger

logger = get_logger()

# ============ SETTINGS ============
class Settings(BaseSettings):
    """Environment-based settings that can override defaults."""
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    
    # API Keys
    OPENAI_API_KEY: Optional[str] = None
    
    # Logging
    LOG_LEVEL: str = "INFO"
    
    # These use the constants as defaults but can be overridden by env vars
    # For LLM configs, individual components are defined above and used to build the dicts.
    # The dicts (DEFAULT_AGENT_LLM_CONFIG etc.) are the true source of default LLM params.
    MASTER_AGENT_NAME: str = MASTER_AGENT_NAME
    CALL_TRACKER_MAX_HISTORY: int = CALL_TRACKER_MAX_HISTORY

# Create settings instance
try:
    settings = Settings() # type: ignore
    logger.info(f"Settings loaded successfully")
except Exception as e:
    logger.critical(f"Failed to load settings: {e}")
    settings = None # type: ignore

# ============ DEFERRED SERVICE CREATION ============
# These will be created by the application factory at startup
llm_service: Optional[Any] = None
call_tracker: Optional[Any] = None
master_agent: Optional[Any] = None

# Export what's needed
__all__ = [
    # Constants (available immediately)
    "DEFAULT_AGENT_LLM_CONFIG",
    "DEFAULT_REFLECTION_LLM_CONFIG", 
    "DEFAULT_PLANNING_LLM_CONFIG",
    "DEFAULT_THINKING_LLM_CONFIG",
    "DEFAULT_ENABLE_PLANNING",
    "DEFAULT_ENABLE_REFLECTION",
    "DEFAULT_ENABLE_THINKING",
    "DEFAULT_MAX_REFLECTION_ATTEMPTS",
    "MASTER_AGENT_NAME",
    
    # Research Tool Configuration
    "DEFAULT_RESEARCH_MAX_ITERATIONS",
    "DEFAULT_RESEARCH_QUALITY_THRESHOLD",
    "DEFAULT_RESEARCH_SOURCES_PER_ITERATION",
    "DEFAULT_RESEARCH_PLANNING_LLM_CONFIG",
    "DEFAULT_RESEARCH_THINKING_LLM_CONFIG",
    "DEFAULT_RESEARCH_REFLECTION_LLM_CONFIG",
    "DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG",
    
    # Settings instance
    "settings",
]
