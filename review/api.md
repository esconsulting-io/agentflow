# API Surface Triage — Phase 2 Deep Dive

**Scope:** 32 top-level routers + 16 `knowledge_bases/` submodules = ~180 endpoints across ~15,000 LOC under `app/endpoints/`.

*Note: captured from sub-agent analysis under read-only constraints. Complements Phase 1 §3 item 11.*

---

## 1. Router disposition

### KEEP AS-IS (16 routers)
Well-scoped, single purpose, healthy LOC-to-endpoint ratio:
- `batches.py`, `capabilities.py`, `context_blocks.py`, `files.py`, `manifests.py`, `memory.py`, `meetings.py`, `questions.py`, `settings.py`, `vapi_webhook.py`, `artifact_types.py`, `skills.py`, `cancellation.py`, `s3_management.py`, `system.py`, `knowledge_bases_catalog.py`.

### SPLIT (3 routers — highest-leverage change)
Dumping grounds that mix concerns:
- **`execution.py` (1541 LOC, 11 endpoints)** — mixes agent chat, tool run, sub-agent run, context warming, conversation CRUD. Split into:
  - `agent_execution.py` — `/agent/{id}/chat`, `/agent/{id}/tools/{tool_id}/run`, internal eval endpoint.
  - Move conversation management endpoints (`title`, history, delete, merge) into the existing `conversations.py`.
- **`emails.py` (1529 LOC, 5 endpoints)** — 1,400+ LOC of GraphQL query building inside endpoint handlers. Extract to `framework/services/email_service.py`; endpoint file becomes ~200 LOC.
- **`artifacts.py` (1226 LOC, 12 endpoints)** — artifact CRUD + downloads + interactions + task spawning. Move task creation to `tasks.py` (it already exists). Split interactions into `artifact_interactions.py` if the shape genuinely differs.

### MERGE (6 routers — coherent, share infra)
- `approval.py` + `tasks.py` — approvals are almost always task-adjacent; share auth + pagination helpers.
- `conversations.py` + displaced pieces from `execution.py` — already related.
- `completions.py` + `llm.py` — both LLM-adjacent; currently live under different prefixes.
- `subagents.py` + the sub-agent endpoints currently inside `execution.py` — single home for the sub-agent surface.
- `prompts.py` + `context_blocks.py` — content-primitive adjacent.
- `artifact_types.py` + `skills.py` — declarative-content-metadata adjacent.

### RELOCATE (3 routers)
Mis-filed under `endpoints/`:
- **`timeline_builder.py` (813 LOC, 0 endpoints)** — pure utility. Move to `framework/services/timeline_service.py`.
- **`activity.py` (683 LOC, 1 endpoint)** — endpoint is thin; the bulk is utility. Move non-endpoint code to `framework/services/activity_service.py`, leave router file < 100 LOC.
- **Webhook receivers** (`journey_webhook.py`, `vapi_webhook.py`) — put under `app/endpoints/webhooks/` subdirectory so the entrypoint list in `asgi.py` is easier to eyeball.

### DELETE (1 file, 1 endpoint)
- One endpoint in `attachments.py` marked `DEPRECATED: not implemented`. Remove — it returns 200 with a stub today, which is a footgun for API consumers.

## 2. URL prefix standardisation

**Three schemes today:**

| Scheme | Example routers | Count |
|---|---|---|
| `/api/*` | `activity`, `approvals`, `batches`, `completions`, `conversations`, `emails`, `files`, `llm`, `meetings`, `questions`, `s3` | 15 |
| `/agent*` | `execution`, `management`, `prompts`, `capabilities`, `context_blocks`, `subagents` (nested) | 6 |
| Standalone | `artifacts`, `attachments`, `cancel`, `memory`, `settings`, `tasks` | 6 |
| `/internal/*` | `internal_execution_router`, `internal_llm` | 2 |

**Proposal:** `/api/v1/{domain}` for all public endpoints; `/internal/v1/{domain}` for internal.

**Migration path** (to avoid breaking existing clients):
- Add the new `/api/v1/*` routes in parallel. Mount old routes with `deprecated=True` in OpenAPI.
- Have each old route return the same handler as the new route (no handler duplication).
- After one release cycle, return `410 Gone` with a `Link:` header pointing to the new URL.
- After two release cycles, delete.

**If that migration feels too disruptive**, a smaller win: adopt `/api/v1` *prefix-only* for new endpoints and freeze the old scheme in place. Less clean but lower risk.

## 3. `/internal/*` policy

**Current state:** `/internal/evals/{id}/chat` and `/internal/llm/*` exist, both registered in the public app, both appear in `/docs`. Auth requirements unclear from the outside.

