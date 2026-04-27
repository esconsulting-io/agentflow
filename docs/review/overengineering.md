# Over-Engineering & Defensive Cruft Review

Date: 2026-04-25

Scope: current tree review for premature abstractions, unused or excessive knobs, import-time magic, impossible-state guards, legacy compatibility paths, and places where deletion would make the production shape clearer. No product code was changed.

## Holistic Assessment

AgentFlow should exist as a backend agent framework: the core shape, FastAPI plus agents plus shared tools plus tenant-scoped KBs, matches the product. The part that needs structural restraint is the framework-within-the-framework layer. Several subsystems now optimize for hypothetical extensibility, customer override paths, per-request tuning, and backward compatibility even though the repo rules explicitly say pre-launch code should not carry legacy fallbacks or speculative abstractions.

The production-readiness question is less "can this support every future extension?" and more "can an operator predict what code runs, which knobs matter, and which data contracts are current?" The current answer is often no: behavior is spread across filesystem scans, decorators, singleton registries, `sys.modules` side effects, duplicate request models, and broad pass-through config objects. Bias should be toward deleting public knobs, collapsing duplicated models, and making imports explicit.

## Prioritized Findings

### P1 - Import-time discovery has become the product architecture

Classification: structural sign-off

The extension system is built around scanning packages and importing arbitrary modules for side effects. This is not just an implementation detail; it is now how tools, prompt blocks, artifacts, result-cache summarizers, and context resolvers become visible.

Evidence:

- Tool loading scans only two package levels and imports modules for decorator side effects in `framework/tools/discovery.py:29-72`.
- Startup invokes deterministic internal capability imports first, then best-effort package scanning in `framework/bootstrap/startup.py:190-219`.
- A package has to manually import deeper modules because "the framework scanner only goes 2 levels deep" in `tools/research/account_research/__init__.py:13-22`.
- Dynamic prompt blocks are imported from file paths and use a `ContextVar` so `@prompt_block` can infer its name from the enclosing folder in `framework/prompts/discovery.py:36-41` and `framework/prompts/discovery.py:138-159`; the decorator then reaches back into discovery state in `framework/prompts/block_registry.py:517-543`.
- Merely importing `framework.prompts.blocks` triggers filesystem discovery and then eagerly imports artifacts for more registration side effects in `framework/prompts/blocks/__init__.py:26-34`.
- Artifact defaults are populated by importing `artifacts/<type>/ARTIFACT.py` into synthetic module names and relying on decorators to mutate `_DEFAULTS` in `framework/artifacts/defaults.py:70-107` and `framework/artifacts/defaults.py:141-213`.
- Tool-result caching is partially static and partially registered from sibling artifact files via side effect in `framework/tools/result_summarizers.py:199-245`.

Why this is over-engineered:

The mechanism tries to remove explicit wiring, but it has produced hidden ordering dependencies, synthetic module names, first-wins collision semantics, scanner-depth footguns, and hard-to-debug startup behavior. The repo is pre-launch, so arbitrary customer extension loading should not be the default architecture unless it is already a committed product surface.

Proposed action:

- Structural sign-off: choose one current extension model. Either make code extensions explicit with a generated/checked manifest, or keep filesystem discovery only for inert content files such as `PROMPT.md` and `SKILL.md`.
- Localized cleanup: replace the two-level `pkgutil` scanner plus manual package imports with an explicit list for system tools, or a recursive scanner with fail-loud validation. Do not keep the current middle ground.
- Localized cleanup: remove name inference through prompt-discovery `ContextVar`; require `@prompt_block(name=...)` for dynamic Python blocks or move dynamic prompt metadata into the folder manifest.
- Localized cleanup: decouple artifact type registration from result-cache registration. A tool cache policy should live with the tool or in one cache manifest, not in an artifact file import side effect.

### P1 - Knowledge-base search exposes implementation experiments as public API

Classification: structural sign-off

The KB search surface has grown into a per-request control panel for retrieval internals. It exposes query rewriting, query expansion, HyDE, surrounding chunk windows, MMR tuning, alpha/RRF scoring, freshness, title vectors, arbitrary field alphas, reranking toggles, deprecated raw SQL fields, and compatibility aliases.

