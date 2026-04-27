# Caching & Latency Audit

Date: April 25, 2026
Scope: current-tree review of cache ownership, tenant scoping, TTL/invalidation, metrics, stale-risk, and latency hot paths.

No product code was changed. This file intentionally replaces the prior report from scratch.

## Executive View

AgentFlow has useful cache primitives, but ownership is split across too many layers: `SharedCache`, raw in-process dict/LRU caches, Redis locks/counters, DB-backed result refs, LiteLLM's internal cache, provider prompt caches, and per-feature memoization. Most cache keys are tenant-scoped, but the scoping is inconsistent: some are explicit (`{tenant}:{user}`), some rely on database-per-tenant, and some are process/object-local with no tenant component.

The production-readiness question is less "add more cache" and more "make cache ownership coherent." I would sign off on DB-backed result refs, request de-dup locks, budget counters, and provider prompt caching as distinct primitives. I would not sign off on the current mixture of local-first `SharedCache`, process-local prompt invalidation, per-embedder query caches, and ad hoc module dicts without either centralizing them or explicitly declaring them as best-effort, stale-for-TTL caches.

## Prioritized Findings

### P1 — Prompt block invalidation is process-local, so catalog changes can be stale cross-worker for up to 1 hour

`PromptBlockRegistry` explicitly stores cached dynamic block output in a process-local dict and recommends load-balancer stickiness for cross-worker warmth (`framework/prompts/block_registry.py:77`). Cache keys are tenant/user/agent/block scoped (`framework/prompts/block_registry.py:270`), and tenant invalidation exists (`framework/prompts/block_registry.py:205`, `framework/prompts/block_registry.py:425`), but invalidation only clears the current worker's memory. Admin endpoints call this local invalidation after KB, skill, and artifact mutations (`app/endpoints/knowledge_bases_catalog.py:94`, `app/endpoints/skills.py:110`, `app/endpoints/artifact_types.py:37`).

Stale-risk: a user routed to worker B can continue seeing old `<available_knowledge_bases>`, `<available_skills>`, or `<available_artifacts>` content after worker A handled the mutation. TTLs vary from default 300s to 3600s (`framework/prompts/block_registry.py:93`, `prompts/crm_field_mappings/PROMPT.py:18`).

Proposed action: structural sign-off. Either keep this as an explicit "process-local, stale-for-TTL" primitive and lower/catalog TTLs accordingly, or move dynamic prompt block caching behind a shared invalidation/version scheme. A simple version key per `{tenant, catalog}` in Redis would preserve local hot reads while making mutation visibility deterministic.

### P1 — `SharedCache` says writes propagate through Redis, but local-first reads can serve stale mutable data until TTL

`SharedCache.get()` checks the in-process LRU before Redis (`framework/utils/shared_cache.py:154`). The consistency note accepts cross-worker TTL staleness (`framework/utils/shared_cache.py:166`). That is fine for snapshots, but callers describe write-through as making updates visible on the next read. For example, settings writes update Redis and local cache (`framework/services/settings_service.py:144`), while reads use key `{tenant}:{user_id}` (`framework/services/settings_service.py:95`). Worker B can still return its local stale settings for 300s (`framework/services/settings_service.py:24`). The same stale overlay applies to user profile data cached for 120s (`framework/execution/request_preparation.py:12`, `framework/execution/request_preparation.py:61`).

Stale-risk: settings and prompt personalization can lag after an explicit user update even though the write path appears synchronous.

Proposed action: structural sign-off. Split `SharedCache` into named policies: `local_overlay_ok` for history/profile-like data, and `redis_authoritative` or `versioned_local` for mutable settings/catalog data. Localized cleanup would also update misleading comments in settings/user-profile code if stale-for-TTL is accepted.

### P1 — Single-KB search endpoint has no outer timeout, and multi-KB init is outside the per-KB timeout

The single-KB API initializes the KB and calls `kb.search()` without wrapping the whole operation in a timeout (`app/endpoints/knowledge_bases/search.py:71`, `app/endpoints/knowledge_bases/search.py:113`). Inside search, vector DB calls have a 30s timeout (`framework/knowledge/search_orchestrator.py:397`), reranking has a timeout (`framework/knowledge/search_orchestrator.py:491`), and query processors timeout their LLM calls (`framework/knowledge/query_processors/multi_query.py:105`, `framework/knowledge/query_processors/hyde.py:107`), but the request as a whole can still stack multiple processor, embedding, DB, rerank, and serialization waits.

