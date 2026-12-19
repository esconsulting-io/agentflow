# Knowledge Base stale-index recovery

Tracks [ES-984](https://linear.app/synclyus/issue/ES-984/deliver-explicit-stale-index-recovery-in-knowledge-base-search), after the generation-bound replacement and configuration-save slices of ES-961. Provider acceptance remains deferred.

## Explicit recovery and retrieval

Search Preview reads canonical current settings and requires_reindex/requires_refresh separately from search results. It does not classify an English retrieval error as stale state. File-backed pgvector KBs use the installed SDK's durable reindex/status methods; websites use refresh/status. Untracked, incomplete or actively processing file inventories cannot become editable empty defaults. The complete bounded source pager is shared with replacement, preserving exact cursor, overlap and count checks.

Current Core edit authority and owning context govern an explicit native confirmation. The dialog reviews the original KB/context, explains provider use and possible reuse of an existing job, and defaults to keeping the current index. Preflight rechecks original actor/tenant/scope, binding, revision, availability, processing settings and complete file generations before one submission. This is not metadata CAS. No real index job or provider invocation was used for acceptance.

A queued response establishes a returned durable job, not a completed index. Read-only checks validate its tenant/KB/operation metadata and terminal status. Core deduplicates an active same-operation job, so another creator is allowed without claiming this request created it. File completion requires the job's entire source_versions snapshot to match independently observed published generations and counts. An empty published rebuild stays distinct from readable content. Website completion requires unchanged processing settings, cleared stale flags, matching current counts and a fresh fingerprint/version observation. Job completion and current readiness are separate facts; website readiness is not attributed to a specific publication without proof.

Run current query is a separate deliberate action after a fresh readiness read. A changed query/options, KB/settings, actor/context, current readiness or competing mutation prevents an obsolete request. The control waits for the parent detail refresh to finish, preserving the existing search handler's ready-state guard. Existing query/options and result request identity survive tab remounts; no query is rerun automatically after navigation, job completion or recovery. Generic retrieval errors and index-authority errors have separate accessible regions.

## Original-context recovery

Root activity survives ordinary navigation and scope selection and guards pending/unknown departure/reload. It blocks overlapping row/file/configuration/availability/replacement mutations on the same KB. A detached repository finishes an already confirmed request and refuses new calls. Session/actor retirement clears private activity and detail.

Definite rejection, changed-source/settings conflict, accepted pending, failed/cancelled, failed verification and uncertain dispatch remain distinct. A lost response never repeats POST. Read-only checks show current readiness without inventing a job ID or request attribution; stable explicit current-state adoption does not claim the unknown request completed or run retrieval. The unknown action is labeled Check current readiness, while a known receipt permits Check index job.

## Contract evidence and verification

Offline validation used actual Core catalog/source/version models, tenant/KB/operation metadata validation and the actual durable index-status response producer over fake stored results, with sockets denied. The fixture contains Core's queued/completed responses and admitted source generations. Relevant contracts remain unchanged from 85c78deb on intended alpha integration/syncly-2026-11 at c33ee424. Actual public SDK reindex/refresh/status/batch methods and transport are exercised without an SDK upgrade or publication.

All 982 unit tests and the final 107-case combined browser group pass, including recovery, configuration/replacement/availability, existing row/file/search behavior and current main's information-field/inline-Config cases. Build/typecheck, Acorn lint and two lint-rule tests pass. The combined log includes one nonfailing ResizeObserver notification; this is not a warning-free whole-app claim. Current-head hosted CI/review are recorded in the PR. Exact main Acorn archive manifest SHA256 and lockfile archive SHA512 checks and frozen install pass.

Native IAB review used the actual component/adapter/SDK with explicitly labeled in-memory HTTP. Safe default/Escape restored the launcher and sent zero jobs. A confirmed job stayed pending with zero retrievals until completion; the separate explicit query action then performed exactly one fictitious SDK search. In a fresh isolated lost-response case, current-state checks/adoption kept one index submission and zero retrievals, with meaningful heading focus. No Core/provider request ran. Temporary harness files and preview server were removed. Final synthetic full-shell captures are adjacent.

The first hosted shard 5 run passed 286 cases and exposed one older KP12 retrieval-error assertion that selected both independent alerts. It now targets the named Retrieval preview region and still requires the actual error text. All 44 KP12, KP11 and index-recovery browser cases pass after that test-only correction; production behavior is unchanged. Current-head hosted checks must pass before merge.

The qualified descriptor uses the built-in Acorn preset and warns that hosted change-detection settings were not supplied for agentflow-standalone. Hosted Bugspray remains user-skipped: no configured-rule revision, trace or hosted verdict is claimed. Independent source/lint/rendered/native review covers the changed controls. Acorn owns presentation and native confirmation; local CSS only wraps actions.

## Live acceptance

The deployed Core metadata contract is older than intended alpha. App delivery does not establish actual reindex/refresh, provider ingestion or retrieval acceptance. ES-961 remains open for connected service outcomes. No real-data index job, credential entry, original uncertain-creation replay, SDK publication, Core rollout, shared environment/feature-flag change or infrastructure work is included. Provider acceptance remains deferred.
