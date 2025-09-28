"""Core initialization and configuration."""

from config.settings import (
    MASTER_AGENT_NAME,
    llm_service,
    master_agent,
    settings,
)

# Legacy imports for backwards compatibility
from .startup import create_services, initialize_app_clean

__all__ = [
    "initialize_app_clean",
    "create_services",
    "settings",
    "MASTER_AGENT_NAME",
    "llm_service",
    "master_agent",
]
