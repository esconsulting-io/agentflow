# Knowledge Base catalog availability

Tracks [ES-981](https://linear.app/synclyus/issue/ES-981/deliver-knowledge-base-catalog-availability-with-confirmed-recovery), a bounded part of ES-961. Provider acceptance is deferred.

## Delivered behavior

The selected KB Overview shows independently verified catalog availability and visible assigned agent references. Availability is separate from indexing/readiness; changing it retains content and existing assignments. A native confirmation defaults to keeping the current value. Cancel/Escape return focus to the action; confirmation returns focus to the section heading. The detail becomes the narrow-screen companion while the catalog DOM stays mounted.

Each explicit change checks current settings identity, selected tenant admin membership and raw Core metadata. Core's editable flag and exact owning context are both required. An inherited KB and a member remain read-only. One canonical PATCH sends only `{available: boolean}` through the installed public SDK transport, with frozen bearer and original tenant/scope. Original metadata is checked again before dispatch; changed identity, availability or exact revision refuses the write. Core has no atomic revision precondition on this route: another writer can race after preflight. This is not compare-and-swap and no unsupported idempotency or version field is sent.

Acknowledgment and independent readback are distinct. Denial, preflight conflict, accepted-but-unverified and uncertain dispatch have separate states. Unknown outcomes allow read-only checks and deliberate adoption of a fresh stable observation, without replaying the PATCH or attributing another writer's state to the original attempt. Activity stays at workspace root across ordinary navigation/scope changes. Original pending operations can finish in their captured scope; detached repositories refuse new calls. Actor/auth/session retirement clears private KB detail and activity. Pending/unknown changes guard reload and deliberate departure.

The old SDK parser also manufactures zero nested file/chunk totals from modern Core processing statistics. The existing KB projection now uses canonical file_count/chunk_count. Raw visible AgentRefs are preserved in the new availability section; this does not claim a broad SDK DTO migration.

## Contract evidence

Actual Core alpha `_catalog_fields` and `KnowledgeBaseDetail` produced the 53-field fictitious fixture in tests/fixtures/knowledge-base-catalog.ts. Actual `UpdateKnowledgeBaseRequest` validates the boolean-only update. Offline probes denied network connections and used no database, provider or real mutation. The KB contracts are unchanged between validated 85c78deb and alpha c33ee424 on integration/syncly-2026-11.

The installed SDK 2.2.41's old update helper sends PUT and expects an incompatible message receipt. Its parser drops modern AgentRefs and produces zero nested statistics. This implementation uses its public transport with validated raw modern metadata; it does not call obsolete helpers or upgrade the SDK.

## Verification

Initial feature tree: 939 unit tests, 26 focused browser cases, production build, ESLint/stylelint and both shared-rule enforcement tests passed. The browser cases exercise exact PATCH/body/headers, cancel/reload without replay, membership, stale preflight, raw metadata errors, actor retirement, 403, accepted failed-readback, original-scope completion, narrow RTL/reduced motion and departure guards. Full application captures show confirmed, uncertain and narrow RTL states. Integration verification after current main is recorded in the PR.

Native IAB review exercised the actual component with an explicitly labeled in-memory fixture, no backend or authentication: cancel/Escape, safe default focus, confirmed heading focus, lost acknowledgment, current-state read and adoption. The uncertain action remained one write after reconciliation. A temporary review harness and preview server were removed. This is component-level synthetic acceptance; it is not successful live Core mutation acceptance.

The repository review-ui-before-push descriptor used the built-in Acorn preset. Warning: no hosted change-detection settings were supplied for project agentflow-standalone, so only Acorn components/surfaces were detected. Hosted Bugspray was skipped at the user's instruction; no configured-rule selection, trace or hosted verdict is claimed. Independent lint, native review and full-shell rendered checks cover the actual dialog, detail and stacking changes. Geometry-only action wrapping uses shared Acorn controls; no app-owned presentation overrides, custom motion or unrelated design-system changes were added by this feature.

## Live acceptance gate

The deployed API's OpenAPI exposes the older GET/PUT /knowledge-bases/{id} and PATCH /{id}/availability contract. Intended alpha source exposes canonical metadata PATCH and full catalog details. Creation history routes are advertised live, but a real list returned 404 and the app truthfully rendered unavailable; this is consistent with Core's disabled-operations guard. Effective live server enablement was not inspected.

Do not equate app deployment with modern metadata or operation-history acceptance. No backend rollout, feature flag/environment change, credentials/provider run, real availability mutation or original uncertain-creation replay is included. ES-980 and broader ES-961 remain open for their outstanding service/product outcomes. Infrastructure remains excluded.
