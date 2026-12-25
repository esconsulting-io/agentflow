---
name: agentflow-agent-design-review
description: Review non-trivial AgentFlow core framework and runtime primitive changes. Use for agent execution flow, decorators, public extension mechanisms, tool/skill/artifact/prompt contracts, MCP provisioning, LLM providers, streaming/persistence, or SDK/UI wire contracts. Use agentflow-extension-boundary instead for ownership classification, paired extractions, source pins, or composed-deployment proof; use both when an extraction requires a new core seam.
---

# AgentFlow Agent Design Review

## Purpose

Prevent architectural drift in AgentFlow core primitives before or during implementation. Review the mechanism and its contracts; do not use this skill as a substitute for deciding which customer repository owns a capability.

## Skip This Skill For

- Simple tool edits that preserve the tool contract and execution flow.
- Prompt wording or skill-copy changes with no runtime, placement, or catalog behavior change.
- Narrow FastAPI endpoint patches covered by `agentflow-fastapi-contracts`.
- Local bug fixes unless they alter streaming, persistence, MCP, decorator, extension, SDK, or execution contracts.
- Mechanical refactors that remain inside an established pattern and preserve public and persisted contracts.
- Core-versus-extension ownership audits that do not change a framework primitive; use `agentflow-extension-boundary`.

## First Principles

- Keep core primitives generic and customer composition explicit.
- Optimize for correct contracts and maintainable extension points, not quick feature accretion.
- Prefer strong internal contracts over compatibility shims for unreleased or branch-local behavior.
- Add abstractions only when they remove demonstrated duplication, clarify ownership, or serve a concrete extension consumer.
- Keep backend, SDK, UI, extension, and delivery responsibilities separate.
- Treat structured values as contracts: validate them at the boundary instead of repairing or broadly coercing them.

## Design Review Workflow

1. Read `AGENTS.md`, the relevant `.cursor/rules/*.mdc`, and nearby implementation and contract tests.
2. Classify the proposal as a core primitive, extension mechanism, concrete capability, client contract, or delivery concern. Invoke `agentflow-extension-boundary` when ownership or cross-repository composition is part of the decision.
3. Identify the changed contract: execution, context lifetime, decorator, registration, tool runtime, prompt placement, artifact protocol, persisted state, API, provider, streaming, SDK, or UI wire shape.
4. Inspect similar current implementations and all direct consumers before proposing a new pattern.
5. Define the compatibility boundary. Treat released APIs, persisted schemas, wire protocols, environment variables, prompt envelopes, source locks, and durable state as compatibility-sensitive.
6. Compare the proposal with the narrower fix, an existing public helper, a different owning layer, or no code change.
7. Evaluate reliability, performance, observability, migration, rollback, and multi-instance behavior where applicable.
8. Define verification before coding: focused unit or integration tests, mutation/failure proof, eval, composed-runtime probe, or cross-repository consumer check.

## AgentFlow-Specific Checks

- Register bundled agents through `AgentFactory.register_implementation()` in `agentflow_core/bundled/agents/__init__.py`; register extension agents explicitly from the configured `AgentFlowExtension.register()` callback.
- Use `@sub_agent(..., parents=[...])`; inherit from `SubAgent`, not `Agent`.
- Define tools with explicit `auth`, `supports_async`, and cache policy. Do not use `**kwargs`; request a required keyword-only `runtime: ToolRuntimeContext` only when runtime capabilities are needed.
- Keep tool ownership separate from consumption. Bundled defaults live in `agentflow_core/bundled/agents/tool_defaults.py`; extensions contribute defaults through public registries; persisted user choices remain authoritative.
- Make decorator/import registration part of a deterministic discovery path. Extension callbacks explicitly import code-defined tool modules; migration discovery must not invoke runtime registration.
- Register exactly one domain summarizer for every cached tool. Keep retrieval and cache-read tools at `cache="never"`.
- Keep extension descriptors thin: explicit configured module, stable identity/version, registration callback, additive content root, and optional isolated migration lineage. Core retains startup, validation, migration orchestration, bootstrap, worker, and readiness ownership.
- Use public extension contributions for routers, clients, providers, scheduled jobs, shutdown hooks, model policy, streaming tags, eval fixtures, and defaults. Duplicate ownership must fail deterministically.
- Keep prompt placement declarative. Use block metadata such as `direct_only` instead of hardcoded block-name lists, and preserve runtime-envelope boundaries for direct and delegated execution.
- Keep response shaping agent-owned. User personalization is identity context for direct invocation and does not implicitly flow to delegated children.
- Keep artifact metadata generic. Extension UI tags and artifact-specific `content_attributes` belong to their declared owners instead of hardcoded parser branches.
- Preserve streaming, cancellation, terminal outcomes, usage accounting, persistence outbox, idempotency, and artifact-marker contracts when changing execution flow.
- Keep runtime skill loading scoped to the calling agent's assigned skill catalog.
- For MCP success paths, use the shared conservative provisioning primitive instead of duplicating import or assignment logic.
- Keep `EnhancedLogger` usage inline and structured; redact externally visible diagnostics through the shared redaction helpers.

## Quality Bar

- Type public surfaces precisely. Avoid `Any`, broad `dict`, and casts unless a concrete boundary requires them.
- Reject malformed identifiers, enums, timestamps, numbers, and objects at the boundary; avoid hidden normalization bags and compatibility aliases.
- Document non-obvious constraints in code or canonical docs, not obvious mechanics.
- Update prompts, skills, docs, SDK contracts, extension consumers, and tests together when behavior crosses those boundaries.
- Prefer integration tests for agent loops, tool execution, streaming, persistence, and composed registration; use unit tests for pure helpers and validators.
- Prove important tests can fail for the intended regression.
- Use evals or runtime probes when correctness depends on stochastic model behavior, provider quirks, or live integration state.

## Handoff

State the recommended design, rejected alternatives, compatibility and ownership boundaries, migration and rollback impact, verification plan, and remaining risks. Use `agentflow-code-change-verification` before declaring an implementation complete.