**Proposed policy:**
1. All `/internal/*` endpoints require a machine principal (M2M token), not a user token. Enforce via `Depends(require_machine_principal)` uniformly.
2. Exclude `/internal/*` from the public OpenAPI schema (`include_in_schema=False` on the router or via `openapi_extra`).
3. Separate mount point in `asgi.py` so it's visually obvious what's internal.
4. Document in `AGENTS.md` what "internal" means: "accessed only by other services inside the VPC, never by a browser or customer integration."

Specifically for `/internal/evals`: read it once and classify — if it's for eval tooling only, it stays internal. If external engineers will ever hit it, move it under `/api/v1/evals` with admin scope.

## 4. Dead-endpoint candidates

Endpoints to audit against the snc-spa codebase (`/Users/justinswansburg/Syncly/snc-spa`) and internal tools. Top candidates based on shape:
- `/api/llm/cache/clear`, `/api/llm/cache/stats` — admin-only, likely unused.
- `/agent/{id}/prompt-configuration/set` — may be legacy given new prompt_configs table.
- `/artifacts/{id}/schedule-meeting` — business logic endpoint; confirm it's still wired.
- Several `/api/s3/*` utility endpoints — operational tooling, may be unused.
- `/api/questions/*` — single endpoint, low traffic indicator.
- The deprecated `PATCH /attachments/{id}` — delete outright.

**Methodology to confirm:** grep `snc-spa/src` + `tools/` + other internal consumer repos for each route pattern. Zero hits after one release cycle = delete.

## 5. DTO consolidation

Today: response models defined inline per router file. Duplicate concepts (pagination, error, success wrapper) re-rolled everywhere.

**Proposed:**
- New `app/models/api_schemas.py` with base classes:
  - `PaginationParams(BaseModel)` — `page`, `page_size`, `cursor`.
  - `PaginationEnvelope[T]` — generic wrapper with `items`, `total`, `has_more`.
  - `ErrorResponse(BaseModel)` — `detail`, `code`, `trace_id`.
  - `SuccessResponse(BaseModel)` — `success: bool`, `message`.
- Router files import and parametrise instead of re-defining.
- Domain-specific DTOs stay in per-router files or a `app/endpoints/<domain>/models.py` — do not centralise everything.

## 6. OpenAPI cleanup

- Inconsistent tag casing/hyphenation. Standardise to lowercase-hyphenated for multi-word (`knowledge-bases`, not `knowledgeBases`).
- Add tag descriptions at the FastAPI level so `/docs` sidebar explains what each domain does.
- Exclude `/internal/*` from the public schema.
- Mark deprecated endpoints with `deprecated=True` explicitly.
- Single `servers` entry today (`http://localhost:8000`). Add prod + staging so generated clients pick them up.

## 7. Auth audit on the surface

Quick inventory — most routers correctly use `Depends(get_current_user)` or `Depends(get_current_principal)`. The exceptions to check:

| Router | Auth? | Correct? |
|---|---|---|
| `journey_webhook.py` | None visible | Verify signature/HMAC verification exists in the handler body; if not, this is a leak. |
| `vapi_webhook.py` | None visible | Same — must verify webhook signature. |
| `manifests.py` | Depends present but only on some endpoints | Audit — manifests shouldn't leak tenant config. |
| `system.py` (`/health`, `/ready`) | None | Correct — liveness/readiness probes must be unauthenticated. |
| `questions.py` | Auth on the one endpoint | OK. |

**Action:** specifically verify webhook signature validation in the two webhook receivers before the external deployment. A webhook receiver with no signature check is a trivial input-forgery surface.

## 8. Top-5 API surface changes, ranked

| Rank | Change | Effort | Impact |
|---|---|---|---|
| 1 | Verify webhook-signature validation on `journey_webhook` and `vapi_webhook` | S | Trivial forgery risk today if missing. |
| 2 | Split `execution.py` into agent_execution + conversation (push to existing `conversations.py`) | M | Biggest legibility win; the 1,500-LOC dumping ground is the single worst cohesion problem in the codebase. |
| 3 | Relocate `timeline_builder.py` and `activity.py` utility code out of `endpoints/` | S | Pure hygiene; endpoints/ should only contain routers. |
| 4 | Introduce `/api/v1/*` prefix policy for new endpoints (don't migrate existing on day 1) | S | Sets the pattern cheaply; migration happens when we're already in the area. |
| 5 | Remove the deprecated `PATCH /attachments/{id}` endpoint | S | API footgun. |

Defer: URL-prefix mass migration (Tier 2 refactor, not prod-blocker), DTO consolidation (aesthetic), OpenAPI tag cleanup (aesthetic).

## 9. Biggest surprise

**`execution.py` is doing five different things** under one router module: chat, tool invocation, sub-agent invocation, conversation CRUD, and internal eval endpoints. The 1,541 LOC total is actually *fine* once you see it's five routers wearing one trench coat — but the trench coat is the problem. Splitting it into clearly-named sibling files would make the next new engineer's first hour in this repo dramatically easier.
