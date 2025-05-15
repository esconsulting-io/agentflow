# Core package
from typing import Optional # For type hinting master_agent
# No direct import of BaseAgent needed here for master_agent type hint if relying on instance from config

# Import specific instances and config from .config
# These names (llm_service, call_tracker, master_agent, MASTER_AGENT_NAME)
# are directly defined and exported by core.config
from .config import (
    settings,
    llm_service,
    call_tracker,
    master_agent, 
    MASTER_AGENT_NAME, 
    DEFAULT_PLANNER_SYSTEM_PROMPT,
    DEFAULT_PLANNER_USER_PROMPT,
    DEFAULT_PLANNER_LLM_CONFIG,
    DEFAULT_AGENT_LLM_CONFIG,
    DEFAULT_BASE_SYSTEM_PROMPT,
)

# Import bootstrap to ensure its module-level code runs.
# bootstrap.py will use the master_agent instance imported from core.config (via core).
from . import bootstrap # noqa F401

__all__ = [
    "settings",
    "llm_service",
    "call_tracker",
    "master_agent", # The MasterAgent instance
    "MASTER_AGENT_NAME",
    "DEFAULT_PLANNER_SYSTEM_PROMPT",
    "DEFAULT_PLANNER_USER_PROMPT",
    "DEFAULT_PLANNER_LLM_CONFIG",
    "DEFAULT_AGENT_LLM_CONFIG",
    "DEFAULT_BASE_SYSTEM_PROMPT",
    "bootstrap",
]

import logging
_core_init_logger = logging.getLogger("core.__init__")
_core_init_logger.info(f"CORE __INIT__ executed. master_agent (from .config): {master_agent} (id: {id(master_agent)})")
