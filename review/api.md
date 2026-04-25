# API Surface & Endpoint Architecture Audit

Fresh assessment of the current tree. Scope covered `AGENTS.md`, `.cursor/rules/03-api-and-streaming.mdc`, `app/asgi.py`, and `app/endpoints/**/*.py`. No product code changed.

## Executive Summary

The top-level routing contract is much healthier than the old report implied: `app/asgi.py` now mounts customer-facing routers once under `/api/v1`, with explicit exceptions for `/internal/*`, Vapi fixed paths, and root health probes (`app/asgi.py:260-314`). That shape should receive structural sign-off once the blocking items below are fixed.

The remaining production-readiness risks are not prefix churn. They are ownership and boundary leaks:

1. `GET /api/v1/batches/{batch_id}` and `/output` allow any authenticated tenant user to read another user's batch status/results if they know or obtain the UUID.
2. `/api/v1/llm/chat` streams use the shared SSE response helper without acquiring an SSE slot first, which can inflate the semaphore and defeat streaming capacity limits.
3. Public, internal, webhook, and admin surfaces are enforced route-by-route, not declared as policy at router boundaries.
4. Endpoint modules still own too much domain logic and duplicate DTOs, especially KB search, LLM/completions, email drafting, and activity/artifact behavior.

## Route Map

Customer-facing routers are mounted in `_V1_ROUTERS` and get `/api/v1` prepended (`app/asgi.py:262-297`). Effective families:

- Agent surfaces: `/api/v1/agent/*`, `/api/v1/agent/{id}/subagents/*`, `/api/v1/agents`, `/api/v1/agents/stats`, `/api/v1/agents/{name}/manifest`, `/api/v1/agents/{id}/knowledge-bases/*`.
- Domain/service surfaces: `/api/v1/activity`, `/api/v1/approvals`, `/api/v1/artifacts`, `/api/v1/artifact-types`, `/api/v1/attachments`, `/api/v1/batches`, `/api/v1/cancel`, `/api/v1/completions`, `/api/v1/conversations`, `/api/v1/emails`, `/api/v1/files`, `/api/v1/knowledge-bases`, `/api/v1/knowledge`, `/api/v1/llm`, `/api/v1/meetings`, `/api/v1/memory`, `/api/v1/questions`, `/api/v1/s3`, `/api/v1/settings`, `/api/v1/skills`, `/api/v1/tasks`.
- Admin surfaces currently under customer prefix: `/api/v1/admin/budget`, `/api/v1/admin/usage`.
- Machine/fixed-path exceptions mounted outside `/api/v1`: `/internal/evals`, `/internal/llm`, `/internal/journey`, `/api/vapi/webhook`, `/api/calls/*` (`app/asgi.py:300-305`).
- Infra probes: `/`, `/health`, `/ready`.

Most customer endpoints require `get_current_user` or `get_current_principal`. Intentional public-ish exceptions exist for KB list/get with `get_optional_user` and settings defaults. These should be documented as public API, not left as incidental dependency choices.

## Prioritized Findings

### P0 - Batch status/output is authenticated but not user-owned

`app/endpoints/batches.py:38-84` fetches jobs by `batch_id` and returns status or item results without checking `job["created_by_user_id"]` against `current_user.auth0_user_id`. The backing helpers also query by job id only (`framework/batch/job_store.py:360-396`). `cancel_batch` already implements the correct fail-closed owner check, so status/output should use the same rule.

Impact: any authenticated user in the same tenant database can read another user's batch metadata, prompts, inputs, outputs, and errors if a job UUID is leaked through logs, browser history, screenshots, or support tooling.

Proposed action: localized cleanup. Add an owner check immediately after `get_status()` in `get_batch_status` and `get_batch_output`, return 404 on mismatch or missing owner, and consider moving that check into a shared `require_batch_owner(job, current_user)` helper. Add focused tests for owner, non-owner, missing owner, and not-found behavior.

### P0 - `/api/v1/llm/chat` bypasses SSE capacity accounting

