# Duplication & Redundancy Review

Current-tree review for AgentFlow production readiness. Scope was read-only except this file; top-level
`REVIEW.md` and `CHANGELOG-REVIEW.md` were requested for deletion but were already absent.

## Findings

### P1 - Tool discovery has three overlapping paths and still needs manual imports

Classification: structural sign-off.

The runtime scanner in `framework/tools/discovery.py` only imports the top-level package and one nested level
(`framework/tools/discovery.py:42`, `framework/tools/discovery.py:64`). Deeper tool packages then compensate with
side-effect imports: `tools/research/__init__.py:9` imports `activity_timeline`, and
`tools/research/account_research/__init__.py:13` imports five sibling tool modules plus a source module. Meanwhile
`scripts/seed_system_tools.py:59` implements a separate recursive scanner and importer instead of using the runtime
scanner, and startup uses the runtime scanner at `framework/bootstrap/startup.py:195`.

Holistic read: this is not a useful abstraction boundary. It is a partial scanner, a recursive scanner, and manual
package-level patching all trying to guarantee the same decorator side effects. The manual imports are especially
fragile because a new third-level package will silently miss registration unless someone remembers to edit
`__init__.py`.

Proposed action: make `framework.tools.discovery.import_tool_modules()` the only recursive discovery primitive, use it
from `scripts/seed_system_tools.py`, and delete the package-level "ensure discovered" imports. Keep
`import_internal_capability_modules()` only if deterministic preloading is still required for startup order; otherwise
fold those modules into the same discovery result with explicit ordering.

### P1 - KB search request mapping and response shaping are duplicated across API, tool, and framework paths

Classification: structural sign-off.

Three call paths construct near-identical `SearchParams`/argument sets: single-KB API search builds `SearchParams`
inline at `app/endpoints/knowledge_bases/search.py:91`; multi-KB API search forwards the same fields one by one at
`app/endpoints/knowledge_bases/search.py:178`; agent-scoped KB search repeats the same construction at
`app/endpoints/knowledge_bases_catalog.py:144`; the shared multi-KB utility builds another copy at
`framework/knowledge/multi_kb_search.py:157`; and the retrieval tool forwards almost the same kwargs at
`tools/internal/retrieval.py:177`.

The response layer has also drifted: single-KB API search uses `search_documents_payload()` at
`app/endpoints/knowledge_bases/search.py:122`, multi-KB search manually converts `results -> documents` at
`app/endpoints/knowledge_bases/search.py:211`, and the framework utility has its own formatter at
`framework/knowledge/multi_kb_search.py:263`.

Holistic read: the code says `search_multiple_kbs()` is canonical, but single-KB search and agent-scoped search still
bypass it, and `framework/knowledge/multi_kb_search.py:57` imports an endpoint helper to load KBs. That reverse
dependency is a strong smell that the primitive is in the wrong layer.

Proposed action: delete the bespoke single-KB and agent-scoped `SearchParams` construction. Keep one framework/service
function that accepts already-authorized KB objects plus a normalized search request and returns one canonical result
shape. Move KB loading out of `framework/knowledge/multi_kb_search.py` or delete `search_knowledge_bases_by_ids()` if
callers can load KBs before invoking search. Then make API endpoints only do auth/loading/status-code translation.

### P2 - Agent content assignment endpoints repeat the same CRUD contract for skills, artifacts, and KBs

Classification: localized cleanup.

The database layer already recognized that agent-resource assignment is one primitive:
`framework/database/postgresql.py:1723` describes skills, artifacts, and KBs as the same junction shape, and
`assign_*`, `unassign_*`, and `get_*` are thin wrappers around `_assign_resource`, `_unassign_resource`, and
`_get_resource_ids` at `framework/database/postgresql.py:1731`.

The endpoint layer repeats the same list/attach/detach structure three times:
skills at `app/endpoints/skills.py:149`, `app/endpoints/skills.py:159`, `app/endpoints/skills.py:178`; artifacts at
`app/endpoints/artifact_types.py:204`, `app/endpoints/artifact_types.py:214`, `app/endpoints/artifact_types.py:233`;
and KBs at `app/endpoints/knowledge_bases_catalog.py:69`, `app/endpoints/knowledge_bases_catalog.py:79`,
`app/endpoints/knowledge_bases_catalog.py:98`.

Holistic read: the three resources should still exist, but the endpoint code should not encode the membership workflow
three times. This is a good localized consolidation candidate because the DB primitive already exists.

Proposed action: keep the public routes, but route each through one small endpoint helper/service for
`list/attach/detach agent resource`, parameterized by resource name, existence check, list callback, assign callback,
unassign callback, and cache invalidation. Avoid inventing a broad registry unless more resource types appear.

### P2 - Prompt configuration has duplicated agent and sub-agent routes

Classification: localized cleanup.

`app/endpoints/prompts.py` implements agent prompt blocks/config at `app/endpoints/prompts.py:177`,
`app/endpoints/prompts.py:191`, `app/endpoints/prompts.py:202`, and `app/endpoints/prompts.py:224`, then repeats the
same operations for sub-agents at `app/endpoints/prompts.py:428`, `app/endpoints/prompts.py:459`,
`app/endpoints/prompts.py:476`, and `app/endpoints/prompts.py:508`. The duplicated routes differ mainly in resolving
`agent` versus `require_sub_agent(...)` and in which id is used for the config key.

Holistic read: both route families should exist for API ergonomics, but the behavioral core should be one path. The
current shape invites divergence in defaults, validation, and reset behavior.