Multi-KB search is better, but `kb.initialize()` runs before `asyncio.wait_for(kb.search(...))` (`framework/knowledge/multi_kb_search.py:192`), so slow initialization is not covered by the per-KB timeout. The retrieval tool wraps the whole multi-KB path through `timeout_manager` (`tools/internal/retrieval.py:177`), but the HTTP endpoint does not (`app/endpoints/knowledge_bases/search.py:177`).

Proposed action: localized cleanup. Add an endpoint-level timeout around single-KB search and include initialization in the multi-KB per-KB timeout. Prefer one configured search budget from `config/search_defaults.yaml:53` rather than mixing 30s vector timeout, 120s per-KB timeout, and endpoint-level unbounded waits.

### P2 — Embedder query cache is not tenant-scoped and can bypass BYOK resolution on cache hits

`LiteLLMEmbedder` keeps an instance-level LRU keyed only by raw query string (`framework/knowledge/embedders/litellm_embedder.py:72`, `framework/knowledge/embedders/litellm_embedder.py:248`). The provider call resolves tenant API keys only after a cache miss (`framework/knowledge/embedders/litellm_embedder.py:272`). If a cache hit occurs, no BYOK lookup happens.

This is likely harmless for deterministic embeddings when each tenant has its own KB/embedder instance, but the key schema itself does not prove tenant isolation. It also means a BYOK tenant can receive a cached embedding without exercising the tenant-key path. Budget check still runs before the cache lookup (`framework/knowledge/embedders/litellm_embedder.py:243`), but spend attribution is naturally skipped because no provider call occurs.

Proposed action: structural sign-off. Decide whether query embeddings are a global deterministic cache or tenant/provider-owned cache. If tenant-owned, key by `{tenant}:{model}:{dimensions}:{query_hash}` and consider moving to `SharedCache`/LiteLLM exact-match embedding cache instead of keeping this separate layer. If global, document that cached embeddings are not BYOK provider calls and expose hit-rate/bypass semantics clearly.

### P2 — Redis/cache clients and namespaces are fragmented

There are at least four Redis-facing paths: `SharedCache` creates one client per cache instance (`framework/utils/shared_cache.py:131`), request de-dup uses `redis_pool` (`framework/utils/request_dedup.py:70`, `framework/utils/redis_pool.py:21`), budget enforcement creates its own Redis client (`framework/llm/litellm_service.py:266`), and LiteLLM configures an internal Redis cache for embeddings/reranks (`framework/llm/litellm_service.py:1203`). Key prefixes also differ: `agentflow_cache:*` (`framework/utils/shared_cache.py:123`), `agentflow_request_lock:*` (`framework/utils/request_dedup.py:64`), and `budget:*` (`framework/llm/litellm_service.py:283`).

Risk: connection lifecycle, key namespace, environment partitioning, and failure behavior are harder to reason about than necessary. This also makes it harder to answer "what data is in Redis for tenant X?" during incidents.

Proposed action: structural sign-off. Keep separate logical primitives, but centralize Redis client creation and namespace policy. At minimum, route `SharedCache` and budget enforcement through `framework/utils/redis_pool.py`, and standardize prefixes as `agentflow:{env}:{primitive}:{tenant?}:...`.

### P2 — Tool result cache is useful, but has no cache metrics and relies on context scoping by convention

Large tool results are stored in tenant DB table `cached_results` with `id`, `conversation_id`, JSONB payload, `items_key`, and `expires_at` (`framework/tools/result_cache.py:22`). Writes create `cr_<uuid12>` IDs and optional expiry (`framework/tools/result_cache.py:42`). Reads require both `conversation_id` and `cache_id` (`framework/tools/result_cache.py:67`), and expired rows are cleaned hourly across tenants (`app/lifespan.py:287`). Tool registrations define TTLs: 10m realtime, 30m CRM, 1h comms, 24h metadata (`framework/tools/result_summarizers.py:20`).

