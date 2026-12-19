// Actual Core alpha _catalog_fields + KnowledgeBaseDetail output, with fictitious data.
export function kbCatalogWire(){return {
  "id": "11111111-1111-4111-8111-111111111111",
  "name": "Fictitious handbook",
  "description": "Fictitious catalog metadata.",
  "source": "custom",
  "available": true,
  "editable": true,
  "default_for_new_agent": false,
  "agents": [
    {
      "id": "33333333-3333-4333-8333-333333333333",
      "name": "Fictitious assistant"
    }
  ],
  "created_at": "2026-11-19T15:00:00.123456Z",
  "updated_at": "2026-11-19T15:00:01.123456Z",
  "tags": [],
  "group": null,
  "icon": null,
  "icon_variant": null,
  "icon_color": null,
  "animation_type": null,
  "source_type": "file",
  "source_paths": [],
  "vector_db_type": null,
  "chunk_size": null,
  "overlap_percentage": null,
  "chunking_strategy": null,
  "embedding_model": null,
  "enrichment_schema": null,
  "contextual_model": null,
  "contextual_mode": null,
  "contextual_batch_size": null,
  "context_max_chars": null,
  "multi_vector_fields": null,
  "default_title_alpha": null,
  "default_field_alphas": null,
  "reranker_model": null,
  "reranker_top_n": null,
  "query_processor_config": null,
  "source_config": null,
  "processing_status": "completed",
  "processing_error": null,
  "requires_refresh": false,
  "refresh_required_settings": [],
  "requires_reindex": false,
  "searchable_index_fingerprint": null,
  "searchable_index_version": null,
  "file_count": 2,
  "document_count": 2,
  "chunk_count": 9,
  "index_state": "ready",
  "enrichment_completed_at": null,
  "is_public": false,
  "created_by_user_id": "fictitious-user",
  "owner_scope": {
    "provider": "standalone",
    "scope_type": "product",
    "scope_id": "22222222-2222-4222-8222-222222222222"
  },
  "scope_relation": "local",
  "capabilities": {
    "search_types": [
      "semantic",
      "keyword",
      "hybrid"
    ],
    "features": {
      "reranking": false,
      "query_expansion": true,
      "hyde": true,
      "surrounding_chunks": true,
      "llm_metadata_enrichment": false,
      "contextual_retrieval": false,
      "multi_vector": false
    }
  },
  "files_without_readable_content": [],
  "processing_stats": {
    "total_characters": 1200,
    "total_words": 240,
    "avg_chunk_size": 133.3
  }
};}