Proposed action: extract only the target resolution and shared load/save/reset/list behavior into local helpers inside
`prompts.py`. Keep the route declarations explicit; delete duplicated bodies.

### P2 - `/llm/chat`, `/llm/recommend`, and `/llm/autocomplete` duplicate LLM service response handling

Classification: structural sign-off.

`app/endpoints/llm.py` is a direct LLM facade that repeats framework-level concerns: default model/temperature/token
selection at `app/endpoints/llm.py:155`, non-stream result extraction at `app/endpoints/llm.py:190`, SSE event wrapping
at `app/endpoints/llm.py:265`, recommendation schema/result parsing at `app/endpoints/llm.py:399`, and autocomplete
result extraction at `app/endpoints/llm.py:514`. The underlying service already centralizes provider calls, tenant
budget checks, normalization, prompt caching, usage/cost tracking, and streaming setup in
`framework/llm/litellm_service.py:1496`.

Holistic read: direct LLM endpoints may be justified for internal clients, but they are currently a second mini-agent
runtime: they build messages, parse provider objects/dicts, generate events, and expose defaults independently of the
agent execution path.

Proposed action: decide whether customer-facing direct LLM routes should exist. If not, delete them and keep only the
internal machine route needed for API-key resolution. If they must stay, move result extraction and stream-to-Event
normalization behind one framework helper used by both this endpoint and agent execution.

### P3 - Content discovery shares helpers but still has three bespoke walkers and parallel tests

Classification: structural sign-off.

Prompts, skills, and artifacts now share low-level helpers for frontmatter, folder prefixes, agent normalization, and
customer roots (`framework/content_frontmatter.py:22`, `framework/content_layout.py:15`,
`framework/content_layout.py:29`, `framework/content_paths.py:24`). But each content type still owns a separate walker:
prompts at `framework/prompts/discovery.py:65`, skills at `framework/skills/defaults.py:54`, and artifacts at
`framework/artifacts/defaults.py:109`.

Some divergence is real: prompts support static/dynamic files, artifacts import `ARTIFACT.py` side effects, and skills
copy support files. The redundant part is the root union, underscore skipping, collision/shadow behavior, missing-root
handling, and folder-name canonicalization. Tests mirror that redundancy: prompt discovery covers prefix stripping and
underscore skipping at `tests/unit/framework/test_prompt_discovery.py:44` and
`tests/unit/framework/test_prompt_discovery.py:77`; skills cover the same at
`tests/unit/framework/test_skill_discovery.py:60` and `tests/unit/framework/test_skill_discovery.py:81`; artifacts cover
underscore/missing-root/customer shadow handling at `tests/unit/framework/test_artifact_discovery.py:415`,
`tests/unit/framework/test_artifact_discovery.py:537`, and `tests/unit/framework/test_artifact_discovery.py:552`.

Holistic read: do not collapse prompts, skills, and artifacts into one generic content system. Do delete duplicated
walker mechanics where they are already identical.

Proposed action: introduce one small filesystem-walk helper that yields candidate folders for a content kind and
handles root union/shadow/skips; keep per-kind loaders separate. Then reduce tests to one shared-layout test set plus
per-kind tests for genuinely distinct behavior.

### P3 - Activity timeline artifacts are three wrappers around one payload shape

Classification: localized cleanup.

The activity timeline artifacts already share the summarizer body in
`artifacts/_activity_timeline_shared.py:20`, but the artifact declarations are still three nearly identical wrappers:
account at `artifacts/account_activity_timeline/ARTIFACT.py:8`, contact at
`artifacts/contact_activity_timeline/ARTIFACT.py:8`, and opportunity at
`artifacts/opportunity_activity_timeline/ARTIFACT.py:8`. The tests intentionally pin all three wrappers at
`tests/unit/framework/test_activity_timeline_artifact_summarizers.py:79` and
`tests/unit/framework/test_activity_timeline_artifact_summarizers.py:92`.

Holistic read: separate artifact type names may be useful for UI copy and LLM XML tags, but the implementation is now
a metadata matrix. The current wrappers are not harmful, but they are friction every time the timeline contract changes.

Proposed action: either sign off on three user-facing artifact types and keep the shared summarizer, or collapse to one
`activity_timeline` artifact with `scope` metadata and delete the three wrapper types/tests. Prefer deletion if the UI
does not need three distinct type names.

## Structural Sign-Offs

- Static and dynamic prompt registration should both remain. `PROMPT.md` and `PROMPT.py` are different authoring modes,
  not redundant behavior; the duplication to remove is only filesystem traversal mechanics.
- `@artifact(...)` plus `register_cached_tool(...)` in the same `ARTIFACT.py` should remain unless tool-result caching
  is redesigned. It is a deliberate pairing of artifact teaching prompt and cached result summarizer, not two
  independent registration paths.
- The database-level `assign_skill` / `assign_artifact` / `assign_knowledge_base` wrappers are acceptable public
  interface names over a single private primitive. The higher-value cleanup is endpoint duplication, not deleting those
  wrappers.

## Suggested Order

1. Consolidate tool discovery first. It removes manual imports and one whole script scanner with low product risk.
2. Consolidate KB search next. It has the broadest behavioral risk today because API, execution preview, prompt preview,
   and agent retrieval can drift.
3. Clean up endpoint repetition for content assignments and prompt config.
4. Revisit content discovery and activity timeline artifacts only after the production-facing contracts are stable.
