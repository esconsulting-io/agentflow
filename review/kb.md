# Knowledge Base / RAG Production Readiness Review

Fresh current-tree assessment for `framework/knowledge`, `app/endpoints/knowledge_bases`, KB registry/bootstrap, PGVector ingestion/search, metadata filtering, reranking, query rewriting, S3-backed files, and tenant scoping.

## Overall Assessment

The KB system is directionally production-capable: PGVector is the only real backend, tenant-scoped DSN selection is enforced, raw SQL filters are rejected, metadata filter keys are identifier-validated, and document re-ingest uses per-KB `DELETE` + transactional insert to prevent same-document stale chunks.

Status update after the approved remediation pass: direct PGVector-backed replace/remove operations are now safer, uploaded/S3 source paths are persisted and restored, top-level KB search timeout coverage is broader, multi-KB timeout budgets include initialization and the inner KB search call, `rerank=False` suppresses configured rerankers, and unsupported metadata filter operators fail loudly. The remaining KB work is now mostly about cleaner boundaries, explicit policy, and operational lifecycle rather than the original stale-document bugs.

The main readiness blockers are not exotic RAG quality problems. They are lifecycle and boundary bugs:

- KB document lifecycle now removes stale PGVector chunks for the direct replace/remove paths, but the implementation is still a lifecycle method on `KnowledgeBase` rather than a small document service with transaction/shadow-swap semantics.
- Existing-KB upload state is improved for source persistence, but S3-backed document membership still needs one authoritative model across refresh, remove, and re-ingest.
- Search has no coherent end-to-end latency budget across query rewrite, HyDE, multi-query, embeddings, vector search, reranking, MMR, and multi-KB fan-out.
- The object boundaries are halfway between a god-object and a service-oriented design: `KnowledgeBase` still owns persistence, ingestion, S3 refresh, search orchestration entry, registry delegation, and stats; `PGVectorDB` owns schema, migrations, document repository, hybrid SQL, metadata DSL, and connection pooling.

## Prioritized Findings

### P0 - None Found

I did not find an obvious current-tree tenant-crossing issue in the KB/PGVector path. `PGVectorDB` refuses to build from ambient `DATABASE_URL` without a tenant or explicit DSN (`framework/knowledge/vectordb/pgvector_db.py:63`), and per-KB mutations/searches consistently include `kb_id` when operating through normal KB instances.

### P1 - File lifecycle correctness is safer but still needs a service boundary

References:

- `framework/knowledge/knowledge_base.py:281`
- `framework/knowledge/knowledge_base.py:520`
- `framework/knowledge/knowledge_base.py:655`
- `framework/knowledge/knowledge_base.py:660`
- `app/endpoints/knowledge_bases/update.py:103`

Original finding: `replace_files()` and `remove_files()` mutated `self.source_paths` and then relied on `build_or_load()`, which treated existing chunks as a valid cache. That could leave replaced or removed documents searchable while returning `"status": "completed"`.

Phase 4 status: **partially remediated**. `remove_files()` now explicitly deletes matching PGVector documents and refuses broad basename deletion when two files share the same basename. `replace_files()` now snapshots existing documents, forces replacement content to rebuild instead of accepting the old vector cache, deletes old vector rows only after that build succeeds, restores the previous source config on failure, and persists source changes.

Remaining risk: this is still lifecycle logic inside the `KnowledgeBase` facade, not a small transactional document service. A full production version should use a shadow-build or explicit transaction model so replace is atomic from the caller's perspective and can report rollback/partial-cleanup state precisely.

### P1 - Existing-KB document upload still needs one authoritative membership model

References:

- `app/endpoints/knowledge_bases/documents.py:99`
- `app/endpoints/knowledge_bases/documents.py:117`
- `app/endpoints/knowledge_bases/documents.py:130`
- `framework/batch/processor.py:1094`
- `framework/knowledge/knowledge_base.py:668`

Original finding: `POST /{id}/documents` uploaded files to S3 and queued a `kb_ingest` job, but durable KB file/source state could diverge from the indexed chunks.

Phase 4 status: source paths are now persisted and restored for uploaded/S3-backed KB content, which removes the worst split-brain behavior. The remaining design issue is that document membership is still represented across S3 prefixes, KB config, and PGVector rows.

The remaining lifecycle risks are:

- `list_documents()` is PGVector-backed while refresh is S3-backed, so users can observe different truth sources after partial failures.
- Remove/replace behavior is safer, but it still depends on path/source metadata matching rather than a stable document UUID lifecycle.
- Refresh can resurrect S3 files unless delete/refresh semantics are made explicit.
- Duplicate uploaded filenames can still collide unless S3 keys and document identifiers become collision-resistant.

Proposed action: **localized cleanup**. Make S3-backed KBs treat one store as authoritative for document membership. Prefer `kb_documents` plus collision-resistant S3 keys for PGVector-backed KBs, with config acting as settings rather than membership state.

### P1 - Search lacks an end-to-end latency/cost budget

