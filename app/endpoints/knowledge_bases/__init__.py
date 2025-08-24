from fastapi import APIRouter  # type: ignore

from framework.logging.enhanced_logger import get_logger

# Primary routers
router = APIRouter(prefix="/knowledge-bases", tags=["knowledge-bases"])  # mounted at /knowledge-bases
doc_router = APIRouter(prefix="/knowledge", tags=["knowledge-documents"])  # legacy/aux routes

# Shared logger
logger = get_logger()

# Import submodules to register routes with the routers above
from . import list_get  # noqa: E402,F401
from . import files  # noqa: E402,F401
from . import browse  # noqa: E402,F401
from . import search  # noqa: E402,F401
from . import create  # noqa: E402,F401
from . import update  # noqa: E402,F401
from . import delete  # noqa: E402,F401
from . import refresh  # noqa: E402,F401
from . import summary  # noqa: E402,F401
from . import chunk_details  # noqa: E402,F401
from . import documents  # noqa: E402,F401
from . import preview  # noqa: E402,F401

__all__ = ["router", "doc_router", "logger"]


