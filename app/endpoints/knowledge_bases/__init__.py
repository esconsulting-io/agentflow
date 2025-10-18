from fastapi import APIRouter  # type: ignore

from framework.logging.enhanced_logger import get_logger

# Primary routers
router = APIRouter(prefix="/api/knowledge-bases", tags=["knowledge-bases"])  # mounted at /api/knowledge-bases
doc_router = APIRouter(prefix="/knowledge", tags=["knowledge-documents"])  # legacy/aux routes

# Shared logger
logger = get_logger()

# Import submodules to register routes with the routers above
from app.endpoints.knowledge_bases import (
    browse,
    chunk_details,
    create,
    delete,
    documents,
    files,
    filter,
    list_get,
    preview,
    refresh,
    search,
    summary,
    update,
)

__all__ = ["router", "doc_router", "logger"]
