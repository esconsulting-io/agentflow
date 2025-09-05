# Endpoints module 

from .management import router as management_router
from .execution import router as execution_router
from .capabilities import router as capabilities_router
from .kb import router as kb_router
from .cancellation import router as cancellation_router
from .attachments import router as attachments_router, universal_router as universal_attachments_router
from .prompts import router as prompts_router
from .tracked_data_points import router as tracked_data_points_router
from .s3_management import router as s3_management_router
from .llm import router as llm_router
from .rag_analytics import router as rag_analytics_router
from .rag_evaluation_dev import router as rag_evaluation_dev_router

# Export all routers
__all__ = [
    "management_router",
    "execution_router", 
    "capabilities_router",
    "kb_router",
    "cancellation_router",
    "attachments_router",
    "universal_attachments_router",
    "prompts_router",
    "tracked_data_points_router",
    "s3_management_router",
    "llm_router",
    "rag_analytics_router",
    "rag_evaluation_dev_router",
] 