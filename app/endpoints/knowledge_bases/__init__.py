from fastapi import APIRouter  # type: ignore

from framework.logging.enhanced_logger import get_logger

# Primary routers
router = APIRouter(prefix="/api/knowledge-bases", tags=["knowledge-bases"])  # mounted at /api/knowledge-bases
doc_router = APIRouter(prefix="/knowledge", tags=["knowledge-documents"])  # auxiliary document routes

# Shared logger
logger = get_logger()

# Import submodules to register routes with the routers above
from app.endpoints.knowledge_bases import (
    browse,
    chunk_details,
    create_from_files,
    create_from_url,
    delete,
    document_viewer,
    documents,
    files,
    filter,
    list_get,
    preview,
    processors,
    refresh,
    search,
    summary,
    update,
)

__all__ = [
    "router",
    "doc_router",
    "logger",
    # Submodule imports below are side-effect imports that register routes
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
