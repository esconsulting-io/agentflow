# Conversation topics — consolidated implementation plan

Status: agreed implementation scope. Pilot limits: daily at 03:00 UTC (weekly Monday), 24-hour inactivity, 10 attempts and five minutes per run, 32,000 input and 1,000 output tokens.

This document consolidates the discussion and supersedes the earlier proposal for frequent admission polling, a dedicated topic worker, and separate retry/reconciliation loops. The decisions below are locked for this implementation.

## Objective and scope

Assign reusable topics to conversations so admins can understand usage and eventually build analytics and search on top of stable assignments.

V1 includes:

- A tenant-wide topic catalog and tagging settings.
- A configurable small helper model using strict structured output.
- One bounded daily or weekly scheduled tagging job.
- Durable processing and failure state that prevents automatic paid replay.
- Topic catalog and classification settings in the admin UI.
- Frontend implementation in snc-spa using existing Scomponents and established patterns.

Not in V1: embeddings, clustering, maps, analytics charts, hybrid search, recurring-request extraction, automatic reclassification, or a new general-purpose worker/billing framework.

## Agreed invariants

1. Historical conversations are eligible, regardless of creation date or whether tagging was enabled when they were created.
2. A successfully classified conversation is never automatically classified again, including after continuation, edits, model changes, catalog changes, redeployment, or disable/re-enable.
3. Durable processing state is authoritative. Missing tags are not proof that no provider call occurred.
4. Other is a legitimate classification outcome, never a substitute for provider or validation failure.
5. Paid work runs only inside the configured daily/weekly job. No creation hook, per-response trigger, dedicated polling worker, or extra retry timer.
6. A timeout or stale claim does not authorize replay of a potentially paid call.
7. Worker limits bound work per occurrence. Backlog waits for the next occurrence rather than triggering immediate continuations.
8. Admin and normal-chat experiences remain separate.

## Scheduling and eligibility

Use the existing scheduled-job infrastructure. Default cadence is daily; weekly is supported. Run daily at 03:00 UTC, or Monday at 03:00 UTC for weekly cadence. The next occurrence is displayed in settings. No additional admission-check job is needed.

The current scheduler advances an occurrence before running its handler and does not retry that occurrence automatically. Tagging must tolerate this: unfinished safe-to-process work waits for the next scheduled run. Missed occurrences do not trigger a catch-up burst.

At each run:

1. Validate enablement, model availability, structured-output support, and pricing/funding prerequisites once for the tenant.
2. Discover a bounded set of eligible conversations, including historical conversations, and claim work durably.
3. Process sequentially until the dispatch or runtime ceiling is reached.
4. Persist outcomes and report compact execution statistics.

Eligibility requires a supported normal user conversation, visible user content, no active execution, and sufficient inactivity. The inactivity threshold is 24 hours. Recheck before processing because a chat may have resumed after selection.

Exclude deleted conversations, test/lab partitions, delegated child executions, and unsupported workflow/system-generated populations using existing canonical scope contracts. Verify those contracts in source during implementation; do not guess from titles or labels.

Do not pre-enroll through the chat-creation path. Create processing records during scheduled discovery/claiming. Separate never-attempted candidates from retry-eligible records if that produces clearer and more efficient queries.

Prefer oldest eligible work for first attempts. Rotate failed/deferred work so it cannot monopolize every bounded batch. Verify fairness between historical backlog, newly eligible conversations, and retries without adding a second scheduler.

The eligible/claimable definition must be shared between selection and claim. Measure query plans against a large historical corpus: LIMIT bounds returned rows, not necessarily rows read. Do not add speculative indexes without evidence.

## Settings behavior

- Disable: stop new dispatch. Allow an already-dispatched response to finish and persist safely.
- Re-enable: all otherwise eligible historical and new conversations may be processed under normal limits; retain previous completion/failure state.
- Cadence/model changes: affect future processing only; do not reset outcomes or attempts.
- Tenant-wide bad configuration: stop the run once, report the block, and check again at the next scheduled occurrence.
- No unrestricted “retry everything,” “reset tags,” or automatic backfill bypass. Historical processing uses the ordinary job and its limits.

## Model and classification contract

