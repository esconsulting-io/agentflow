# Flow 04: RAG Query With Hybrid Search

## Holistic Read

The flow is mostly shaped around the right primitives: a strict API request model becomes `SearchParams`, `KnowledgeBase.search()` delegates to `SearchOrchestrator`, and PGVector implements the search substrate through `HybridSearchMixin`. The better primitive is the orchestrated `SearchParams -> SearchOrchestrator -> vector_db.search` path, not direct endpoint-specific SQL. That shape is solid for production because query rewriting, expansion, hybrid fusion, MMR, reranking, and result formatting are explicit stages.

The main re-shaping opportunity is to reduce the split between "RAG as pre-chat enrichment" and "RAG as retrieval tool". Public chat does an opportunistic KB search before the LLM and silently drops failures, while the retrieval tool exposes a richer failure envelope. These should share one retrieval service that owns authorization, timeout policy, result packing, and observability.

## Scenario

A tenant user asks MainAgent: "Which onboarding accounts mentioned SOC 2 renewal risk last quarter?", with two realistic KBs selected: uploaded customer-call transcripts and customer success playbooks. Search defaults are hybrid (`config/settings.py:140`) with semantic thresholding, PostgreSQL full-text keyword matching, and MMR enabled.

## Code Path

1. Chat pre-retrieval starts in `app/endpoints/execution.py:583`: `_search_kb()` runs only when `request.knowledge_bases` is present.
2. `_search_kb()` calls `search_knowledge_bases_by_ids()` with `DEFAULT_RETRIEVAL_SEARCH_TYPE`, `DEFAULT_RETRIEVAL_TOP_K`, and optional recent conversation history for query rewrite (`app/endpoints/execution.py:599`).
3. API KB search uses the same core path: `app/endpoints/knowledge_bases/search.py:54` loads one KB, creates `SearchParams`, and calls `kb.search()` at `app/endpoints/knowledge_bases/search.py:113`; multi-KB API search loads KBs with bounded concurrency at `app/endpoints/knowledge_bases/search.py:147`.
4. KB loading is tenant DB-scoped through `get_kb_from_database()` and `KnowledgeBase.load_from_database()` (`app/endpoints/knowledge_bases/helpers.py:87`).
5. `KnowledgeBase.initialize()` creates the embedder and PGVector connection, including the no-source-path S3-backed case (`framework/knowledge/knowledge_base.py:495` and `framework/knowledge/knowledge_base.py:511`).
6. `KnowledgeBase.search()` mutates params with the query, applies KB-level defaults, and calls `SearchOrchestrator.search()` (`framework/knowledge/knowledge_base.py:1142` and `framework/knowledge/knowledge_base.py:1207`).
7. The orchestrator rewrites/expands the query (`framework/knowledge/search_orchestrator.py:60`), embeds and deduplicates query variants (`framework/knowledge/search_orchestrator.py:293`), then runs vector DB searches concurrently with a 30s per-search timeout (`framework/knowledge/search_orchestrator.py:397`).
8. `PGVectorDB.search()` checks embedding dimensions for semantic/hybrid searches then delegates to `HybridSearchMixin.hybrid_search()` (`framework/knowledge/vectordb/pgvector_db.py:1397`).
9. Hybrid search runs semantic and keyword searches in parallel and fuses them with RRF (`framework/knowledge/mixins/hybrid_search.py:181`).
10. Keyword search uses generated `content_tsvector`, OR-converted `plainto_tsquery`, rank normalization, metadata filtering, and KB scoping (`framework/knowledge/vectordb/pgvector_db.py:1109`).
11. Multi-KB fusion uses `search_multiple_kbs()`, per-KB timeout isolation, and cross-KB score fusion (`framework/knowledge/multi_kb_search.py:89` and `framework/knowledge/multi_kb_search.py:266`).

## State / Data Transitions