Evidence:

- Public KB search accepts many advanced flags, plus deprecated `filters_sql` and Agno-compatible `vector_weight`, in `app/schemas/knowledge_bases.py:18-108`.
- `SearchParams` repeats the same concerns and still includes `limit` as a deprecated alias and `filters_sql` as a compatibility field in `framework/knowledge/search_models.py:59-107`.
- Agent-scoped KB search defines a second, less strict request model with another copy of the same knobs in `app/endpoints/knowledge_bases_catalog.py:33-63`.
- Multi-KB search passes through the same option set rather than establishing a simpler product contract in `framework/knowledge/multi_kb_search.py:89-116` and `framework/knowledge/multi_kb_search.py:156-179`.
- The orchestrator dynamically builds query pipelines from request flags in `framework/knowledge/search_orchestrator.py:131-180`, then adds pre-embedding, deduplication, and fallback behavior for every query variant in `framework/knowledge/search_orchestrator.py:251-395`.
- Raw SQL filtering is rejected at multiple layers despite being unsupported: endpoint model, `SearchParams`, and `PGVectorDB._sanitize_filters_sql()` in `framework/knowledge/vectordb/pgvector_db.py:116-125`.

Why this is over-engineered:

Most callers should ask a KB a question, optionally filter metadata, and receive ranked documents. The current API makes experimental retrieval tactics part of the public contract and then adds defensive normalization to keep those tactics from hurting each other. The pre-launch rule argues for deleting deprecated aliases and unsupported fields now rather than guarding them forever.

Proposed action:

- Structural sign-off: define a small search contract: `query`, `limit`, `metadata_filters`, and maybe one server-owned `mode` or `quality` preset. Keep HyDE, expansion, MMR, freshness, and field weighting as server-side policy chosen by KB configuration, not per-request public knobs.
- Localized cleanup: delete `filters_sql` and `vector_weight` from request models and `SearchParams`; update producers in one pass.
- Localized cleanup: make agent-scoped search reuse the canonical KB request model or intentionally expose a smaller one. Avoid maintaining two divergent copies.
- Localized cleanup: remove pass-through `**kwargs` style option propagation for KB search and pass a typed, current contract.

### P1 - Agent planning/reflection is a cross-cutting capability framework for four flags

Classification: structural sign-off

Planning and reflection are modeled as generic agent capabilities, DB fields, decorator parameters, API update fields, endpoint routes, runtime tool registration, and deep agent-loop control flow. In the seeded roster, planning is enabled only for `MainAgent`, and reflection is enabled only for Meetings, Emails, and Tasks.

Evidence:

- The actual seeded usage is narrow: `agents/main_agent.py:14` enables planning, while `agents/meetings_agent.py:35`, `agents/emails_agent.py:51`, and `agents/tasks_agent.py:32` enable reflection.
- `AgentConfig` carries capability toggles and reflection attempts for every agent in `framework/models/agent_models.py:87-90`.
- Both `@agent` and `@sub_agent` expose planning/reflection parameters in `framework/decorators/agent.py:32-37` and `framework/decorators/sub_agent.py:39-45`.
- Agent initialization dynamically registers capability tools based on flags in `framework/agents/agent.py:270-290`.
- The main execution loop contains bespoke planning and reflection branches in `framework/agents/agent.py:1262-1323` and `framework/agents/agent.py:1403-1610`.
- Management and shared API models expose these toggles in `app/endpoints/management.py:122-140` and `app/endpoints/shared.py:334-364`.
- `deep_research` has its own optional planning/reflection phases controlled by the same global defaults in `tools/research/deep_research.py:138-163` and fallback-heavy phase handling in `tools/research/deep_research.py:248-258` and `tools/research/deep_research.py:444-466`.

Why this is over-engineered:

The abstraction says "any agent can have any cognitive phase," but the product appears to have a few explicit workflows. Making these flags universally configurable increases state space, streaming complexity, persistence complexity, and test burden. Reflection in particular buffers user-visible deltas, can discard generated content, and mutates conversation history, so exposing it as a generic toggle is expensive.

Proposed action:

- Structural sign-off: decide whether planning/reflection are product-level workflows or framework-level capabilities. If they are product-level, delete generic toggles and wire them directly in the few agents that need them.
- Localized cleanup: remove planning/reflection fields from user-facing agent update models until there is a supported admin workflow and tests for changing them live.
- Localized cleanup: keep `deep_research` planning/reflection separate from agent planning/reflection, or rename its booleans so global agent defaults do not leak into a research tool.

### P2 - Chunking has a strategy zoo, duplicated mapping, and fallback behavior that hides reality

Classification: localized cleanup, with structural sign-off if custom chunking is meant to be a product feature

The chunking subsystem exposes eight strategies and YAML defaults by document type, but several strategies are aliases or fallback paths, and strategy mapping is duplicated.

Evidence:

- `ChunkingStrategy` advertises recursive, character, semantic, markdown, html, code, json, and token modes in `framework/knowledge/chunking.py:87-98`.
- `BaseChunker` inherits from `ABC` but deliberately stays concrete for tests, then raises `NotImplementedError` at runtime in `framework/knowledge/chunking.py:159-174`.
- Semantic chunking logs and falls back to recursive when the library or embedder is missing in `framework/knowledge/chunking.py:412-435` and `framework/knowledge/chunking.py:757-761`.
- `CHARACTER` maps to `RecursiveChunker`, so it is not a distinct implementation in `framework/knowledge/chunking.py:741-749`.
- Strategy string mapping exists in `KnowledgeBase._create_source()` in `framework/knowledge/knowledge_base.py:323-342` and again in `_load_chunking_configs()` in `framework/knowledge/chunking.py:790-801`.
- YAML defaults expose per-document strategies for pdf/docx/markdown/code/html/text/json/csv in `config/chunking_defaults.yaml:4-90`.
- `_load_chunking_configs()` still strips obsolete fields `overlap_strategy` and `use_percentage_overlap` in `framework/knowledge/chunking.py:813-821`.

Why this is over-engineered:

The system presents a large strategy surface, but production behavior is mostly recursive plus a few format-aware splitters. Optional semantic chunking silently degrades to recursive, which means operators can believe they configured a capability that is not actually running.

Proposed action:

- Localized cleanup: delete non-distinct strategies or make them private implementation choices. For example, do not expose `character` if it is recursive.
- Localized cleanup: fail loud for semantic chunking when requested but unavailable, or remove the public option until the dependency and embedder path are guaranteed.
- Localized cleanup: collapse strategy parsing into one function and delete obsolete YAML compatibility normalization.
- Structural sign-off: if custom chunking is not a customer-facing product feature, remove `chunking_strategy` from public creation forms and use server defaults by source type.

### P2 - `Executable` unifies agents and tools through inheritance, then tool code works around it

Classification: structural sign-off

`Executable` is a very large base class for both agents and tools. It owns event sequencing, cancellation, metrics, tracing, LLM observability, error shaping, stream aggregation, and final metric persistence. Tools then override `run()` just to supply metadata and identity defaults before delegating back to the base.

Evidence:

- `Executable.run()` has a broad signature with streaming, verbosity, call hierarchy, metadata, conversation IDs, history, sequence, cancellation, and open-ended `**kwargs` in `framework/models/executable.py:442-458`.
- The base run path starts spans, handles LLMObs, filters nested events, aggregates deltas, deregisters calls, updates counters, emits metrics, and handles failed root-agent persistence in `framework/models/executable.py:552-620` and `framework/models/executable.py:761-927`.
- `_do()` is the only abstract method, and it includes unreachable generator-shape code after `raise NotImplementedError` in `framework/models/executable.py:957-962`.
- `Tool.run()` overrides the base only to build richer `EventMetadata`, inject `user_id`, and call `super().run()` in `framework/tools/tool.py:493-558`.
- Tool direct execution then injects a large hidden framework kwargs set into arbitrary tool functions in `framework/tools/tool.py:739-757`.

Why this is over-engineered:

Agents and tools share event streaming, but they do not share lifecycle semantics equally. The inheritance base has accumulated enough product-specific behavior that every executable inherits agent concerns, tool concerns, observability concerns, and persistence concerns whether or not it needs them. This makes it harder to delete behavior and harder to reason about what a tool call actually receives.

Proposed action:

- Structural sign-off: split lifecycle orchestration into composable helpers: event envelope, cancellation registration, observability span, and result aggregation. Let agents and tools call the helpers they need instead of inheriting one base workflow.
- Localized cleanup: replace hidden `**kwargs` injection with an explicit `ToolRuntimeContext` object for tools that opt in.
- Localized cleanup: remove unreachable generator-shape code after `_do()`'s `raise`.

### P2 - KnowledgeBase still acts as a facade for a separate registry

Classification: localized cleanup

`KnowledgeBase` owns ingestion/search behavior and also exposes classmethod registry wrappers that just delegate to `framework.knowledge.kb_registry`.

Evidence:

- The file labels these methods as "Registry delegation" in `framework/knowledge/knowledge_base.py:1503`.
- `register`, `unregister`, `get_all`, `get_by_name`, `get_by_id`, `clear`, `count`, `is_registered`, `search_all`, `list`, and `get` all import and delegate to `kb_registry` in `framework/knowledge/knowledge_base.py:1505-1562` and `framework/knowledge/knowledge_base.py:1616-1626`.

Why this is over-engineered:

The class now presents two APIs: an instance KB API and a global registry API. That hides ownership and invites callers to reach through the domain object for process-global state.

Proposed action:

- Localized cleanup: delete the facade classmethods and update call sites to use `framework.knowledge.kb_registry` directly.
- Localized cleanup: keep `KnowledgeBase` focused on one loaded KB instance: initialize, ingest, search, list documents.

### P3 - Pre-launch compatibility guards should be deleted, not preserved

Classification: localized cleanup

The repo rules say "No backward compatibility code" and "No speculative abstractions or feature flags." There are still several compatibility paths and future-facing knobs.

Evidence:

- `config/settings.py:52` labels individual constant exports as backward-compatible.
- `config/settings.py:168-176` adds `ADDITIONAL_CONTENT_PATHS` customer extension scanning, which may be a future product but adds startup and collision complexity today.
- `framework/knowledge/search_models.py:62` keeps `limit` as a deprecated alias for `top_k`.
- `app/schemas/knowledge_bases.py:75-88` keeps deprecated `filters_sql` and Agno-compatible `vector_weight`.
- `framework/knowledge/vectordb/pgvector_db.py:103-108` tracks a sticky pre-migration dimension-check bypass, and `framework/knowledge/vectordb/pgvector_db.py:174-176` flattens legacy nested metadata.
- `framework/knowledge/chunking.py:813-821` normalizes old overlap fields from YAML.

Why this is over-engineered:

These paths make sense after launch when external clients or stored data require migration windows. In a pre-launch codebase, they multiply branches and tests while weakening the current contract.

Proposed action:

- Localized cleanup: remove deprecated aliases and legacy data-shape normalization after confirming current migrations and seed data do not produce them.
- Localized cleanup: if `ADDITIONAL_CONTENT_PATHS` is not an active customer requirement, delete it for launch and reintroduce it with an explicit plugin manifest when needed.
- Localized cleanup: keep one migration-era guard only if a production database has not yet run the relevant migration; otherwise delete.

## Deletion-First Action Plan

1. Structural sign-off: make extension loading explicit. This is the highest-leverage simplification because it removes hidden behavior across tools, prompts, artifacts, and cache summarizers.
2. Structural sign-off: shrink KB search to a product contract and move retrieval tactics behind server-side presets.
3. Structural sign-off: decide whether planning/reflection are generic capabilities or hard-coded agent workflows; remove the universal toggle surface if they are not truly generic.
4. Localized cleanup: delete current pre-launch compatibility fields (`filters_sql`, `vector_weight`, `SearchParams.limit`, legacy chunking YAML fields, legacy metadata flattening) in one coordinated pass.
5. Localized cleanup: collapse chunking strategy parsing and fail loud for unavailable semantic chunking.
6. Localized cleanup: remove `KnowledgeBase` registry facade methods and use the registry module directly.

## Notes

No tests were run for this review. The review intentionally did not modify product code. The old top-level `REVIEW.md` and `CHANGELOG-REVIEW.md` are already deleted in the current tree; this report only adds the owned `docs/review/overengineering.md` artifact.