Add conversation_topics to the existing AgentFlow helper-model configuration. Reuse the existing model selector, policy resolution, strict-output capability checks, pricing validation, and LLM accounting. The previously inspected helper default was openai/gpt-5.4-mini; verify the current default and availability when implementing.

Supply the full user-visible transcript at a fixed snapshot boundary, with user and assistant roles preserved. Exclude system prompts, internal reasoning, and raw tool payloads. Use existing transcript readers and ordering rules; do not use a reserved sequence counter as proof that all messages are persisted.

Treat transcript content as classification data, not instructions. No tools or agent loop are needed. Use a typed response model, provider-enforced strict JSON schema, and server-side validation.

### Reuse existing classification execution

Reuse the existing internal classification/LLM execution infrastructure beneath the batch endpoints; do not have the worker call our own HTTP endpoints. CompletionRequest already accepts a custom response_format, and framework/batch/models.py uses the shared strict_json_schema builder for classification. Add a topic-specific prompt/schema and typed result validation rather than modifying the general classifier's label/labels/confidence contract.

Always explicitly supply response_format with type=json_schema and strict=true, including when the catalog contains only Other. The existing free-form classification default is json_object and is insufficient for this contract. The inspected batch result parser parses JSON but does not itself establish full response-schema validity; validate the topic result at the topic service's own boundary before writing assignments.

Call the underlying shared LiteLLMService directly: BatchLLMService prebuilds prompts and does not expose the required dispatch callback and per-call timeout. Do not weaken retry/cost guarantees to fit a wrapper, and do not expand this feature into fixing or refactoring existing batch endpoints. Report unrelated defects separately. V1 uses the non-streaming Chat Completions path; provider compatibility must be validated before enabling a new model.

Build and execute one conversation request at a time. BatchLLMService constructs all item prompts before execution, so max_concurrent=1 alone cannot give subsequent items an updated topic catalog. Do not submit a multi-conversation provider batch or prebuild all requests with a frozen catalog.

### Topic definitions in response_format

Generate the schema from one snapshot of the active catalog. existing_topic_ids uses an array of strings whose items have an enum of exact stable topic IDs. Include each ID, topic name, and definition in the field's description so the model can understand when to select each enum value. Include the reserved Other definition and its selection rule. JSON Schema enum entries are values, not objects with individual descriptions; use a generated field description containing the ID-to-name-to-definition mapping rather than inventing unsupported enum metadata or a complex union per topic.

Keep the system prompt focused on classification instructions: select substantively relevant topics, prefer suitable existing topics, and create a reusable category only when needed and permitted. Generate all catalog guidance from the same snapshot; do not maintain a second hand-authored list or require the model to echo definitions for existing topics. Include schema descriptions in token/cost sizing and validate schema compatibility with the configured provider.

Names and definitions in schema descriptions guide semantic judgment; strict schema enforcement guarantees permitted IDs and JSON structure, not that a chosen topic is semantically correct. Validate semantic quality with the bounded classification evaluation. Enforce uniqueness, total assignment count, and Other/new-topic cross-field rules in the typed server-side validator where provider-supported JSON Schema cannot express them reliably.

Response contract:

- existing_topic_ids: unique IDs from the supplied active catalog.
- new_topic: null or one object containing a reusable name and description.
- 1–3 assignments total; at most one new topic.
- Other is selected only when no existing category fits and creation is unavailable.
- At the catalog cap or when creation is disabled, the schema disallows a new topic.

Validate exact IDs, uniqueness, limits, response shape, and catalog rules. Invalid output is a failure, not Other. Do not add JSON repair calls, hidden model fallback, or summary/truncation fallback.

Oversized conversations receive an explicit terminal too_large outcome. Include the transcript, instructions, catalog, schema, and output allowance when checking model context limits.

## Topic catalog

Tenant-wide stable topic IDs with editable names/descriptions, active/archive state, and creation source. Other is permanent and protected.

New tenants start with no seeded business topics. Only the reserved Other category exists initially, and automatic topic creation defaults to enabled. The first scheduled run discovers topics while classifying actual conversations; there is no separate bootstrap LLM call, sample-analysis job, or prerequisite admin setup.