References:

- `framework/knowledge/search_orchestrator.py:64`
- `framework/knowledge/search_orchestrator.py:131`
- `framework/knowledge/search_orchestrator.py:291`
- `framework/knowledge/search_orchestrator.py:397`
- `framework/knowledge/search_orchestrator.py:459`
- `framework/knowledge/knowledge_base.py:1142`
- `framework/knowledge/multi_kb_search.py:187`

Phase 4 added a top-level timeout around `KnowledgeBase.search()` and makes multi-KB search pass its per-KB timeout into the inner KB search call. That closes the most obvious shadow-timeout gap. The remaining issue is cost and stage budgeting: the single-KB request path can still perform query rewriting, HyDE, multi-query generation, pre-embedding all generated queries, concurrent hybrid searches, reranking, and MMR re-embedding without a coherent remaining-budget object shared across stages. With `limit <= 100`, multi-query expansion, reranker expansion, and multi-KB fan-out, one API call can consume substantial LLM/embedding/provider time before the user sees a typed timeout or partial result.

The risk is unbounded tail latency and cost amplification rather than one bad SQL query.

Proposed action: **localized cleanup**. Replace the coarse top-level timeout with a remaining-budget object passed to processors/reranker/MMR, and return typed timeout errors. Cap generated query count from config, cap reranker candidate count independently of user `limit`, and record per-stage durations in `SearchResponse.debug_info`/metrics.

### P2 - Rerank request flag now has the right disable semantics; enable semantics should stay explicit

References:

- `app/endpoints/knowledge_bases/models.py:99`
- `app/endpoints/knowledge_bases/search.py:110`
- `framework/knowledge/search_models.py:96`
- `framework/knowledge/search_orchestrator.py:491`

Original finding: the API accepted `rerank`, but `ResultProcessor.process_results()` reranked whenever `self.kb.reranker` existed, regardless of `request.rerank`. That meant callers could not turn off reranking for latency-sensitive requests against a reranker-enabled KB.

Phase 4 status: `rerank=False` now suppresses configured rerankers. `rerank=True` remains intentionally limited to enabling a KB-configured reranker rather than accepting per-request model overrides.

Proposed action: **localized cleanup**. Define the contract explicitly:

- `rerank=None`: use KB default.
- `rerank=False`: skip reranker even if configured.
- `rerank=True`: use KB-configured reranker only; do not accept per-request model override.

Then gate `self.kb.reranker` on that resolved boolean and test both true/false cases.

### P2 - Metadata filter DSL is safer now, but under-specified and partially foot-gunny

References:

- `app/endpoints/knowledge_bases/models.py:73`
- `app/endpoints/knowledge_bases/models.py:117`
- `framework/knowledge/vectordb/pgvector_db.py:116`
- `framework/knowledge/vectordb/pgvector_db.py:1440`
- `framework/knowledge/vectordb/pgvector_db.py:1480`

Good news: non-empty `filters_sql` is rejected at the API and PGVector guard, `_compile_filters()` validates metadata keys before splicing them into JSON path SQL, and unsupported `$` operators now raise instead of silently becoming equality. This addresses the highest-risk SQL injection and typo surfaces.

Remaining concerns:

- Date filters cast arbitrary JSON text to `date`; malformed stored metadata can make otherwise valid searches fail.
- `metadata_filters` has no Pydantic shape limit. Deeply nested `$and`/`$or` trees or huge arrays can create very large SQL predicates.

Proposed action: **localized cleanup**. Keep the direct PGVector fail-loud behavior, validate supported operator grammar at the API layer too, and use safe date parsing clauses or documented date-only fields.

### P2 - Embedding dimension safety is improved but model-change lifecycle remains operationally sharp

References:

- `framework/knowledge/vectordb/pgvector_db.py:98`
- `framework/knowledge/vectordb/pgvector_db.py:595`
- `framework/knowledge/vectordb/pgvector_db.py:1319`
- `framework/knowledge/embedders/litellm_embedder.py:113`

The current code stores `embedding_dim`, validates mixed-dimension batches, and checks query dimension before semantic search. That is the right direction.

The remaining risk is operational: KB config does not persist the embedder model/dimension used for ingestion. A global `EMBEDDING_MODEL` or `DEFAULT_EMBEDDING_DIMENSION` change can make old KBs fail at query time until re-indexed, and the error tells the caller to reinitialize but there is no first-class migration/reindex flow tied to the config mismatch.

Proposed action: **localized cleanup**. Persist `embedding_model` and `embedding_dim` in KB config/document metadata, expose a "needs reindex" status when current embedder differs from stored rows, and add an admin reindex endpoint/job before changing embedding defaults in production.

### P2 - S3 operations are tenant-scoped but prefix and pagination behavior need hardening

References:

- `framework/services/s3_service.py:100`
- `framework/services/s3_service.py:197`
- `framework/services/s3_service.py:278`
- `framework/knowledge/knowledge_base.py:777`
- `app/endpoints/knowledge_bases/documents.py:78`