The SSE helper documents that callers must acquire a slot first (`framework/utils/sse.py:233-260`) and releases a slot in its stream finalizer. Agent execution routes do call `try_acquire_sse_slot()` before `create_sse_response()`, but `llm_chat` returns `create_sse_response(normalized_stream())` directly (`app/endpoints/llm.py:335`).

Impact: every completed `/api/v1/llm/chat` stream can release a semaphore permit that was never acquired. Over time this can raise effective capacity above `MAX_SSE_CONNECTIONS`, undermining backpressure and shutdown behavior.

Proposed action: localized cleanup. Either make `create_sse_response` own acquisition/release internally, or add the same `try_acquire_sse_slot()` guard around `llm_chat` streams. Prefer central ownership in `framework/utils/sse.py` so future streaming endpoints cannot repeat the bug. Include KB preview in the migration because it hand-rolls `StreamingResponse` for SSE (`app/endpoints/knowledge_bases/preview.py:380-389`) and therefore has separate headers, framing, and no shared slot accounting.

### P1 - Public/API boundary is implicit and needs router-level policy

Current-tree route placement is clear in `app/asgi.py`, but auth policy is scattered across handlers. Examples:

- KB list/get are unauthenticated for public KBs through `get_optional_user` (`app/endpoints/knowledge_bases/list_get.py:41-96`).
- Settings defaults intentionally says it does not require auth (`app/endpoints/settings.py:141-147`).
- Vapi webhook accepts a shared secret and skips it only in dev when unset (`app/endpoints/vapi_webhook.py:33-62`).
- Internal journey/LLM/eval handlers call `require_machine_principal` inside each handler (`app/endpoints/journey_webhook.py:272-280`, `app/endpoints/llm.py:759-763`, `app/endpoints/execution.py:843-852`).

Impact: future routes can be added to these modules with the wrong dependency and still appear legitimate in OpenAPI. The distinction between public, authenticated-user, machine-only, webhook-secret, and admin-user surfaces is too easy to miss during review.

Proposed action: structural sign-off after cleanup. Introduce explicit router groups or helper constructors such as `user_router`, `machine_router`, `public_router`, `webhook_router`, and `admin_user_router`, each applying dependency and `include_in_schema` defaults. Machine-only `/internal/*` should be hidden from public OpenAPI unless intentionally documented for service clients.

### P1 - Admin routes are URL-scoped but not role-scoped

Budget and usage live under `/api/v1/admin/*`, but they currently require only a user principal, not an admin role or permission (`app/endpoints/budget.py:76-93`, `app/endpoints/usage.py:146-149`). This may be acceptable for an internal-only tenant UI, but the URL labels them as admin operations and one endpoint updates the tenant LLM cap.

Impact: any tenant user can view usage aggregation and potentially change tenant budget if frontend navigation is the only gate.

Proposed action: structural sign-off needed. Decide whether "admin" means authenticated tenant user or tenant administrator. If it means administrator, add a shared authorization dependency before production. If not, rename the paths to avoid overclaiming privilege.

### P1 - Endpoint boundaries still mix orchestration, persistence, and API transport

Several endpoint files remain too large and too domain-heavy for endpoint ownership:

- `app/endpoints/execution.py` is 1262 LOC and mixes chat, tool run, sub-agent run, internal evals, context warming, compression, request locks, SSE handoff, and conversation persistence.
- `app/endpoints/email_ai_drafting.py` is 1044 LOC and builds workflow-specific drafting logic directly in the router module.
- `app/endpoints/conversations.py`, `management.py`, `attachments.py`, `llm.py`, `artifacts.py`, and `activity.py` all exceed 600 LOC. Some are legitimate API breadth; several contain service logic that belongs below `framework/services`.

Impact: route ownership is blurry. Changes to transport behavior, access checks, and domain behavior land in the same files, making review harder and increasing the chance of inconsistent auth/DTO/SSE behavior.

Proposed action: structural sign-off with staged extraction. Keep the router files, but move cohesive service logic behind endpoint-thin adapters. Highest leverage: extract LLM stream/capacity handling, batch ownership helpers, activity timeline building, email drafting orchestration, and artifact task actions.