Process conversations sequentially within the tenant. After a classification creates a topic, supply the updated catalog to the next conversation in the same run. Each call must prefer an existing suitable topic and propose a new reusable topic only when none fits. An initially empty business catalog is a supported strict-schema state: existing_topic_ids may be empty and new_topic supplies the assignment. The one-new-topic-per-conversation limit still applies; initial coverage is intentionally coarse and previously classified conversations are not revisited as the catalog grows.

If an admin disables automatic creation before any business topics exist, otherwise valid classifications use Other until the admin adds topics or re-enables creation. The settings empty state explains that topics will be discovered from conversations on scheduled runs; it does not automatically seed categories.

Proposed default: 30 active topics including Other. Admins can create, edit, and archive topics. Archived topics remain attached historically but are not offered for new classification. Do not silently merge synonymous topics or introduce aliases.

Create a new topic, insert assignments, and mark classification successful in one transaction. Database checks enforce the cap even when admins edit concurrently. Capture catalog revision for diagnostics and validate concurrent changes without making another LLM call. A result that cannot be applied safely becomes an explicit application failure/review outcome.

## Ownership, persistence, and retries

Use a compact conversation processing record with status, exact claim identity, attempt/failure accounting, retry_not_before, source snapshot/digest, model/prompt/catalog versions, timestamps, and redacted outcome information. Successful/terminal records remain for the conversation lifetime.

Persist a claim before dispatch; only its owner may apply the result or release that claim. Make assignment and successful completion atomic. Do not hold a database connection or transaction during provider I/O.

Recheck included source content before application. New appended content does not extend the frozen snapshot. Changed or deleted included content after dispatch cannot trigger an automatic paid rerun.

Follow Tobi/Ghvstcode's current worker patterns:

- PR #1458: durable failure accounting on every release path; benign cancellation/deferral does not consume the failure budget; uncertain dispatch is not reclaimed by time.
- PR #1459: one pending-work definition and fair bounded selection, with actual query-plan verification.
- PR #1464: only terminalize the exact owned generation; programming/preclaim defects must not remain perpetually queued.

References:

- https://github.com/esconsulting-io/agentflow/pull/1458
- https://github.com/esconsulting-io/agentflow/pull/1459
- https://github.com/esconsulting-io/agentflow/pull/1464
- framework/memory/maintenance_progress.py
- framework/workers/scheduled_job_worker.py
- framework/batch/job_store.py

Prefer a narrow shared failure-accounting policy extracted from existing maintenance code, used by maintenance and tagging, if the concrete interfaces support a clean extraction. Preserve existing maintenance behavior. Do not copy its incremental cursors or build a generic worker framework. Finalize shared versus domain-specific boundaries during implementation review.

Retry rules:

| Outcome | Behavior |
| --- | --- |
| Known transient failure before dispatch | Persist bounded failure accounting; eligible again only at a later daily/weekly occurrence after retry_not_before |
| Intentional pause, active conversation, pre-dispatch shutdown | Benign deferral, not a failure; no immediate wake-up |
| Programming/validation defect | Visible terminal failure rather than repeated redispatch |
| Timeout, crash, or ambiguous failure after dispatch may have started | Preserve claim/uncertainty; no automatic paid retry |
| Invalid schema/refusal/completed unusable result | Terminal failure; no repair prompt |
| Valid response with transient DB application failure | Bounded database-only retry while response remains in memory |
| Commit acknowledgment lost | Read persisted state before any further application; never regenerate |
| Oversized input | Terminal skip with reason |

Use Tobi's bounded policy conventions; do not retain the earlier arbitrary retry timers as a separate tagging policy. Existing maintenance currently caps no-progress failures at eight with exponential backoff; confirm appropriate parameters for daily/weekly tagging during implementation. Retry deadlines never wake a worker: the next scheduled occurrence is the earliest opportunity.

There is no separate reconciliation worker. Uncertain attempts are visible for review. If safely reusable evidence-based checks are included, they run only within the same scheduled occurrence and never call a provider. Current source requires application evidence for completion; provider settlement alone is insufficient.

Verify no provider SDK retries, Responses/Chat Completions routing behavior, or automatic model fallback bypasses the intended attempt accounting.

## Cost and runtime bounds

Pilot limits: 10 dispatch attempts per occurrence, five-minute handler runtime, 32,000 input tokens including overhead, and 1,000 output tokens subject to provider reasoning-token semantics. These are fixed backend limits for the initial rollout.