Tenant bucket selection is scoped through `get_s3_service(current_user.tenant_name)` or current tenant context, which is good. The reliability gaps are:

- `list_files()` uses a single `list_objects_v2(..., MaxKeys=1000)` call and does not paginate, so `refresh_from_s3()` silently ignores files after the first page.
- S3 deletes are best-effort after PGVector deletion; failed S3 cleanup leaves orphan files that future `refresh_from_s3()` can re-index.
- Key generation uses raw filenames under `knowledge_bases/{kb_id}/{filename}`; duplicate uploads with the same filename overwrite S3 content while PGVector document IDs are also filename-stem based in incremental ingestion.

Proposed action: **localized cleanup**. Paginate S3 listings, make delete/refresh semantics explicit, and move to stable document UUIDs or collision-resistant S3 keys for existing-KB uploads. If S3 deletion fails, mark the document as delete-pending or prevent refresh from resurrecting it.

### P3 - System KB auto-ingestion is idempotent but can leave stale seed content after source changes

References:

- `framework/knowledge/system_kbs.py:219`
- `framework/knowledge/system_kbs.py:240`
- `framework/knowledge/system_kbs.py:259`

System KB bootstrap skips auto-ingestion when any rows already exist for the KB. That keeps startup cheap, but code-defined seed KB source edits will not propagate automatically. Because these are system/default KBs, stale content may be mistaken for current canonical documentation.

Proposed action: **localized cleanup**. Store source file hash for system KB seeds and re-ingest when the hash changes. Keep startup cheap by doing this in a background/bootstrap job if needed.

## Boundary / Structure Review

### KnowledgeBase

Current responsibilities:

- Config normalization and lazy component creation.
- DB persistence (`save_to_database`, load by ID/name).
- Initial build, incremental ingestion, S3 refresh, document upsert/delete.
- Search entrypoint and LLMObs/metrics.
- Registry delegation and stats.

Assessment: **structural sign-off with split recommendation**. Do not remove `KnowledgeBase`; it is a useful domain facade. But it should become thinner. Split ingestion/S3/document lifecycle into a `KnowledgeBaseIngestionService` or mixin, and split persistence into repository helpers. Keep `KnowledgeBase.search()` as the public facade around `SearchOrchestrator`.

### PGVectorDB

Current responsibilities:

- Tenant DSN/pool management.
- Table/bootstrap/index creation.
- Document CRUD and chunk fetching.
- Metadata filter SQL compiler.
- Semantic/keyword/hybrid retrieval backend details.
- Embedding-dimension checks.

Assessment: **structural sign-off with split recommendation**. PGVector as the sole backend is the right simplification. The class itself should be split before more features land:

- `PGVectorSchema` / bootstrap/index management.
- `PGVectorDocumentRepository` / list, add, delete, metadata updates.
- `PGVectorSearchRepository` / semantic and keyword SQL.
- `MetadataFilterCompiler` / isolated unit-tested DSL.

This would also make SQL safety review much easier.

### SearchOrchestrator

Assessment: **structural sign-off**. The orchestrator boundary should exist. Query processing, execution, and result processing are distinct enough to justify this layer. The current implementation is a good extraction from `KnowledgeBase.search()`, but it needs one end-to-end budget and clearer policy resolution for `rerank`, `enable_mmr`, expansion counts, and fallbacks.

### Endpoint Boundaries

Assessment: **mixed**. The endpoint package is split into focused files, which is good for a 20-route KB API. The weak boundary is that endpoints still know too much about `kb.source_paths`, PGVector-only behavior, S3 behavior, and ad hoc file update semantics. Move document membership/update semantics behind a service so API routes call "append documents", "replace documents", "remove document", "refresh document" without deciding whether `source_paths`, S3, or `kb_documents` is authoritative.

## Testing Gaps To Close

- Integration-level replace/remove regression: create KB with two docs, replace with one doc, verify old doc is not searchable and not listed after a DB reload.
- Existing-KB upload job: upload via `POST /{id}/documents`, run/process `kb_ingest`, reload KB from DB, verify document can be listed, refreshed, removed, and not resurrected.
- Metadata filter compiler: SQL injection keys rejected, API-layer unknown operators rejected, nested depth bounded, empty arrays match nothing, invalid stored date values do not 500 valid searches.
- Embedding mismatch: old KB indexed with one dimension, query with different dimension returns typed 4xx/operational error and exposes reindex guidance.
- Latency budget: fake slow rewriter/embedder/reranker and assert top-level search timeout/cancellation behavior.
- S3 pagination: >1000 files under a KB prefix are all refreshed or explicitly paginated.

Phase 4 added focused unit coverage for replace failure rollback, ambiguous basename removal, top-level/multi-KB timeouts, rerank suppression, and direct PGVector unknown operators. The larger knowledge/integration suites remain to be run against real PostgreSQL/PGVector/S3 before deployment.
