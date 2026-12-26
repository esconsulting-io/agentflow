---
name: agentflow-extension-boundary
description: Classify, extract, review, and verify AgentFlow core-versus-extension ownership across canonical core, customer extension repositories, pristine forks, and composed deployments. Use when adding or moving customer-specific agents, tools, prompts, artifacts, skills, mentions, routes, providers, integrations, scheduled jobs, migrations, UI tags, eval fixtures, or policies; auditing core neutrality or paired core/extension PRs; changing an extension source pin; or diagnosing stale tenant state after extraction.
---

# AgentFlow Extension Boundary

## Purpose

Keep AgentFlow core generic without losing supported integrations or creating gaps in customer distributions. Treat source ownership, persisted tenant state, composed images, and live deployments as separate proof boundaries.

## Route Related Reviews

- Use `agentflow-agent-design-review` as well when the work adds or changes a core framework primitive or public extension seam.
- Use `agentflow-fastapi-contracts` for changed HTTP request, response, auth, error, SSE, or OpenAPI contracts.
- Use `agentflow-postgres-review` for extension migrations, convergence, tenant schemas, or persisted ownership changes.
- Use `agentflow-query-efficiency-review` when moved or added code performs database or remote I/O in a loop or request path.
- Use `agentflow-code-change-verification` before handoff or PR.

## Workflow

### 1. Refresh the Evidence

1. Read `AGENTS.md`, the relevant `.cursor/rules/*.mdc`, the extension reference under `docs/guides/extensions/` (start with `descriptor.mdx`), and the current public exports in `agentflow_core/extensions/__init__.py`.
2. Record the canonical core `HEAD`, `origin/main`, branch, and worktree status. Preserve unrelated and untracked work.
3. Inspect current merged and open PRs for the affected capability. Treat PRs as leads; confirm every conclusion in the current trees.
4. Inspect the paired extension descriptor, package structure, tests, exact `agentflow-source.lock`, fork state, and delivery workflow when those repositories are in scope.

Do not reuse a historical inventory as current truth.

### 2. Classify Ownership

Classify each affected surface as exactly one of:

- **Core primitive:** generic execution, discovery, validation, tenancy, auth boundaries, streaming, persistence, extension contracts, migration orchestration, or readiness machinery.
- **Core-supported integration:** provider-specific behavior that Core maintainers support, document, test, and upgrade for every installation.
- **Customer extension:** customer-specific policy, vocabulary, adapters, agents, tools, prompts, artifacts, skills, mentions, routes, credentials, jobs, model policy, or UI contracts.
- **Delivery/infrastructure:** source locks, image composition, registries, workflows, environment wiring, deployment promotion, or optional pristine mirrors.
- **Historical compatibility state:** immutable core migrations, persisted identifiers, or data that must remain readable.
- **Needs evidence:** ownership cannot be proven from the current support contract and consumers.

Ownership follows the support contract, not the current file location or the fact that a provider is named.

### 3. Inventory the Entire Vertical

Read [references/ownership-and-proof.md](references/ownership-and-proof.md) and use its surface inventory. Trace imports and registrations in both directions so subtraction includes indirect contracts, tests, and persisted convergence.

### 4. Choose the Boundary

1. Reuse an existing public extension seam before adding a new abstraction.
2. Add a core seam only when at least one concrete extension cannot compose through the existing contract.
3. Keep the `AgentFlowExtension` descriptor thin and side-effect-free. Put explicit code registration in `register`, additive content under `content_root`, and only packaged revision files under `migrations`.
4. Prefer public `agentflow_core.extensions` and `agentflow_core.plugins` contracts. Treat imports from `app.*` or private core modules as evidence that a stable facade may be missing.
5. Preserve stable public URLs when moving ownership if the client contract does not need to change.
6. Never move, edit, or delete historical core migrations during extraction.

### 5. Plan a No-Gap Cutover

Use the cutover pattern in the reference that matches the compatibility facts:

1. Land a backward-compatible generic core seam first when the extension needs one.
2. Add and verify the extension implementation against an exact compatible core SHA.
3. Allow extension-first overlap only when duplicate registration or first-wins behavior is explicitly safe and tested.
4. Remove the core implementation only after the paired extension and composition proof show no capability gap.
5. Advance the pristine fork and source lock to the exact merged core commit, then rebuild the composed image.

Do not add compatibility aliases merely to make sequencing easier. Prefer an explicit coordinated release when overlap is unsafe.

### 6. Reconcile Persisted State

Determine separately what happens to existing agent, tool, artifact, assignment, scheduled-job, integration, migration-version, and extension-schema rows. Source removal does not prove row removal. Extension removal may intentionally preserve dormant rows or schema for reinstall.

Do not recommend tenant deprovisioning as routine cleanup. It is destructive and requires explicit authorization plus a data-loss and recovery plan.

### 7. Prove Every Boundary

Require the smallest sufficient evidence at each applicable layer:

- **Core:** zero-extension startup and generic tests pass; negative boundary assertions prove the extracted surface is absent.
- **Extension:** its own locked suite passes against the exact core SHA and verifies every contributed capability.
- **Composed distribution:** locks, dependency parity, image provenance, migrations, startup discovery, routes/OpenAPI, readiness, and catalogs are correct.
- **Live:** the intended digest is running and health, readiness, auth, routes, catalogs, and relevant tenant behavior pass acceptance.

Never describe source-only, CI-only, or steady-infrastructure evidence as a completed deployment.

## Output Contract

Report:

1. The ownership classification and evidence.
2. The complete affected surface, including intentional core exceptions.
3. Required core, extension, fork/pin, and delivery changes.
4. Safe merge/deploy sequencing and rollback implications.
5. Verification completed at each proof layer.
6. Persisted-state behavior and any unresolved evidence.