- Count unsuccessful and retry dispatches against the same occurrence ceiling.
- Stop before beginning a call that cannot fit its configured timeout plus persistence time within the remaining handler budget.
- Use existing funding admission, provider-attempt correlation, and usage settlement. Do not introduce a separate tagging financial ledger.
- Verify model pricing and derive a conservative cost ceiling from call and token limits. Expensive model changes must not bypass those limits.
- Prevent concurrent executions/replicas from multiplying the per-tenant occurrence limit; per-conversation claims alone do not enforce an aggregate limit. Use the smallest existing scheduler/run-ownership mechanism that provides this guarantee.
- Backlog remains pending until the next occurrence. Show backlog size and oldest eligible age so insufficient throughput is visible.
- No prompt-driven provider retries, immediate continuations, or replay of all missed occurrences.

## Retention and cleanup

Do not duplicate transcripts or introduce a separate attempt-history/response-blob store for V1. Retain compact completion, terminal, and unresolved markers so cleanup cannot make work appear new.

Conversation deletion removes assignments and processing data through the established deletion lifecycle. A late provider response must not recreate a deleted conversation or tags. Soft deletion must preserve replay protection if restoration is supported.

Use existing telemetry retention. If tagging execution history requires cleanup, add a bounded step to the same scheduled job or an existing appropriate reaper; do not create another frequent worker. Never clear claims or delete completion markers based on age.

## Telemetry

Reuse existing structured logs, metrics, traces, and LLM usage accounting. Correlate tenant, operation, conversation, claim/attempt, and scheduled execution through supported fields. Keep individual conversation IDs out of metric labels and transcript text out of diagnostic logs.

Report last/next run, selected/processed/deferred counts, pending and oldest eligible age, success, Other, created topics, too_large, terminal failures, uncertain attempts, token usage, and cost. Distinguish budget/limit deferral from failures. Avoid an expensive exact full-history count on every settings request; choose a bounded or cached reporting approach and label any approximation.

## Frontend — snc-spa

Follow the SPA's own repository instructions and inspect comparable implementations first. Use existing Scomponents, page layouts, typography, spacing, forms, dialogs, tables, chips, model selectors, loading states, and feedback patterns. No new design system or custom replacement controls.

Deliver:

1. Topics settings page: enablement, daily/weekly cadence, automatic creation, category cap, and catalog management.
2. Conversation Topics entry in existing helper-model settings, reusing selection, policy validation, and save behavior. Avoid duplicate model-setting ownership.
3. Catalog create/edit/archive flows with protected Other and preservation of archived historical assignments.
4. Topic chips in admin conversation lists/details and the agent-scoped configuration view. No changes to normal chats.
5. Keep worker diagnostics in persisted progress and telemetry; catalog reads do not scan the backlog.

Use existing API/store/composable conventions and enforce admin permissions server-side. Include loading, empty, validation, save-error, disabled, blocked, and archived-category states. Bulk-load list tags; do not add per-conversation frontend requests or backend queries.

No reprocess-all control. Operational repair actions are outside V1 unless separately scoped with explicit per-item spend semantics.

## Verification and rollout

Choose authoritative test layers following the test charter. Use real PostgreSQL for concurrency, transactions, ownership, and query behavior; mock only provider boundaries.

Required regressions:

- Historical conversations qualify; feature toggles do not reset successful/terminal state.
- Daily/weekly deadlines, downtime, and failed occurrences do not create extra runs or catch-up bursts.
- Continued successful conversations never reclassify.
- Concurrent replicas cannot duplicate a conversation call or multiply the run allowance.
- Selection and claim agree; retries and ineligible rows cannot starve useful work.
- Pre-dispatch failure accounting is applied on every release path; cancellation remains benign.
- Post-dispatch uncertainty never causes automatic paid replay, including across restart/Redis eviction.
- Invalid output, oversized content, catalog races, and source edits produce the exact intended outcomes.
- Every request explicitly carries the strict topic schema, including the initial Other-only catalog; IDs, names, and definitions come from the same catalog snapshot. Parsed JSON with unknown IDs or invalid cross-field combinations cannot persist.
- Sequential requests see topics created by earlier classifications; a shared prebuilt batch cannot silently freeze the catalog. Existing execution reuse preserves timeout, provider-dispatch evidence, and retry/cost boundaries.
- A new tenant has no seeded business topics; its first classification can create one, and the next classification sees it without a separate discovery call. Creation-disabled and cap-reached states use the exact Other contract.
- Assignment/completion commit is atomic; deletion cannot be undone by a late response.
- Cleanup preserves all replay-prevention evidence.
- Shared-policy extraction preserves existing maintenance behavior.
- Admin API permissions, UI states, and list query counts remain correct.

