"""Knowledge-base document viewer compatibility route."""

from fastapi import Depends, Query

from app.endpoints.document_viewer import get_knowledge_base_document_view
from app.endpoints.knowledge_bases import doc_router
from app.middleware.auth0_middleware import Auth0User, get_current_user


@doc_router.get("/document")
async def get_document(
    current_user: Auth0User = Depends(get_current_user),
    file_path: str = Query(..., description="S3 key or filename"),
    kb_id: str = Query(..., description="KB ID for scoped document lookup"),
):
    """Fetch a document's raw content for the viewer modal."""
    return await get_knowledge_base_document_view(current_user=current_user, kb_id=kb_id, file_path=file_path)
