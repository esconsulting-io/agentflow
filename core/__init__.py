"""Core initialization and configuration."""

from config.settings import MAIN_AGENT_NAME, settings
from core.startup import get_application

__all__ = [
    "get_application",
    "settings",
    "MAIN_AGENT_NAME",
]
