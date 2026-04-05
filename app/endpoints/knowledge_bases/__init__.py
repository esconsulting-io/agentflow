import importlib as _importlib

from fastapi import APIRouter  # type: ignore

from framework.logging.enhanced_logger import get_logger

# Primary routers
router = APIRouter(prefix="/api/knowledge-bases", tags=["knowledge-bases"])  # mounted at /api/knowledge-bases
doc_router = APIRouter(prefix="/knowledge", tags=["knowledge-documents"])  # auxiliary document routes

# Shared logger
logger = get_logger()

# Import submodules to register routes with the routers above

_submodules = [
    "browse",
    "chunk_details",
    "create_from_files",
    "create_from_url",
    "delete",
    "document_viewer",
    "documents",
    "files",
    "filter",
    "list_get",
    "preview",
    "processors",
    "refresh",
    "search",
    "summary",
    "update",
]
for _mod in _submodules:
    _importlib.import_module(f"app.endpoints.knowledge_bases.{_mod}")

__all__ = [
    "router",
    "doc_router",
    "logger",
]
