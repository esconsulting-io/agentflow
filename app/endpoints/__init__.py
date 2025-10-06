# Endpoints module

from app.endpoints.attachments import router as attachments_router
from app.endpoints.attachments import universal_router as universal_attachments_router
from app.endpoints.cancellation import router as cancellation_router
from app.endpoints.capabilities import router as capabilities_router
from app.endpoints.emails import router as emails_router
from app.endpoints.enrichment import router as enrichment_router
from app.endpoints.execution import router as execution_router
from app.endpoints.kb import router as kb_router
from app.endpoints.llm import router as llm_router
from app.endpoints.management import router as management_router
from app.endpoints.prompts import router as prompts_router
from app.endpoints.rag_analytics import router as rag_analytics_router
from app.endpoints.rag_evaluation_dev import router as rag_evaluation_dev_router
from app.endpoints.s3_management import router as s3_management_router
from app.endpoints.tool_cache import router as tool_cache_router
from app.endpoints.tracked_data_points import router as tracked_data_points_router

# Export all routers
__all__ = [
    "management_router",
    "execution_router",
    "capabilities_router",
    "kb_router",
    "cancellation_router",
    "attachments_router",
    "universal_attachments_router",
    "emails_router",
    "enrichment_router",
    "prompts_router",
    "tracked_data_points_router",
    "s3_management_router",
    "tool_cache_router",
    "llm_router",
    "rag_analytics_router",
    "rag_evaluation_dev_router",
]
