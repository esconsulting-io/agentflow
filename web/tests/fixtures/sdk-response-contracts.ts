import type * as Core from "@es-agentflow/sdk";

export const minimalCoreResponses = {
  "memoryPolicy": {},
  "conversation": {
    "active_goal_attention_since": null,
    "created_at": "2026-12-16T00:00:00Z",
    "id": "90000000-0000-4000-8000-000000000001",
    "is_active": false,
    "metadata": {},
    "origin_type": "user_chat",
    "updated_at": "2026-12-16T00:00:00Z"
  },
  "integrationAvailability": {
    "available": false,
    "tool_name": "fixture"
  },
  "integrationDependency": {
    "available": false,
    "configured": false,
    "display_name": null,
    "provider_id": null,
    "required": false,
    "source": "tenant",
    "visibility": "catalog"
  },
  "knowledgeBase": {
    "agents": [],
    "animation_type": null,
    "available": false,
    "chunk_count": 1,
    "chunk_size": null,
    "chunking_strategy": null,
    "context_max_chars": null,
    "contextual_batch_size": null,
    "contextual_model": null,
    "created_at": null,
    "created_by_user_id": null,
    "default_field_alphas": null,
    "default_for_new_agent": false,
    "default_title_alpha": null,
    "document_count": 1,
    "editable": false,
    "embedding_model": null,
    "enrichment_completed_at": null,
    "enrichment_schema": null,
    "file_count": 1,
    "group": null,
    "icon": null,
    "icon_color": null,
    "icon_variant": null,
    "id": "90000000-0000-4000-8000-000000000001",
    "index_state": "empty",
    "is_public": false,
    "multi_vector_fields": null,
    "name": "fixture",
    "overlap_percentage": null,
    "owner_scope": null,
    "processing_error": null,
    "processing_status": null,
    "refresh_required_settings": [],
    "requires_refresh": false,
    "requires_reindex": false,
    "reranker_model": null,
    "reranker_top_n": null,
    "scope_relation": "tenant",
    "searchable_index_fingerprint": null,
    "searchable_index_version": null,
    "source": "system",
    "source_config": null,
    "source_paths": null,
    "source_type": null,
    "tags": [],
    "updated_at": null,
    "vector_db_type": null
  },
  "contentPage": {
    "chunks": [],
    "filter": {
      "source_file": null
    },
    "has_next": false,
    "has_previous": false,
    "next_cursor": null,
    "page_size": 1,
    "total_chunks": 1,
    "total_pages": 1
  },
  "documentLocator": {
    "document_id": "90000000-0000-4000-8000-000000000001",
    "kb_id": "90000000-0000-4000-8000-000000000001"
  },
  "document": {
    "display_name": "fixture",
    "document_id": "90000000-0000-4000-8000-000000000001",
    "filename": "fixture",
    "filepath": "fixture"
  },
  "mcpCatalog": {
    "auth_type": null,
    "catalog_id": "90000000-0000-4000-8000-000000000001",
    "category": "fixture",
    "description": "fixture",
    "display_name": "fixture",
    "endpoint_url": null,
    "icon": null,
    "installable": false,
    "next_action": "oauth",
    "read_write_notes": "fixture",
    "risk_tier": "low",
    "server_name": null,
    "source_urls": [],
    "status": "supported",
    "status_reason": "fixture",
    "supports_secretless_discovery": false,
    "supports_secretless_oauth_metadata": false,
    "transport": "streamable_http",
    "validation_notes": "fixture"
  },
  "mcpServer": {
    "auth_type": "none",
    "available": false,
    "catalog_digest": null,
    "catalog_tool_count": 1,
    "credentials": [],
    "description": null,
    "display_name": "fixture",
    "endpoint_url": "https://example.invalid/fixture",
    "has_oauth_client_secret": false,
    "icon": null,
    "id": "90000000-0000-4000-8000-000000000001",
    "imported_tool_count": 1,
    "last_discovered_at": null,
    "name": "fixture",
    "oauth_client_id": null,
    "oauth_issuer": null,
    "oauth_scopes": null,
    "tenant_context_header": null,
    "trust_read_only_hints": false
  },
  "mcpDiscovery": {
    "catalog_digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "protocol_version": "fixture",
    "server_name": null,
    "server_version": null,
    "tools": []
  },
  "model": {
    "assignedHelpers": [],
    "availabilityReason": null,
    "available": false,
    "byoAllowed": false,
    "capabilities": {
      "contextWindow": null,
      "reasoning": null,
      "samplingConstraints": {},
      "supportedSamplingParameters": [],
      "supportsJsonObjectResponseFormat": false,
      "supportsJsonSchemaResponseFormat": false,
      "supportsReasoning": false,
      "supportsStreaming": false,
      "supportsTextVerbosity": false,
      "supportsTools": null,
      "supportsVision": false
    },
    "capabilityContractVersion": 1,
    "defaultReasoningEffort": null,
    "description": "fixture",
    "id": "90000000-0000-4000-8000-000000000001",
    "name": "fixture",
    "pricingMode": "unavailable",
    "provider": "fixture",
    "providerAccessReason": null,
    "providerAccessible": null,
    "releasedAt": "fixture",
    "supportedReasoningEfforts": null,
    "supportedTextVerbosity": null
  },
  "promptChip": {
    "icon": "90000000-0000-4000-8000-000000000001",
    "label": "fixture",
    "prompt": "fixture"
  },
  "skillDraft": {
    "description": "fixture",
    "name": "fixture"
  },
  "topics": {
    "processing": {
      "activity_start_at": "2026-12-16T00:00:00Z",
      "cycle_pending": false,
      "issues": [],
      "last_error": null,
      "last_result": {},
      "last_run_at": null,
      "run_expires_at": null,
      "status_counts": {}
    },
    "settings": {},
    "topics": []
  },
  "usageBudget": {
    "percent_used": 1,
    "remaining_usd": 1,
    "remaining_usd_exact": "1",
    "tenant_cap_usd": 1,
    "tenant_cap_usd_exact": "1"
  },
  "principal": {
    "kind": "human",
    "principal_id": "90000000-0000-4000-8000-000000000001"
  },
  "budgetUsage": {
    "before": "2026-12-16T00:00:00Z",
    "lineage": [],
    "primary_budget": {
      "authorized_monthly_cost_usd": 1,
      "authorized_monthly_cost_usd_exact": "1",
      "committed_cost_usd": 1,
      "committed_cost_usd_exact": "1",
      "effective_cap_usd": 1,
      "effective_cap_usd_exact": "1",
      "outstanding_granted_usd": 1,
      "outstanding_granted_usd_exact": "1",
      "over_limit": false,
      "percent_used": 1,
      "recorded_monthly_cost_usd": 1,
      "recorded_monthly_cost_usd_exact": "1",
      "remaining_usd": 1,
      "remaining_usd_exact": "1",
      "retained_recovery_usd": 1,
      "retained_recovery_usd_exact": "1",
      "source": {},
      "subject": {
        "provider": "fixture",
        "subject_id": "90000000-0000-4000-8000-000000000001",
        "subject_type": "fixture"
      },
      "unsettled_reserved_usd": 1,
      "unsettled_reserved_usd_exact": "1"
    },
    "rollups": [],
    "since": "2026-12-16T00:00:00Z"
  },
  "scopedOverride": {
    "override_document": {},
    "provider": "fixture",
    "scope_id": "90000000-0000-4000-8000-000000000001",
    "scope_type": "fixture"
  },
  "scopeBinding": {
    "binding_action": "add",
    "binding_document": {},
    "excluded_external_scope_ids": [],
    "included_external_scope_ids": [],
    "inheritance_policy": "inherit",
    "provider": "fixture",
    "resource_id": "90000000-0000-4000-8000-000000000001",
    "resource_type": "skill",
    "scope_id": "90000000-0000-4000-8000-000000000001",
    "scope_type": "product"
  },
  "tenantBudget": {
    "available_counter_rule_types": [],
    "counter_rules": {},
    "period_resets_at": "2026-12-16T00:00:00Z",
    "policy_digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "policy_id": "90000000-0000-4000-8000-000000000001",
    "policy_lock_version": 1,
    "policy_version": 1,
    "primary_budget": {
      "authorized_monthly_cost_usd": 1,
      "authorized_monthly_cost_usd_exact": "1",
      "committed_cost_usd": 1,
      "committed_cost_usd_exact": "1",
      "effective_cap_usd": 1,
      "effective_cap_usd_exact": "1",
      "outstanding_granted_usd": 1,
      "outstanding_granted_usd_exact": "1",
      "over_limit": false,
      "percent_used": 1,
      "recorded_monthly_cost_usd": 1,
      "recorded_monthly_cost_usd_exact": "1",
      "remaining_usd": 1,
      "remaining_usd_exact": "1",
      "retained_recovery_usd": 1,
      "retained_recovery_usd_exact": "1",
      "source": {},
      "subject": {
        "provider": "fixture",
        "subject_id": "90000000-0000-4000-8000-000000000001",
        "subject_type": "tenant"
      },
      "unsettled_reserved_usd": 1,
      "unsettled_reserved_usd_exact": "1"
    },
    "tenant_cap_usd": 1,
    "tenant_cap_usd_exact": "1",
    "user_budget_enabled": false
  },
  "reconciliation": {
    "chat_enforcement_enabled": true,
    "next_cursor": null,
    "observed_at": "2026-12-16T00:00:00Z",
    "period_start": "fixture",
    "policy_id": "90000000-0000-4000-8000-000000000001",
    "policy_version": 1,
    "primary_budget": {
      "active_attempts": 1,
      "authorized_usd": 1,
      "authorized_usd_exact": "1",
      "cap_usd": null,
      "cap_usd_exact": null,
      "generation": "fixture",
      "policy_digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "remaining_usd": null,
      "remaining_usd_exact": null,
      "reserved_usd": 1,
      "reserved_usd_exact": "1",
      "settled_usd": 1,
      "settled_usd_exact": "1",
      "subject": {
        "provider": "fixture",
        "subject_id": "90000000-0000-4000-8000-000000000001",
        "subject_type": "tenant"
      }
    },
    "principals": [],
    "projection_revision": "fixture",
    "scope_key": "fixture",
    "tenant_name": "fixture",
    "user_budget_enabled": false
  }
} satisfies {
  memoryPolicy: Core.MemoryPolicy;
  conversation: Core.ConversationMetadataResponse;
  integrationAvailability: Core.ToolIntegrationAvailabilityInfo;
  integrationDependency: Core.ToolIntegrationDependencyAvailabilityInfo;
  knowledgeBase: Core.KnowledgeBaseSummary;
  contentPage: Core.KnowledgeBaseContentPage;
  documentLocator: Core.KnowledgeBaseDocumentViewerLocator;
  document: Core.KnowledgeBaseDocumentResponse;
  mcpCatalog: Core.McpCatalogEntry;
  mcpServer: Core.McpServer;
  mcpDiscovery: Core.McpDiscovery;
  model: Core.CatalogModelResponse;
  promptChip: Core.PromptChip;
  skillDraft: Core.SkillDraftContent;
  topics: Core.TopicOverview;
  usageBudget: Core.UsageBudget;
  principal: Core.PrincipalDisplay;
  budgetUsage: Core.BudgetUsageSummaryResponse;
  scopedOverride: Core.ScopedConfigOverrideResponse;
  scopeBinding: Core.ScopedResourceBindingResponse;
  tenantBudget: Core.BudgetResponse;
  reconciliation: Core.UsageEnforcementDiagnosticsResponse;
};

export const searchWithUnknownTiming = {
  "documents": [
    {
      "bm25_score": null,
      "char_count": 1,
      "chunk_index": 1,
      "citation_id": null,
      "content": "fixture",
      "document_id": null,
      "id": "90000000-0000-4000-8000-000000000001",
      "kb_id": null,
      "metadata": {},
      "rrf_score": null,
      "score": null,
      "score_kind": null,
      "semantic_score": null,
      "source": null,
      "source_file": "fixture",
      "viewer_locator": null,
      "word_count": 1
    }
  ],
  "search_metadata": {
    "advanced_features": null,
    "errors": null,
    "explanation": "fixture",
    "fusion_method": null,
    "kb_timings": [
      {
        "duration_ms": null,
        "kb_name": "fixture",
        "result_count": 1
      }
    ],
    "knowledge_bases_searched": [
      "fixture"
    ],
    "limit": 1,
    "per_kb_limit": null,
    "processing_time_ms": null,
    "query": "fixture",
    "score_kind": "cosine_similarity",
    "search_type": "semantic",
    "similarity_threshold": null,
    "threshold_applied_to": "all_results",
    "truncated": null
  },
  "total_results": 1
} satisfies Core.KnowledgeBaseSearchResponse;
