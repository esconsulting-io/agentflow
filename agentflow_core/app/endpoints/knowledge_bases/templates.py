from typing import Annotated

from fastapi import Depends, Query

from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseTemplateResponse, KnowledgeBaseTemplateSource
from app.middleware.auth import get_current_user
from framework.identity.principal import AuthenticatedPrincipal
from framework.knowledge.kb_templates import load_kb_templates

# Code-managed KB recipes.
KB_TEMPLATE_LIST_LIMIT = 100


@router.get("/templates", response_model=list[KnowledgeBaseTemplateResponse])
async def list_knowledge_base_templates(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    limit: Annotated[
        int, Query(ge=1, le=KB_TEMPLATE_LIST_LIMIT, description="Most templates to return")
    ] = KB_TEMPLATE_LIST_LIMIT,
) -> list[KnowledgeBaseTemplateResponse]:
    """List code-managed KB recipes available to the current tenant."""
    return [
        KnowledgeBaseTemplateResponse(
            key=template.key,
            name=template.name,
            description=template.description,
            agents=list(template.agents),
            source_type=template.source_type,
            source=KnowledgeBaseTemplateSource.model_validate(
                {key: value for key, value in template.source.items() if key in {"type", "url", "url_from", "crawl"}}
            ),
            defaults=template.defaults,
            template_only=template.template_only,
        )
        for template in load_kb_templates()
        if template.applies_to_tenant(current_user.tenant_name)
    ][:limit]
