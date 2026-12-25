import importlib as _importlib

from fastapi import APIRouter

from agentflow_core.observability.enhanced_logger import get_logger

# Primary routers
router = APIRouter(prefix="/knowledge-bases", tags=["knowledge-bases"])

# Shared logger
logger = get_logger()

# Import submodules to register routes with the routers above

_submodules = [
    "browse",
    "chunk_details",
    "create_from_files",
    "create_from_url",
    "delete",
    "documents",
    "files",
    "filter",
    "search",
    "source_actions",
    "source_inventory",
    "templates",
    "list_get",
    "preview",
    "processors",
    "refresh",
    "update",
]
for _mod in _submodules:
    _importlib.import_module(f"agentflow_core.app.endpoints.knowledge_bases.{_mod}")

__all__ = [
    "router",
    "logger",
]