Tenant scoping is acceptable under database-per-tenant architecture, not because the row itself carries `tenant_id`. That should be treated as a deliberate DB-per-tenant invariant. Metrics are missing for store/hit/miss/expired paths, so stale-risk and cache usefulness are not observable.

Proposed action: localized cleanup. Add `result_cache` metrics tagged by operation/outcome/tool TTL class, and document that tenant isolation is by tenant DB plus conversation scope. Do not add Redis here; durable DB refs are the right primitive for stream/artifact expansion.

### P3 — Ad hoc in-process caches should be bounded or deleted

Several small caches are tenant-scoped but process-lifetime and unbounded or under-instrumented:

- Field ID lookup: `_field_id_cache` keyed by `(tenant_id, field_name)` with no TTL/max and no invalidation (`tools/internal/field_writer.py:33`).
- KB registry: tenant-keyed process registry, no TTL, manually cleared (`framework/knowledge/kb_registry.py:30`, `framework/knowledge/kb_registry.py:146`). This may be correct because it owns live KB instances, but it should remain a registry, not drift into value caching.
- Artifact type caches are bounded by tenant count and invalidated with middleware regex caches (`framework/streaming/artifact_parsers.py:43`, `framework/streaming/artifact_parsers.py:97`), which is acceptable.
- LiteLLM tool conversion caches are bounded to 32 entries (`framework/llm/litellm_service.py:769`, `framework/llm/litellm_service.py:857`), acceptable as pure CPU memoization.

Proposed action: localized cleanup. Add a tiny bounded TTL helper for module-local caches or delete one-off caches with weak value. Start with `_field_id_cache`: include object type in the key, cap size, and set a TTL so field deletes/renames do not persist until process restart.

## Cache Inventory

| Cache | Location | Storage | Key Schema | TTL | Tenant Scope | Invalidation | Metrics |
|---|---|---|---|---|---|---|---|
| `SharedCache` primitive | `framework/utils/shared_cache.py:82` | Redis plus local TTL/LRU | `agentflow_cache:{namespace?}:{cache_name}:{key}` | caller-defined | caller-defined | per-key delete only | `shared_cache` |
| User settings | `framework/services/settings_service.py:27` | `SharedCache` | `{tenant}:{user_id}` | 300s | explicit | write-through on update/reset | shared cache metrics + debug logs |
| User profile | `framework/execution/request_preparation.py:24` | `SharedCache` | `{tenant}:{user_id}` or `user_id` fallback | 120s | explicit when tenant exists | TTL only | shared cache metrics |
| Conversation history | `framework/agents/history_rebuilder.py:58` | `SharedCache` | `{tenant}:{conversation_id}` | 1800s | explicit | append/delta refresh; TTL | shared cache metrics |
| Prompt blocks | `framework/prompts/block_registry.py:97` | process dict | `{tenant}:{user}:{agent}:{block}:{scope?}` | 300s default, max 3600s | explicit | process-local user/tenant invalidation | `prompt_block_cache` |
| Agent registry | `framework/agents/database_registry.py:49` | process `OrderedDict` | tenant -> agent_id/name | 300s | explicit tenant partition | endpoint invalidation/global clear | stats endpoint only |
| KB registry | `framework/knowledge/kb_registry.py:30` | process dict | tenant -> KB id/name | process lifetime | explicit tenant partition | unregister/clear | `kb_registry_cache` |
| Tool result refs | `framework/tools/result_cache.py:39` | tenant DB JSONB | `conversation_id + cr_*` | per tool: 10m/30m/1h/24h | tenant DB + conversation | hourly expired cleanup | none |
| Artifact type/tag regex | `framework/streaming/artifact_parsers.py:43` | process LRU | tenant | process lifetime/LRU | explicit | artifact CRUD invalidation | none |
| Artifact stream cache-ref memo | `framework/streaming/artifact_middleware.py:297` | per-stream dict | `(tag_name, cache_id)` | stream lifetime | conversation scoped | stream end | none |
| Request de-dup lock | `framework/utils/request_dedup.py:136` | Redis SET NX PX + local fallback | `{tenant}:{conversation}:{message}` | 30s default | explicit | release or TTL | `request_dedup` |
| Budget counter | `framework/llm/litellm_service.py:259` | Redis or process dict | `budget:{tenant}:{YYYY-MM}` | 32 days in Redis | explicit tenant | month rollover/TTL | not cache-specific |
| BYOK status/key | `framework/services/tenant_llm_service.py:53` | process LRU | tenant, `(tenant, provider)` | 60s status, 30s key | explicit | save/delete invalidation | `tenant_llm.cache` |
| Tenant config budget | `framework/services/tenant_config_service.py:42` | process dict | tenant | 60s | explicit | write invalidation | none |
| AWS platform secrets | `framework/services/secrets_manager.py:39` | process dict | provider | 1h positive, 60s negative | platform-global | manual invalidate | none |
| Auth0 user cache | `app/middleware/auth0_middleware.py:511` | DynamoDB | Auth0 user id | 30m | user record contains tenant | TTL by `lastUpdated` | logs only |
| Embedder query cache | `framework/knowledge/embedders/litellm_embedder.py:72` | per-instance LRU | query string | LRU only, 2048 | implicit object ownership only | eviction only | `embedder.query_cache` |
| LiteLLM exact request cache | `framework/llm/litellm_service.py:1203` | LiteLLM Redis/local | full request hash | LiteLLM-managed | request includes params | LiteLLM-managed | LiteLLM/logs |
| Anthropic provider prompt cache | `framework/llm/litellm_service.py:731` | provider-side | provider content hash | 1h default, 5m opt-out | provider/account scoped | provider TTL | `anthropic_prompt_cache` |
| Tool conversion memo | `framework/llm/litellm_service.py:769` | process dict | `id(tools)` | 32 entries | not tenant data | FIFO | none |
| Field ID lookup | `tools/internal/field_writer.py:33` | process dict | `(tenant, field_name)` | none | explicit | none | none |

