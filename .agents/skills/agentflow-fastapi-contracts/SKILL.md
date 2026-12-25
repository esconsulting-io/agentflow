---
name: agentflow-fastapi-contracts
description: Review or author AgentFlow FastAPI endpoint and Pydantic API-contract changes. Use when HTTP request/response shape, validation, structured errors, OpenAPI visibility, SSE lifecycle, auth dependencies, or route tests change; skip for non-route helpers or route files whose HTTP contract is unchanged.
---

# AgentFlow FastAPI Contracts

## Overview

Use this skill to keep AgentFlow's HTTP surface strict, predictable, and aligned with the repo's own API rules. It adapts FastAPI's official agent skill guidance to AgentFlow's existing FastAPI, Pydantic v2, SSE, auth, and testing conventions.

## Skip This Skill For

- Non-route helpers, services, or tests that do not change HTTP behavior.
- Endpoint-file edits that only rename locals, move private helpers, or update comments.
- DB-only, agent-loop-only, prompt-only, or skill-only changes with no HTTP contract impact.
- Broad route inventory or audit scripts unless the user explicitly asks for one.

## Preflight

1. Read `AGENTS.md` and the relevant `.cursor/rules/*.mdc` files before editing.
2. Inspect nearby endpoint, schema, and test implementations. Prefer the local pattern over a new abstraction.
3. Identify the contract surface before changing code: public `/api/v1` API, machine endpoint, infra probe, internal helper, or docs-only behavior.
4. Treat structured values as contracts. Reject invalid IDs, enums, timestamps, numbers, JSON objects, and unknown fields at the boundary.

## Endpoint Rules

- Keep customer-facing routes under `/api/v1` unless the route is explicitly machine, third-party, or infra owned.
- Use `response_model` or a precise return type for JSON routes so FastAPI filters and serializes responses deliberately.
- Do not force `response_model` onto SSE streams, downloads, redirects, HTML/raw `Response` endpoints, or deliberate `204 No Content` routes.
- Hidden/internal routes may use `include_in_schema=False`, but request validation and return behavior should still be deliberate.
- Third-party owned routes, such as Vapi webhooks or callbacks, may preserve provider-required paths and payload shapes.
- Prefer Pydantic request and response models with `extra="forbid"` for public JSON contracts.
- Use `Annotated[...]` for `Path`, `Query`, `Header`, `Body`, and `Depends` declarations when adding or touching signatures.
- Keep one HTTP operation per endpoint function. Avoid `api_route(..., methods=[...])` unless the surrounding file already makes that tradeoff explicit.
- Put router prefix, tags, and shared dependencies on the `APIRouter` when creating a new router. Preserve existing include-time conventions only when the file already depends on them.
- Do not add compatibility aliases, broad coercion, hidden `normalized_*` bags, or `value or {}` defaults unless the API contract explicitly defines that behavior.
- Preserve CORS and structured-error readability for browser clients.

## Async, Streaming, And Performance

- Use `async def` only when the endpoint and dependencies call awaitable code or intentionally coordinate streaming/cancellation.
- Do not run blocking I/O inside async endpoints. Move blocking work to an existing helper or threadpool pattern.
- For SSE, use `agentflow_core/streaming/response.py` (capacity in `agentflow_core/streaming/capacity.py`) and preserve no-buffering behavior, heartbeat/shutdown handling, terminal events, and client-readable failures.
- Do not compress SSE or other streaming responses.
- For request-body limits, auth dependencies, and structured errors, reuse middleware and helpers already wired in `agentflow_core/app/asgi.py` and endpoint shared modules.

## Tests And Verification

- Add tests for both success and rejection paths when changing request models, response models, route parameters, auth, permissions, or streaming lifecycles.
- Prefer exact-contract tests over status-only tests. Assert meaningful response shape and state changes.
- Use realistic UUIDs and timestamps from existing test factories rather than fake hard-coded IDs.
- Run targeted pytest with `uv run python -m pytest ...` if `uv run pytest` is flaky in this checkout.
- For route-wide contract audits, check OpenAPI output when the change affects schema visibility.

## Upstream Influence

- FastAPI official skill: `Annotated` dependencies, response models, router-level conventions, async-vs-sync caution, and streaming-specific review.
- AgentFlow repo rules: exact contracts, versioned routes, SSE helpers, strict Pydantic validation, structured errors, and test quality standards.
