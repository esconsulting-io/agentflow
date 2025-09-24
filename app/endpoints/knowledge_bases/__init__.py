from fastapi import APIRouter  # type: ignore

from framework.logging.enhanced_logger import get_logger

# Primary routers
router = APIRouter(
    prefix="/api/knowledge-bases", tags=["knowledge-bases"]
)  # mounted at /api/knowledge-bases
doc_router = APIRouter(
    prefix="/knowledge", tags=["knowledge-documents"]
)  # legacy/aux routes

# Shared logger
logger = get_logger()

# Import submodules to register routes with the routers above
from . import (
    browse,  # noqa: E402,F401
    chunk_details,  # noqa: E402,F401
    create,  # noqa: E402,F401
    delete,  # noqa: E402,F401
    documents,  # noqa: E402,F401
    files,  # noqa: E402,F401
    list_get,  # noqa: E402,F401
    preview,  # noqa: E402,F401
    refresh,  # noqa: E402,F401
    search,  # noqa: E402,F401
    summary,  # noqa: E402,F401
    update,  # noqa: E402,F401
)

__all__ = ["router", "doc_router", "logger"]
