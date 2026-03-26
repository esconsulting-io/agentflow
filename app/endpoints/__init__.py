# Endpoints module

from app.endpoints.activity import router as activity_router
from app.endpoints.attachments import router as attachments_router
from app.endpoints.attachments import universal_router as universal_attachments_router
from app.endpoints.batches import router as batches_router
from app.endpoints.cancellation import router as cancellation_router
from app.endpoints.capabilities import router as capabilities_router
from app.endpoints.completions import router as completions_router
from app.endpoints.conversations import router as conversations_router
from app.endpoints.emails import router as emails_router
from app.endpoints.execution import router as execution_router
from app.endpoints.files import router as files_router
from app.endpoints.journey_webhook import router as journey_webhook_router
from app.endpoints.kb import router as kb_router
from app.endpoints.llm import router as llm_router
from app.endpoints.management import router as management_router
from app.endpoints.prompts import router as prompts_router
from app.endpoints.s3_management import router as s3_management_router
from app.endpoints.settings import router as settings_router
from app.endpoints.sfdc import router as sfdc_router
from app.endpoints.subagents import router as subagents_router
from app.endpoints.tasks import router as tasks_router
from app.endpoints.tenant import router as tenant_router
from app.endpoints.tool_cache import router as tool_cache_router
from app.endpoints.vapi_webhook import router as vapi_webhook_router

# Export all routers
__all__ = [
    "management_router",
    "execution_router",
    "capabilities_router",
    "kb_router",
    "cancellation_router",
    "attachments_router",
    "activity_router",
    "universal_attachments_router",
    "conversations_router",
    "emails_router",
    "prompts_router",
    "s3_management_router",
    "settings_router",
    "sfdc_router",
    "subagents_router",
    "tasks_router",
    "tool_cache_router",
    "llm_router",
    "completions_router",
    "batches_router",
    "files_router",
    "journey_webhook_router",
    "tenant_router",
    "vapi_webhook_router",
]