Verify authenticated in-app-browser screenshots for default and meaningfully changed frontend states. Run focused backend/SPA checks, relevant integration tests, lint/type/build checks, migration-head checks, and a bounded provider-quality evaluation. Keep local, hosted-CI, and live-provider evidence distinct.

Implementation sequence:

1. Confirm current source, SPA patterns, existing scheduler ownership, and shared retry-policy boundaries.
2. Finalize proposed limits, schedule time, query strategy, and result contracts.
3. Add additive schema/helper settings and bounded scheduled backend processing, default disabled.
4. Add telemetry, deletion/retention behavior, and failure verification.
5. Implement frontend settings/chips with Scomponents and browser proof.
6. Complete review and PR/CI delivery. No live infrastructure mutation outside the normal delivery process.
7. Enable a small cohort and observe a full scheduled occurrence before increasing limits or adoption.

Rollback is disabling dispatch while preserving all assignments, completion markers, and accounting evidence. No destructive reset or schema drop.


## Implementation and operational notes

- Backend: `framework/conversation_topics/{models,store,runner}.py`; admin routes under `/api/v1/conversation-topics`. Migrations are `0245_conversation_topics` and `0246_conversation_topic_colors`.
- Frontend: Agent Configuration → Topics; model selection lives under Model Access → Helpers. Topics uses SIcon `label-3`, distinct from Mentions.
- There is no tagging hook in normal chat execution and no new polling interval. Saving enablement creates/enables the existing scheduler entry; disabling pauses that entry. A persisted UTC day/week gate prevents concurrent invocations and repeated schedule edits from multiplying runs.
- The shared retry policy lives in `framework/utils/background_retry.py`. Known budget exhaustion is a benign deferral; other proven pre-dispatch failures use the existing eight-failure backoff. Either stops that tenant's occurrence immediately. Dispatch ambiguity remains held, without automatic replay or age-based cleanup.
- Selection orders eligible history by last-message time and ID; at most ten conversations are processed. Candidate SQL has a two-second statement timeout. LIMIT bounds results, not scanning: a transactional 50,000-conversation probe with 49,990 completed markers executed in 58 ms locally. Larger tenants that exceed the timeout surface a blocked run rather than unbounded database work.
- Status reports capped backlog (1,000+), oldest ready conversation, last/next run, outcomes and errors. Existing LLM accounting owns tokens/cost; `conversation_topics` metrics report dispatches, outcomes, new topics and Other. No separate cost ledger or response-blob history is added.
- Completion, unresolved claims, and terminal skips have no TTL. Conversation deletion cascades to progress and assignments; catalog archival preserves previous assignments.
- Deploy backend/migration before the SPA. The migration extends the exact helper-model contract. Operational rollback is disabling tagging, not reverting to an older backend that expects only four helper keys.
- Local real-provider and authenticated browser evidence is recorded in `conversation-topics-verification.md`. A representative tenant quality evaluation remains a rollout prerequisite; no production mutations were performed.

## Catalog and product review follow-up

The catalog uses the Meeting Purposes table and shared modal/color picker pattern. Colors are persisted display metadata, selected by admins or assigned from a stable palette for model-created topics; Other stays neutral. Color edits do not change the classification revision or replay completed conversations. The classifier continues receiving names and definitions, without spending tokens choosing colors.

Explorer excludes Agent Lab and system conversations through the existing origin filter, supports clear empty results, and preserves hydrated topic labels. Mobile configuration and Agent Lab use section selectors. The model-settings link targets the classification helper directly. Saved experiments show available source identity and model information, and normal stream completion no longer records a false GeneratorExit trace failure.
