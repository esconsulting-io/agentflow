from fastapi import Depends

from app.endpoints.knowledge_bases import router
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.knowledge.kb_templates import load_kb_templates


@router.get("/templates")
async def list_knowledge_base_templates(current_user: AuthenticatedPrincipal = Depends(get_current_user)):
    """List code-managed KB recipes available to the current tenant."""
    templates = []
    for template in load_kb_templates():
        if not template.applies_to_tenant(current_user.tenant_name):
            continue
        templates.append(
            {
                "key": template.key,
                "name": template.name,
                "description": template.description,
                "agents": list(template.agents),
                "source_type": template.source_type,
                "source": {
                    key: value for key, value in template.source.items() if key in {"type", "url", "url_from", "crawl"}
                },
                "defaults": template.defaults,
                "template_only": template.template_only,
            }
        )
    return templates
