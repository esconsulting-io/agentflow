"""A valid ``KnowledgeBaseDetail`` for route tests that stub the catalog read."""

from agentflow_core.app.endpoints.knowledge_bases.list_get import _catalog_fields
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseDetail
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority
from tests.fixtures.knowledge_bases import stored_config


def knowledge_base_detail_fixture(knowledge_base_id: str, *, available: bool = True) -> KnowledgeBaseDetail:
    row = {
        "id": knowledge_base_id,
        "name": "PublicKB",
        "description": None,
        "config": stored_config(),
        "is_public": True,
        "created_by_user_id": None,
        "created_at": None,
        "updated_at": None,
        "enrichment_completed_at": None,
        "chunk_count": 0,
        "document_count": 0,
        "file_count": 0,
        "source_index_empty": False,
        "available": available,
        "owner_provider": None,
        "owner_scope_type": None,
        "owner_scope_id": None,
        "managed_by": None,
        "has_source_inventory": False,
        "visible_processing_status": None,
    }
    return KnowledgeBaseDetail.model_validate(
        {
            **_catalog_fields(row, scope_authority=KnowledgeBaseScopeAuthority(), can_write=True, agents=[]),
            "processing_stats": {"total_characters": 0, "total_words": 0, "avg_chunk_size": 0.0},
            "files_without_readable_content": [],
        }
    )