## Tenant-Scoping Assessment

Confirmed tenant-scoped by explicit key: user settings, user profile when tenant is present, conversation history, prompt blocks, agent registry, KB registry, request de-dup, budget counter, BYOK caches, tenant config, field ID lookup.

Confirmed tenant-scoped by tenant database invariant: tool result refs in `cached_results`.

Not explicitly tenant-scoped: embedder query cache, LiteLLM exact request cache, provider prompt caches, tool conversion memo, AWS platform secrets. Some of these are acceptable because they are deterministic CPU/provider primitives rather than tenant data; embedder query cache needs a product decision because it sits on a tenant-aware BYOK path.

## Hot Paths And Missing Cache Opportunities

Do not add broad new caching before simplifying ownership. The highest-value latency fixes are bounded execution and consolidation, not more layers.

1. Single-KB search should get an endpoint-level timeout. This is the clearest unbounded user-visible path.
2. Query embedding should use one cache owner. Today there is both LiteLLM exact-match embedding cache and `LiteLLMEmbedder._query_cache`. Prefer one.
3. Prompt catalog blocks are already cached, but cross-worker invalidation is weak. Add versioned invalidation rather than another catalog cache.
4. Agent list/search endpoints still go to DB; caching them could help, but the agent registry already caches by ID/name. Defer until mutation invalidation is centralized.
5. Auth0/DynamoDB user cache and AWS secrets cache are service-specific and reasonable as-is, but should emit basic hit/miss metrics if they are on production auth/LLM hot paths.

## Proposed Work Plan

Localized cleanup:

- Add endpoint-level KB search timeout and include KB initialization inside multi-KB timeout.
- Add `result_cache` hit/miss/store/expired metrics.
- Bound `_field_id_cache` with TTL and include `objectType` in the key.
- Route budget Redis through `redis_pool` and standardize Redis key prefixes.
- Fix comments that imply `SharedCache` write-through gives immediate cross-worker visibility.

Structural sign-off:

- Define cache classes by consistency policy: durable refs, distributed locks/counters, shared stale-for-TTL values, process-local memoization, provider caches.
- Decide whether prompt block cache remains process-local with explicit stale-for-TTL semantics or gets Redis/versioned invalidation.
- Decide whether embedder query caching is tenant-owned, global deterministic, or removed in favor of LiteLLM's exact request cache.
- Establish one Redis namespace/client policy for all first-party Redis users.

## Verification

Read-only audit only. I did not run test suites or mutate product code.
