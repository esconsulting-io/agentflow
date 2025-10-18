"""Core initialization and configuration."""

from config.settings import (
    MASTER_AGENT_NAME,
    llm_service,
    master_agent,
    settings,
)

# New database-driven architecture imports
from core.startup import initialize_application, startup_sequence

# Legacy aliases for backwards compatibility
initialize_app = initialize_application

__all__ = [
    "initialize_application",
    "initialize_app",  # Legacy alias
    "startup_sequence",
    "settings",
    "MASTER_AGENT_NAME",
    "llm_service",
    "master_agent",
]
