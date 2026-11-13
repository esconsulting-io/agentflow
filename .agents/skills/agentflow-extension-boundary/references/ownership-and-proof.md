# AgentFlow Extension Ownership and Proof Reference

Use this reference for core-neutrality audits, paired extractions, and composed-distribution reviews. Confirm every item against current source; examples describe categories, not permanent ownership declarations.

## Ownership Matrix

| Owner | Owns | Does not prove ownership |
|---|---|---|
| Canonical core | Generic runtime primitives, public extension contracts, validation, tenancy/auth boundaries, migration runner, bootstrap, worker orchestration, readiness, and Core-supported integrations | Existing file location, historical accident, or use by one customer |
| Customer extension | Customer policy and vocabulary; customer-specific agents, tools, content, adapters, credentials, routes, providers, jobs, model policy, and UI contracts | A provider name by itself; Core may support named integrations for every installation |
| Delivery/infrastructure | Exact core pin, extension package layer, dependency resolution, image provenance, environment wiring, promotion, rollback, and optional pristine mirror | A green core or extension test suite |
| Historical state | Immutable migrations, stable public identifiers, durable rows, and data needed for compatibility | Current runtime registration or active ownership |

## Complete Surface Inventory

### Registration and discovery

- `AgentFlowExtension` descriptor, configured module, id, version, API version, callback, content root, and migration set
- Agent and sub-agent implementations and relationships
- Tool decorators, imports, cache policy, result summarizers, defaults, recommendations, and required resource tools
- Prompt blocks, placement metadata, cache behavior, static/dynamic discovery, and ordering
- Artifacts, teaching prompts, actions, backend routes, state keys, content attributes, cache normalizers, and default agents
- Skills, support assets, tags, tool requirements, and new-agent defaults
- Knowledge-base templates, system seeds, source assets, and agent assignments
- Mention definitions, search/hydration/hover providers, entity resolvers, icons, and client wire contracts

### Runtime composition

- Auth, scope, tenant mapping, request-profile, workflow-event, and shared-integration providers
- Integration manifests, bindings, probes, native provisioners, and credential lifecycle
- API routers, schemas, auth dependencies, stable URLs, route collision behavior, and OpenAPI visibility
- Shared clients, scheduled jobs, shutdown hooks, platform-model policy, streaming tags, and eval fixture sets
- Streaming parsers/middleware, prompt vocabulary, citations, artifact markers, UI tags, and SDK/UI consumers

### Persistence and operations

- Core and extension Alembic lineages, schemas, version tables, historical revisions, and data transforms
- Tenant bootstrap and convergence for agents, tools, artifacts, assignments, skills, KBs, integrations, and jobs
- Behavior when a contribution disappears: remove, deactivate, preserve, stop claiming, or leave operator-owned state unchanged
- Provision/deprovision workflows, backups, destructive cleanup, and reinstall behavior
- Source forks, exact source locks, package locks, Docker layers, image labels/digests, workflows, and deployment configuration
- Health, readiness, authentication, startup logs, catalogs, routes, worker claims, and relevant live tenant behavior

### Repository residue

- Direct and lazy imports, string registries, constants, defaults, schemas, fixtures, docs, examples, workflows, tests, and generated snapshots
- Customer names and domain terms, classified individually as implementation residue, intentional fixture/example text, historical compatibility, or generic supported integration behavior
- Private-core imports from extensions and duplicated implementations that indicate a missing public facade

## Cutover Patterns

### Existing compatible seam

1. Add the extension implementation and tests against the exact current core pin.
2. Prove duplicate/overlap behavior if both copies will coexist temporarily.
3. Deploy or otherwise make the extension composition available before subtracting core when a removal-first gap is possible.
4. Remove the core surface and add negative boundary assertions.
5. Advance the fork/source pin and rebuild the composed image.

### New backward-compatible core seam

1. Add and validate the generic seam with a concrete extension consumer in view.
2. Sync/pin that core commit into the customer distribution.
3. Register the extension consumer without compatibility fallbacks.
4. Remove the old core implementation only after composed proof.

### Unsafe overlap or breaking seam

Use one coordinated composed release. State the exact compatibility matrix and prevent unsupported core/extension version pairs from starting. Do not hide the mismatch behind aliases, optional imports, or silent first-wins behavior.

## Persistence Questions

For every extracted catalog or schema surface, answer:

1. What creates or updates the persisted state?
2. What provenance or assignment source records its owner?
3. What does convergence do when the source contribution disappears?
4. Which user or operator choices must survive?
5. Does a removed handler leave dormant scheduled rows or unclaimable work?
6. Does extension removal preserve its schema and migration version for reinstall?
7. Is cleanup reversible, and what backup or restore path exists?

Do not infer these answers from source deletion. Test convergence against a tenant containing the previous state.

## Proof Matrix

| Layer | Required evidence | Insufficient evidence |
|---|---|---|
| Core | Exact core SHA; zero extensions configured; startup/discovery; generic tests; extracted names and registrations absent | Core diff or grep alone |
| Extension | Exact compatible core pin; locked lint/tests; contribution inventory; negative collision and missing-config behavior | Importing the package in isolation |
| Composed | Dependency parity; exact source and extension provenance; migration plan; image build/start; discovery; routes/OpenAPI; readiness; catalogs | Both repositories green independently |
| Hosted CI | Checks for the exact commits and composed artifact | Local success or a different SHA |
| Deployed | Intended image digest promoted; rollout stable; live health/readiness/auth and capability acceptance | Workflow success or steady infrastructure alone |

## Paired PR Checklist

- Link the core seam/subtraction and extension addition PRs in both directions.
- State exact merge and deployment ordering, supported overlap, and capability-gap risk.
- Name every moved surface, every intentional core exception, and every persistent-state effect.
- State whether public URLs, schemas, identifiers, and client contracts change.
- State the exact core SHA used by extension tests and the source-lock update required after merge.
- Separate local, hosted CI, composed-image, deployed, and live-acceptance evidence.
- Preserve dirty control worktrees; use isolated environments for cross-worktree discovery tests.

## Recurrent Failure Patterns

- Moving implementations but leaving defaults, recommendations, prompts, citations, artifacts, UI tags, parser branches, routes, schemas, jobs, or eval fixtures in core
- Treating generally supported integrations as customer-owned solely because they name a provider
- Treating core test success as proof that the extension or composed image works
- Removing core guidance before the extension version is compatible and available
- Assuming source subtraction removes tenant rows or extension schemas
- Reusing a shared editable environment and loading modules from the wrong worktree
- Adding a broad hook when a typed contribution already exists or a narrower seam would serve the concrete consumer
- Letting a customer fork carry adaptations instead of remaining a pristine, one-way mirror of canonical core
