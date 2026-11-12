"""Knowledge-base feature capabilities used for deploy-before-migrate rollout."""

from fastapi import Depends

from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.response_models import (
    KnowledgeBaseCapabilitiesResponse,
    KnowledgeBaseCapabilityFeatures,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.knowledge.creation import creation_operations_enabled


@router.get("/capabilities", response_model=KnowledgeBaseCapabilitiesResponse)
async def get_knowledge_base_capabilities(
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> KnowledgeBaseCapabilitiesResponse:
    return KnowledgeBaseCapabilitiesResponse(
        features=KnowledgeBaseCapabilityFeatures(creation_operations=creation_operations_enabled())
    )