- Request body is validated by `KBSearchRequest` / `MultiKBSearchRequest`: query trimming, `filters_sql` rejection, alpha/vector-weight normalization, limit bounds (`app/endpoints/knowledge_bases/models.py:18`).
- Runtime chat selection is stored in request context via `set_knowledge_bases()` (`app/endpoints/execution.py:486` and `framework/context/tool_context.py:164`).
- KB metadata rows become `KnowledgeBase` instances, then PGVector is constructed with a tenant-derived DSN; no tenant context raises rather than falling back to a shared database (`framework/knowledge/vectordb/pgvector_db.py:57`).
- Search results become `SearchResult` objects, then final `Document` objects with score/source metadata (`framework/knowledge/search_orchestrator.py:362` and `framework/knowledge/search_orchestrator.py:536`).
- Chat pre-retrieval packs returned KB chunks into the LLM input as enrichment data (`app/endpoints/execution.py:671`).

## Failure Behavior

- Invalid request parameters fail with 422 through Pydantic or `SearchParams` validation (`app/endpoints/knowledge_bases/search.py:114`).
- Missing KBs in single-KB API search return 404; multi-KB API search skips missing KBs but fails if none are valid (`app/endpoints/knowledge_bases/search.py:160`).
- Individual KB failures in multi-KB search are isolated into metadata errors and return empty results for that KB (`framework/knowledge/multi_kb_search.py:219`).
- Chat pre-retrieval treats all KB search errors as non-fatal and proceeds without KB context (`app/endpoints/execution.py:610`).
- Query enhancement pipeline failures degrade to original query (`framework/knowledge/search_orchestrator.py:216`).
- Embedding dimension mismatch becomes a typed vector DB error before SQL execution (`framework/knowledge/vectordb/pgvector_db.py:1415`).

## Issues Found

1. **Chat path silently hides RAG outages.** `_search_kb()` catches every exception and returns `None` (`app/endpoints/execution.py:610`). For an explicit user-selected KB, a full vector outage or embedding mismatch becomes an ordinary no-context answer. That is acceptable for optional ambient recall, but not for "search these KBs" behavior.

2. **Direct API multi-KB search does not enforce agent assignment.** `/knowledge-bases/search` loads requested KB IDs from the tenant database (`app/endpoints/knowledge_bases/search.py:147`) but does not intersect them with the current agent's KB grants. Database-per-tenant prevents cross-tenant leakage, but not over-broad same-tenant access. The retrieval tool has an agent-scoped path (`tools/internal/retrieval.py:47`), so the API and tool surfaces disagree.

3. **Search timeout policy is layered and inconsistent.** `search_multiple_kbs()` applies a YAML timeout per KB (`framework/knowledge/multi_kb_search.py:190`), `SearchExecutor._execute_single_search()` hard-codes 30s per query (`framework/knowledge/search_orchestrator.py:409`), and chat wraps `_search_kb()` in another gather timeout (`app/endpoints/execution.py:636`). Production behavior will be hard to tune because the effective timeout depends on route and feature flags.

4. **Keyword path is FTS, not BM25.** Docs and examples call it BM25 (`app/endpoints/knowledge_bases/search.py:64`), but PGVector uses PostgreSQL `ts_rank_cd` and normalized scores (`framework/knowledge/vectordb/pgvector_db.py:1150`). That is a correctness/documentation issue for result-quality expectations.

## Proposed Fixes

- Create a shared retrieval service used by chat pre-enrichment, the retrieval tool, and KB API routes. Inputs: tenant, optional user/agent, KB allowlist, query, search params, and failure mode (`strict` for explicit KB selection, `best_effort` for ambient enrichment).
- Make explicit `request.knowledge_bases` in chat strict by default: if every selected KB fails, return a typed error or visible warning event instead of silently answering without RAG.
- Add same-tenant agent/resource authorization to direct KB search endpoints, or clearly mark them as admin/user-wide KB search and enforce that authorization boundary.
- Centralize timeout configuration in `SearchParams` or search defaults YAML so API, tool, and chat paths compose one budget.
- Rename user-facing "BM25" language to "PostgreSQL full-text keyword search" unless a real BM25 implementation is introduced.
