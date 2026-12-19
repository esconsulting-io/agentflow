# Existing Knowledge Base configuration saves

Tracks [ES-983](https://linear.app/synclyus/issue/ES-983/deliver-kb-metadata-chunking-and-crawl-configuration-saves), a bounded part of ES-961 after generation-bound file replacement. Provider acceptance is deferred.

## Supported settings

Overview can edit description, tags, group, icon/color/animation, automatic or uniform chunk sizing and overlap. Existing website KBs also expose their root URL, depth, pages, delay and include/exclude patterns. Only changed fields enter the canonical metadata PATCH; unchanged nulls are preserved. Blank chunk size explicitly selects auto sizing. Lists use one item per line, preserving commas inside URL patterns and allowing explicit clearing. Validation follows the actual update contract: chunk size 100–10,000, overlap at least zero and below one, crawl depth 0–10, pages 1–100 and delay 0–10 seconds. Canonical icon/animation choices are extracted from Core's enums.

This slice preserves source identity/type, name, visibility, vector database, strategy and enrichment. The endpoint does not update those creation settings. Availability remains its separate admin-only workflow. Image extraction and rerank model editing remain separate supported-model/policy alignment work. No SDK upgrade or guessed model fallback is introduced.

Fresh canonical metadata, current actor/tenant membership, Core edit authority and the exact owning context govern editing. A member with Core edit authority may save these settings. The original frozen session and scope perform preflight, one changed-only PATCH, acknowledgment validation and independent readback. Observed revision, availability, configuration or binding changes stop dispatch. Core provides no metadata compare-and-swap, so this preflight is not an atomic concurrency guarantee.

## Recovery and navigation

Root activity retains the draft and original context over tab, area and scope navigation. Draft/review/pending work blocks overlapping row, file, replacement and availability mutations for that KB. New operations in a detached repository are fenced; an already confirmed save can finish its initial verification in the original context. Actor/auth/session retirement clears private drafts and activity. Reload and deliberate workspace departure warn before local draft/tracking is cleared.

Definite rejection, revoked authority, preflight conflict, accepted but unverified and uncertain dispatch remain distinct. Unknown outcomes provide read-only checks and explicit stable-state adoption, without replay or claiming a matching value proves request attribution. Failed/unknown drafts remain visible as disabled, accessible native fields. Discarding a local draft sends no request; a subsequent refresh uses the fresh saved observation rather than the discarded baseline.

The view labels its values Last checked configuration. Saving index/crawl settings may require separate reindexing/refresh; it never starts those jobs or reruns search. Confirmed saves refresh the existing detail while retaining its DOM and meaningful focus. The canonical configuration view replaces the older mapped group/chunk summary, avoiding contradictory manufactured defaults; immutable details remain visible.

## Verification and UI review

All 970 unit tests pass. The 93-case affected browser group passed; subsequent focused passes cover the final accessible-draft, refreshed-state and overview presentation changes (27, nine and thirteen cases). These include changed-only/null/list semantics, current authority and conflicts, independent readback, lost responses without replay, original-scope completion, session retirement, retained drafts, row mutation guards, narrow RTL and keyboard behavior. Production build/typecheck, Acorn lint and two lint-rule tests pass. Current-head hosted CI/review are recorded in the PR when opened.

Offline validation used actual Core UpdateKnowledgeBaseRequest models and the actual update handler over fake storage with socket connections denied: five valid cases and seven invalid cases, explicit null/cleared patterns and separate refresh/reindex flags. Relevant contracts are unchanged from 85c78deb on intended alpha integration/syncly-2026-11 at c33ee424. The real installed SDK transport performs the canonical PATCH and reads in unit/browser/native fixtures; no older SDK update helper is used.

Native IAB review used the actual component/adapter/SDK with explicitly labeled in-memory HTTP. Typing initially exposed rebuilt inputs and lost focus; Acorn now owns mounted values while Root retains the draft, with a character-by-character browser regression. Native typing, zero-write validation, auto sizing, saved readback, heading focus and lost-response read/adoption passed. Reconciliation kept the two deliberate fictitious saves at two. Temporary harness files and preview server were removed. Final synthetic full-shell captures are in the adjacent directory.

The UI descriptor used the built-in Acorn preset and warns that hosted change-detection settings were not supplied for agentflow-standalone. Hosted Bugspray remains user-skipped: no configured-rule selection, revision, trace or hosted verdict is claimed. Independent lint, source review, rendered captures and native interaction cover the changed surfaces. Acorn owns form, control and information-list presentation; local CSS only wraps action geometry and preserves native form layout.

## Live acceptance

The deployed Core still exposes older KB metadata methods than intended Alpha. App delivery does not establish connected configuration-write, ingestion or retrieval acceptance. ES-961 and relevant service-gated children remain open. No real data save, provider invocation/credential entry, original uncertain-creation replay, SDK publication, Core rollout, environment/feature-flag change or infrastructure work is included. Stale-index retrieval recovery and image/rerank editing remain separate work.
