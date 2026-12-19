# Retained Knowledge Base file replacement

Tracks [ES-982](https://linear.app/synclyus/issue/ES-982/deliver-generation-bound-knowledge-base-file-replacement), a bounded part of ES-961 after availability PR #111. Provider acceptance is deferred.

## Behavior and authority

The selected KB Files tab can replace one retained original with one explicitly selected file. Its native confirmation reviews both filenames, the new byte count and original context, and defaults to keeping the original. The original remains until Core publishes a readable replacement; empty extraction is reported separately and retains the original.

Eligibility requires fresh canonical Core metadata, editable authority, exact owning context, file-backed pgvector support and a complete retained-source inventory with no ingestion already pending. This is distinct from availability's admin-only rule: a member with Core edit authority can replace a source. Untracked inventory, unreadable authority and unsupported sources never become an empty editable list. Inventory reads preserve exact cursors, reject repeated/overlapping or changing pages, and stop at a bounded limit.

Every confirmed action retains its original actor, tenant, provider/scope, KB metadata and source identity/generation. Preflight refuses changes before upload. The supported SDK multipart request contains exactly one file and the exact replacement target; no separate delete or legacy update-files choreography occurs. Core's retained-source admission and publication atomically guard the original generation. KB metadata preflight itself is not compare-and-swap.

The queued receipt establishes acceptance, not completed ingestion. Completion requires the owned batch, matching tenant/KB/actor, the actual checkpoint's new document ID and generation, one successful result, matching published generation and selected-file metadata, and a complete active inventory without the original. Pending, empty, failed, cancelled, failed verification and unknown dispatch remain distinct. A matching filename/size alone never identifies a lost upload. Unknown outcomes permit reads and explicit stable current-state adoption, without replay or attributing a different writer's source to the original request.

Root activity survives ordinary navigation and scope selection. Detached repositories finish an already confirmed request and refuse new calls; returning to the original context permits fresh verification. Pending/unknown work guards reload and deliberate workspace departure. Actor/auth/session retirement clears private labels, selections and activity. Overlapping existing row/upload/delete actions on the same KB stay blocked while completion or review is required. A verified replacement refreshes the existing Files view while retaining its detail DOM and restores focus within the KB panel.

## Contract evidence

Offline validation used actual Core source inventory, source target, upload receipt and batch response models at 85c78deb. Batch output was produced by actual job_store.get_results over fictitious rows, rather than copying the worker's internal result wrapper: the wire contains input.source_version and item status. Socket connections were denied; no database, provider or backend mutation ran. These relevant contracts are unchanged on intended alpha integration/syncly-2026-11 at c33ee424, rechecked before release preparation.

The actual installed SDK 2.2.41 source parser and upload_documents({files, replacement}) method accept the Core fixtures and emit the supported multipart documents request. Existing public exports are used; no SDK upgrade, publication, invented SDK fields or direct source deletion is included. A shared catalog-operation session preserves availability's identity, tenant-header and detach/retirement behavior while providing the same safeguards for source requests.

## Verification and UI review

The final local checks and current-head hosted receipt are recorded in the PR. Focused unit coverage includes owned completion, empty extraction, changed/stale generations, denial, lost acknowledgment, failed readback, paging, actor retirement and original-context completion. The 67-case integrated browser group covers replacement, availability, creation recovery, SDK browsing and existing row/file operations, including native keyboard focus, narrow RTL, departure guards, exact request identity and no replay.

Native IAB review used the actual component, adapter and installed SDK with an explicitly labeled in-memory HTTP fixture. The native picker selected one fictitious 28-byte local file. Safe default/Escape and zero-write cancellation, confirmed pending versus completion, completion focus and unknown-outcome read/adoption all passed; reconciliation stayed at one fictitious upload. This is component-level synthetic acceptance. The temporary harness, preview server and local picker file were removed. Full-shell synthetic captures are in the adjacent directory.

Acorn owns Select, FileUpload's selected-file card, native confirmation and presentation. Its picker intentionally clears the native input after accepting a selection; the app reviews the controlled selected file, not the browser's transient picker value. The repository's lint rejected destructive styling for the Replace label; the action uses primary styling without changing a rule. Only action-row wrapping geometry was added.

The review-ui-before-push descriptor used the built-in Acorn preset. Its warning states that no hosted change-detection settings were supplied for agentflow-standalone, so only Acorn components/surfaces were detected. Hosted Bugspray is user-skipped: no configured-rule selection, revision, trace or hosted verdict is claimed. Independent lint, native interaction and rendered browser evidence cover the actual changed surfaces.

## Live acceptance and exclusions

App-main delivery and an existing ES dev deployment do not establish real replacement/ingestion acceptance. The post-PR-111 public API still exposes older KB metadata methods than intended alpha; modern metadata read/authority acceptance remains gated. ES-980/ES-981 and broader ES-961 remain open for their service/product outcomes. Configuration save and stale-index search recovery are separate remaining work.

No real user-owned file replacement, provider ingestion, credential entry, original uncertain-creation replay, SDK publication, Core rollout, shared environment/feature-flag change or infrastructure work is included. Provider acceptance remains deferred.
