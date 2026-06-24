---
name: agentflow-agent-design-review
description: Review non-trivial AgentFlow framework/runtime design changes. Use for agent execution flow, decorators, extension points, tools/skills/artifacts/prompt contracts, MCP provisioning, LLM providers, streaming/persistence, or SDK/UI wire contracts; skip simple tool edits, prompt wording, narrow endpoint patches, and local bug fixes unless they alter those boundaries.
---

# AgentFlow Agent Design Review

## Overview

Use this skill only for non-trivial AgentFlow framework or runtime changes before or during implementation. It is intended to prevent architectural drift in core agent primitives, not to review every agent-adjacent edit.

## Skip This Skill For

- Simple tool edits that preserve the tool contract and execution flow.
- Prompt wording or skill-copy changes with no runtime/catalog behavior change.
- Narrow FastAPI endpoint patches covered by `agentflow-fastapi-contracts`.
- Local bug fixes unless they alter streaming, persistence, MCP, decorator contracts, SDK boundaries, or agent execution flow.
- Mechanical refactors that stay within an existing pattern and do not change public or persisted contracts.

## First Principles

- Optimize for correct primitives and maintainable extension points, not quick feature accretion.
- Prefer strong internal contracts over compatibility shims for unreleased or branch-local behavior.
- Add abstractions only when they remove real duplication, clarify ownership, or match an existing AgentFlow pattern.
- Keep SDK-owned, UI-owned, and backend-owned concerns separate. Do not patch the backend to hide a client contract bug unless the backend truly owns the contract.

## Design Review Workflow

1. Read `AGENTS.md` and the relevant `.cursor/rules/*.mdc` files.
2. Identify the changed surface: agent behavior, tool contract, prompt context, LLM provider adapter, artifact protocol, persisted state, API, SDK-facing contract, or docs.
3. Inspect similar existing implementations before proposing a new pattern.
4. Decide the compatibility boundary. Treat released public APIs, persisted schemas, wire protocols, environment variables, and durable state as compatibility-sensitive.
5. Compare the proposed change against the narrower fix, an existing helper, a different layer, or no code change.
6. Define verification before coding: unit, integration, live runtime probe, eval, or cross-repo consumer check.

## AgentFlow-Specific Checks

- Register agents through `AgentFactory.register_implementation()` in `agents/__init__.py`.
- Use `@sub_agent(..., parents=[...])`; the base class is `SubAgent`.
- For tools, use `@tool(...)` with explicit auth and async capability. Do not rely on import side effects that are not part of startup discovery.
- For progress copy, use `progress_updates=(ProgressPhrase(...),)` on `@artifact`, `@tool`, and `@sub_agent`.
- Keep runtime skill loading scoped to the calling agent's assigned skill catalog.
- For MCP success paths, use the shared conservative provisioning primitive rather than duplicating import/assignment logic.
- Preserve streaming, cancellation, usage accounting, persistence outbox, and artifact marker contracts when changing execution flow.
- Keep `EnhancedLogger` usage inline and structured; do not add stdlib `%`-style positional format args.

## Quality Bar

- Type the public surface precisely. Avoid `Any`, broad `dict`, and casts unless there is a concrete boundary reason.
- Document non-obvious constraints in code or docs, not obvious mechanics.
- Update prompt, skill, docs, SDK contract, and tests together when behavior crosses those boundaries.
- Prefer integration tests for agent loop, tool execution, streaming, and persistence behavior; use unit tests for pure helpers and contract validators.
- Use evals or runtime probes when correctness depends on stochastic LLM behavior, provider quirks, or live integration state.

## Upstream Influence

- Pydantic AI: public API quality, type safety, tests/docs, and scoped bug fixes.
- Pydantic AI Harness: separation between primitive runtime semantics and optional batteries-included capabilities.
- LangChain: explicit layering between core abstractions, concrete implementation, integrations, and standardized integration tests.