### P2 - DTO drift exists for the same concepts

KB search is the clearest example. `app/endpoints/knowledge_bases/models.py:18-70` defines a strict `KBSearchRequest` with ranges, literals, default factories, and `extra="forbid"`. `app/endpoints/knowledge_bases_catalog.py:33-62` defines a looser `KBSearchRequest` for agent-scoped search with different defaults (`enable_mmr=False`, `neighboring_chunks_count=1`, unbounded `limit`, raw `dict`, no `extra="forbid"`). `app/endpoints/shared.py` also has a `KnowledgeBaseSearchRequest`.

LLM/completions also duplicate chat/recommend/autocomplete DTOs and delegate directly between endpoint modules (`app/endpoints/completions.py` imports LLM endpoint request/handler types). This works, but it couples two public routers through endpoint-layer imports rather than a service/model layer.

Impact: clients get subtly different validation and defaults for the same operation depending on which URL they call. Endpoint-to-endpoint imports also make future router deletion/movement riskier.

Proposed action: localized cleanup. Move shared DTOs into router-free modules (`app/models` or domain service modules) and make agent-scoped KB search reuse the strict KB search model unless it has an explicitly documented delta.

### P2 - Settings response model is currently misleading

`SettingsResponse` exposes `auth0_user_id` and `tenant_name` (`app/endpoints/settings.py:25-30`), but `get_settings` returns `user_id` and `tenant_id` (`app/endpoints/settings.py:57-61`). Pydantic's default extra handling means those fields are ignored and the response omits the identity fields for `GET /settings`, while `PATCH`/`reset` return the intended names.

Impact: clients see inconsistent response shape across settings endpoints.

Proposed action: localized cleanup. Return `auth0_user_id=` and `tenant_name=` from `get_settings`; add a small response-model test.

### P2 - Webhook and fixed-path routes should be isolated from browser-facing routes

The Vapi router intentionally owns `/api/vapi/webhook` and `/api/calls/*` outside `/api/v1` (`app/endpoints/vapi_webhook.py:27-58`). The webhook is shared-secret guarded, while the call lookup/status routes are browser-authenticated. That split is reasonable, but it lives in one router that is mounted as an internal exception (`app/asgi.py:300-305`).

Impact: a future unauthenticated Vapi helper route and a frontend polling route can accidentally inherit the same mental model even though their callers and auth mechanisms differ.

Proposed action: localized cleanup. Split Vapi into `vapi_webhook_router` for secret-auth callbacks and `vapi_calls_router` for user-auth call polling, even if both keep fixed external paths.

## Deletion / Hide Candidates

- Hide `/internal/evals/*`, `/internal/llm/*`, and `/internal/journey/*` from public OpenAPI unless service-client docs are intentionally part of `/docs`.
- Reconsider whether `/api/v1/llm/*` should be public product API now that `/api/v1/completions/*` wraps the same chat/recommend/autocomplete behavior. If only one shape is product-supported, delete or mark the other internal before launch.
- Reconcile agent-scoped `/api/v1/agent/conversations/*` with canonical `/api/v1/conversations/*`. Keep both only if the frontend genuinely needs both URL shapes; otherwise migrate callers and delete the compatibility surface before production.
- Decide whether `/api/v1/knowledge` document-viewer routes should stay separate from `/api/v1/knowledge-bases/*`. If not externally meaningful, move document viewing under KB ownership.

## Sign-off Shape

Structural sign-off is appropriate for:

- Single customer prefix (`/api/v1`) with fixed exceptions in `app/asgi.py`.
- Machine-only internal routes remaining outside `/api/v1`.
- Root health/readiness probes remaining unversioned.

Block sign-off until:

- Batch status/output enforces owner checks.
- SSE capacity accounting is centralized or consistently applied.
- Admin route semantics are clarified.
- Public/optional-auth routes are explicitly declared and documented.

No huge test suites were run for this audit.
