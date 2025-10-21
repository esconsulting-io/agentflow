"""Core initialization and configuration."""

from config.settings import MASTER_AGENT_NAME, settings

# Modern database-driven architecture
from core.startup import get_application, initialize_application, startup_sequence

# Legacy alias for backwards compatibility
initialize_app = initialize_application

__all__ = [
    "get_application",
    "initialize_application",
    "initialize_app",  # Legacy alias
    "startup_sequence",
    "settings",
    "MASTER_AGENT_NAME",
]
