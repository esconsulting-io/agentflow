# Agent Lab recommendation provenance

## Inline chat comparison and recorded Lab experiments

Inline **Compare responses** belongs to the current chat turn. It regenerates
variants using the same agent, permits per-variant model and sampling choices,
and lets the user select the answer to keep. Variants persist as ordinary chat
parts and response scopes. Selection supersedes losing parts and revokes their
writers; generated usage remains billable and visible. This is durable chat
history, not a Lab experiment or a quality verdict. It does not create Lab
candidate configurations, run a judge, or promote an agent.

**Test in Agent Lab** is the explicit handoff for saved experiments, configuration
changes, judged comparisons and promotion. The current SPA passes exact source
conversation, user-part, assistant-part and agent IDs to the Lab page. Lab keeps
the observed answer as evidence and dispatches new candidate lanes through its
recorded jobs. Human choice remains separate from an explicitly requested paid
comparison receipt or a frozen evaluation used for promotion. Opening, refreshing
or selecting an inline answer does not implicitly start those paid Lab actions.
Existing access, admin-authoring, consent and budget checks apply at each action.

Keep both entry points: inline regeneration owns answer choice in a chat; Lab
owns reusable experiment evidence and agent changes. No migration between them
is inferred from a similar side-by-side presentation. The actual producer/selection
boundary is covered by
`test_actual_direct_producer_lifecycle_owns_generated_persistence[compare_selected]`;
Lab's authorized persisted-answer/explicit-consent HTTP boundary is covered by
`test_http_comparison_requires_explicit_consent_authorized_session_and_persisted_answers`.
These are local PostgreSQL/Redis and scripted-provider proofs, not browser or
live-model quality evidence.

## Regression test ownership

The PostgreSQL candidate-write tests own structural edits, distinct repeated-agent
slots, parent/child/grant rollback and saved identities after reload. The catalog
read-efficiency test owns real visibility, parentage, adopted-agent handling,
direct tool counts and bounded query/lease counts through the mounted candidates
HTTP route. The session-list PostgreSQL HTTP scenario owns parent-only filtering,
owner isolation, exact total/offset pages, first-prompt versus manual titles and
retained deleted candidates. The metadata-write PostgreSQL scenario sets a strict
response format, reads it back, clears it and reads inherited state back while
preserving title and unrelated metadata. Its companion catalog unit test keeps
only display-name override and retrieval-default projection behavior.

Unit tests remain appropriate for strict request schemas, malformed historical
metadata, unavailable candidates, effective-model validation, title/attachment
edges and route-specific authorization/error projection. A test of a database
helper is not evidence that the HTTP promotion route creates the right resources:
retain those unique route and resource-cloning cases. The comparison PostgreSQL
suite owns durable receipts, idempotency, cancellation and answer-order checks;
the mocked recommendation tests still own evidence-budget and provider-payload
edges that these receipts do not exercise.
The remaining mocked Lab tests are retained for these distinct boundaries, not as
duplicate persistence proof. Constant-existence, wrapper-echo and mock-only list
or metadata-write assertions are removed in favor of the scenarios above.


Frozen conversation system prompts retain a separate `frozen-system-prompt-v1`
composition receipt. It hashes the exact UTF-8 system message and each rendered
assembly segment, plus selected static/runtime blocks. Tenant block receipts
retain their selected revision, owner identity and persisted row ID when present
in the resolved source definition; unknown IDs/revisions stay null. `registered`
means the process registry supplied the block, not a guessed Core/extension
content layer. The receipt records the installed `agentflow-backend` package
version when available and loaded extension descriptor versions. These declared
versions do not attest a checkout commit or immutable release pin.

Migration `0401_frozen_prompt_provenance` adds nullable receipt storage and root
execution links. Existing frozen bytes are unchanged and their provenance stays
unknown. The first prompt insert stores content and receipt together; concurrent
renders return that same winner. Every root execution links its exact call and
message to the stored scope before provider dispatch. A link describes the
prepared system message; it does not prove provider acceptance, billing or a
successful result. Retries retain the same link, while a conflicting scope is
refused. Child scopes and other participants cannot substitute for the root
owner's receipt.

Eval candidate and judge attempt responses expose `system_prompt_provenance`
through their own conversation and agent identities. Lab message responses expose
the same field for that exact lane message and agent, rather than the conversation's
latest prompt. Reads fetch metadata in one query; Lab restricts it to the visible
message page. The projection contains hashes/versions/identities, never prompt
text. An empty list means no retained execution link; a link with null `provenance`
identifies a legacy frozen scope with unknown composition. Copied observed
responses do not acquire invented new-execution provenance.

Roll out the additive migration before new writers. Older writers remain usable
but cannot produce receipts, and an image rollback can leave the additive schema
in place. No deployment or historical backfill is automatic. Root prompt assembly
adds one short receipt transaction per run, not per model call; it holds no
database lease while awaiting the provider. Existing result authorization and
conversation retention own access and deletion of these records.

Recommendation evidence remains addressable in its Lab session after a worker succeeds, fails, times out, or is superseded. Completed proposals are also stored in a separate hidden result event before the worker updates the current recommendation panel. Generating another attempt or clearing that panel does not erase the earlier result. The session's normal conversation retention/purge policy owns these records.

Each generated proposal and its completed attempt retain the initiating user ID and actual analyst model and reasoning, provider response model when supplied, prompt name/version/hash, and evidence part ID/hash/byte count. The evidence hash covers the exact retained snapshot JSON. `agentflow_core/bundled/prompts/static/agent_lab_analyst/PROMPT.md` owns the instructions; it is a registered, default-disabled helper block. The helper reads its registered content and captures that actual content's hash. It fails clearly if startup has not registered the block.

The current panel's provenance describes the original analyst result. A user's edits retain that origin and are still labelled edited; they do not claim the analyst authored the revised settings. Human selection, approval and promotion checks keep their existing authority. Provenance is evidence of what generated a proposal, not proof that the proposal improves an agent.

An optional `analyst_model_id` on `POST /api/v1/agent-lab/sessions/{session_id}/recommendations` pins the selected model. The worker resolves it through the same tenant model policy with strict JSON-schema support, without model fallback. Omission uses the tenant default when the job dispatches. The UI's Analyst settings picker uses the existing model catalog, and the generation action remains user initiated.

A session viewer can page generated history without loading its raw evidence snapshots:

```http
GET /api/v1/agent-lab/sessions/{session_id}/recommendation-receipts?limit=20
GET /api/v1/agent-lab/sessions/{session_id}/recommendation-receipts?limit=20&before_seq=RETURNED_CURSOR
```

The response contains `receipts` and `next_before_seq`; null ends pagination. Each receipt identifies the attempt and job and preserves the generated result. One tenant-scoped keyset query reads at most `limit + 1` result events; limit is 1..50. Existing private-session access rules apply, and a user without access receives 404. Old proposals without captured provenance remain unversioned; no model, prompt version or evidence is invented for them.

Only an evidence event whose request could not be queued is marked replaced by queue cleanup. Workers do not discard evidence after inference. All new result IDs are generated inside the worker rather than accepted from a caller. Evidence and result events are hidden from ordinary conversation history and timeline rendering.

## Recorded dispatch and retries

Sending a Lab prompt commits its summary and up to six lane jobs in one PostgreSQL transaction. Jobs use the existing leased batch worker and its process-wide capacity. The current SPA sends a canonical UUID `request_id`, reused while an HTTP outcome is uncertain; a duplicate returns the accepted summary without creating another run. The summary echoes this ID so a refreshed client can distinguish that acceptance from its next user action. Legacy callers may omit the ID and create a fresh prompt on each call.

The worker reloads the stored prompt, attachments, candidate and response configuration and verifies the accepted fingerprint before invoking normal root-agent or direct sub-agent admission. Fresh conversation access, candidate availability, tenant scope, model/resource policy, budget admission, root-turn ownership and cancellation still apply. Queued metadata contains the authenticated actor and policy snapshots, never a bearer token. A recovered delivery reuses an existing run rather than making another model call. Current run state and queued/failed dispatch state remain visible through ordinary session reads; the SPA hydrates saved timelines and polls while work is pending, including after reopening a tab.

Human-marking PATCH requests must name the current stored `message_id`; they cannot bind a different run. A historical pending lane starts through `POST /api/v1/agent-lab/sessions/{session_id}/messages/{summary_id}/responses/{candidate_id}/start`. Retry uses the same path ending in `/retry`. Both receive `{"expected_message_id":"CURRENT_RESPONSE_ID"}` and require editor access. HTTP publication claims available execution capacity in the same transaction, then runs the accepted jobs through Starlette background tasks after sending the response body. A capacity refusal rolls back the action rather than accepting a partial set of lanes. Only terminal runs or dispatches receive a fresh server-generated retry ID. Repeated queued actions reuse the accepted job, and a bounded last-retry receipt per candidate makes a repeated terminal retry idempotent. An original observed response cannot start or retry. A lane outside this job's live claim cannot use generic agent starts or `retry_failed_turn` to bypass the queue.

Retry publication and human marking serialize on the summary. A stale mark cannot restore an earlier response ID; a replayed retry cannot erase a later human choice. A newly accepted retry clears the previous comparison's human choice. Explicit recommendation approval commits the proposed candidate, response and job together, preserving the parent session's owner and granting the approving editor access to that child. Queueing, failure recovery and viewing saved results do not add unrequested retries or judge calls.

The active request can supply its ephemeral user credential to these claimed jobs; credentials are never serialized into jobs, conversation parts, or run snapshots. Worker recovery uses the stored authenticated identity, scope, budget and model policy with fresh editor checks. If a selected tool (including a delegated child) requires `auth="user"`, recovery without an active request stops before model admission and shows **Authorize and retry**. That explicit action obtains a new request credential and a new server-issued attempt; viewing or refreshing the session cannot authorize or spend. If response transmission fails before background handoff, the exact undispatched claim is expired for normal recovery. Old claims remain fenced after recovery and cannot dispatch again.

## Sampling provenance and diagnostic retention

Migration `0402_llm_parameter_receipts` adds a content-free receipt per provider call. Effective model, token cap and sampling numbers are retained with the owning conversation. A response format contributes only its discriminator and SHA-256; message text, provider requests, tool schemas and credentials are excluded. Ordinary Agent retries retain their separate call keys; standalone LLM stream-open retries retain their distinct `:retry:N` keys. Only successful, exactly linked usage events can supply an evaluation's reproduced settings. Conflicting calls, a changed model, missing settings, or a missing/mismatched saved response schema make the baseline incomparable. Current catalog defaults are never substituted.

New receipts do not depend on the optional diagnostic snapshot flag or its 30-day retention. The analyst still uses exact snapshots when available. If that diagnostic is missing or ambiguous, evidence explicitly says `unavailable_or_ambiguous`, keeps the focused transcript and retained evaluation configuration, and instructs the analyst to acknowledge the limitation.

The migration is DDL only, with a five-second lock timeout. It does not hold a conversation-table migration lock while scanning historical snapshots. Before retiring retained diagnostics, an authorized operator can inspect and backfill existing evidence:

```bash
uv run python agentflow_core/scripts/backfill_llm_parameters.py --tenant TENANT --page-size 200 --max-pages 100
uv run python agentflow_core/scripts/backfill_llm_parameters.py --tenant TENANT --page-size 200 --max-pages 100 --apply
```

Each read page uses the indexed snapshot key and materializes at most the requested rows. Source locks are released before schema validation/hashing. Each write page uses its own transaction, one set insert and one collision check, with five-second lock and ten-second statement timeouts. Output contains only counts, mode and cursor. `eligible` includes already identical receipts; conflicting receipts fail without replacing them. Missing or malformed source values and snapshots without an exact usage/call/conversation link are counted as skipped rather than inferred. No provider is invoked.

If `complete` is false, resume using that mode's last `next_after` as `--after`. Applying after a read-only inspection starts from the beginning; an inspection cursor is not evidence that prior pages were saved. Keep historical diagnostics available until the chosen tenant's backfill and older snapshot-outbox deliveries have completed; rerun from the beginning after those deliveries drain to cover late arrivals. The operation is idempotent. Snapshots already deleted cannot be reconstructed, and local qualification does not establish any tenant's hosted backfill/adoption. Conversation deletion cascades the scalar receipts as part of normal retention.

## Check a saved promoted agent

Production calls also retain the saved base agent ID and definition revision loaded by that execution in the
existing content-free parameter receipt. Invocation overrides remain separate: this reference does not attest
the full effective configuration, current tool assignments or the frozen prompt's contents. The ordinary feedback
PATCH returns `saved_agent_definition: {agent_id, revision}` for the unique final successful request of that visible
root answer. An unrelated later call or delegated child cannot supply its identity. Tied timestamps, missing
receipts and historical calls return null; the current agent revision is never substituted. The existing authorized
trace exposes each provider call's own identity under `usage.saved_agent_definition`, even when optional diagnostic
snapshots are disabled or have expired.

Migration `0427_saved_agent_definition_receipts` adds nullable columns to the existing receipt owner without
rewriting history, and an exact-checked concurrent usage index for bounded final-call lookup. Older writers leave
the reference unknown. Upgrade the schema before new API/worker code. Older code can read the additive schema;
dropping populated definition references is refused. This is retained attribution, not an automatic production
evaluator or a claim that feedback is a controlled before/after quality measurement. It does not start model calls.

Promotion from a validated evaluation retains a content-free receipt of the exact paired baseline and selected draft: frozen question hashes, configuration fingerprint, candidate/judge attempt IDs, model/reasoning and versioned judge contract, and verdicts. It does not follow later validation selections or replace those verdicts after a rejudge. The new agent records its own initial configuration fingerprint in the same transaction as its assignments and prompt composition. This server receipt is excluded from the fingerprint and is not inherited by a later copy.

The **Check the saved agent** action is explicit and requires a positive maximum USD cost. Viewing or reopening a Lab session only reads saved state. The check uses the existing evaluation queue, the actual saved agent and its configured tools, the original validation questions and judge settings. It cannot run after the saved configuration or the judge contract changes. A queued check revalidates both before provider work. Retries retain the request identity and target; a lost acceptance response can be recovered without starting another run. The result separately shows source, validated draft and saved-agent scores, per-question improvements/regressions, and differences from the validated draft. Missing or incompatible evidence is reported as incomparable rather than an improvement.

Older copies without these receipts cannot establish this comparison retroactively. The source validation's frozen questions and the Lab session's retained receipt must remain available. Synthetic local judgments verify lifecycle and comparison behavior; they do not establish hosted model quality. This check preserves agent routing and requires explicit paid-work consent. Production feedback separately records the loaded saved definition revision described above; full effective configuration and controlled quality measurement remain distinct. The source-update workflow below is separate from the default fork.

## Recorded tool behavior in Lab lanes

A Lab prompt records its accepted `tool_behavior` alongside the summary and in each lane's dispatch fingerprint. `isolated` permits live calls only for tools explicitly declaring `side_effects="none"`; other tools require an explicit saved response matching the current tool ID and contract hash. Missing fixtures produce `TOOL_MOCK_REQUIRED` before approval or the action body. Outputs are never generated by the isolation layer. Saved mocks use the existing evaluation response-schema validator and remain attached to the authorized Lab evidence, rather than a separate shared result cache. They can replace tools in either mode. This is effect control, not a network or credential sandbox: read-only tools can still read live data and incur normal provider costs.

New source-seeded sessions default to isolated mode and inherit any saved evaluation mocks. Historical sessions/messages without a policy retain live behavior. The composer makes the next prompt's mode explicit; each recorded prompt displays its accepted mode. A mode or fixture change creates a new submission identity. Queued root and direct-sub-agent lanes revalidate their accepted fingerprint before provider work; nested and background work retain the same policy in the existing runtime snapshot. Retry/start of a recorded lane uses that prompt's policy, never a later composer selection. Mock contracts are loaded only when the editor opens, through the tenant-admin catalog with bounded pages.

There is no schema migration or historical rewrite. Deploy compatible API and workers before enabling the new UI. An older lane worker computes the historical fingerprint and refuses a newly explicit policy; older runtime snapshot readers reject the new isolated-mode field. Such mixed-version jobs can fail safely and require explicit retry after compatible workers are available. Drain isolated queued work before rolling workers back. Old jobs lacking the field retain their existing hash and behavior. Local PostgreSQL/Redis effect-sink and replay checks qualify these boundaries; they do not establish fleet adoption or live provider quality.

## Copied questions retain their accepted effects policy

Adding a recorded Lab or conversation turn to a question set copies its accepted `tool_behavior.mode` as `tool_effects_mode`, alongside its exact saved tool mocks. The source hash is checked again inside the question-set write transaction. The reviewed question uses a stable scenario identity; copying a different recorded policy creates a distinct reviewed item. No hidden context, attachments, credentials or generated fixture outputs are copied.

The product worker uses the frozen question policy for every turn, child and retry. Later edits to the saved question set cannot change an admitted run. `isolated` blocks unmocked actions through the existing execution boundary; `live` retains normal execution. Historical null policy retains live behavior. Read-only calls may still access live data and incur costs. The drawer displays this distinction, saves only after review, and starts no evaluation.

Existing clients that omit the mode preserve a saved item's policy. Whole-set edits match stable scenario identities, or exact unchanged anonymous content. If an isolated case disappears and an unknown case arrives without an explicit mode, the server refuses the ambiguous replacement. Adding a separate unrelated case while retaining the isolated case remains supported. Deliberate conversion requires an explicit mode, or a separately saved removal before adding the new case. Scoring and repeated-trial comparisons include any explicit policy; policy drift is incomparable.

Migration `0428_evaluation_tool_effects_mode` adds nullable checked columns to saved and frozen questions without rewriting historical policy. Populated downgrade refuses retained policy. Upgrade all evaluation workers before accepting new isolated product runs; old workers do not enforce this new question field. Drain isolated queued work before rolling workers back. Local PostgreSQL/product-worker effect-sink and native browser receipts prove the local lifecycle, not deployed worker adoption or hosted model quality.

## Saving selected configurations and Lab improvements

Direct evaluation adoption and the default Lab promotion create a new agent through the same canonical configuration service. They capture the new agent's initial configuration, compare the source with what was evaluated inside the creation transaction (adoption compares everything a person can edit with the run's saved definition; Lab promotion compares the saved source fingerprint), and preserve current assignment and credential policy. The default fork leaves the source agent and its routing unchanged. An explicitly empty preloaded KB assignment list stays empty; only an unloaded (`None`) list is read from the assignment repository. The source LLM configuration is a required object, including a legitimate empty object for inherited settings.

The review choices differ deliberately. Direct evaluation adoption saves a fully judged, consistent selected configuration; its review can explicitly accept a lower quality result. Lab promotion of an evaluation-derived improvement additionally requires held-out, version-compatible paired evidence and improvement over its baseline. Both validation entry points use the same evaluation service's frozen-source check and question-content overlap rejection, durable job idempotency, and caller-authorized budget cap. A user who may run an evaluation does not thereby gain permission to create an agent: both creation entry points require tenant admin authority. These contracts do not imply an automatic paid validation or rollout. Updating the source requires the separate explicit choice below.

Recommendation approval needs retained source evidence. An absent source seed is reported as a session without a source response; an explicitly null, empty, or malformed seed is reported as invalid retained evidence. Both return a conflict before candidate creation, queue publication, or proposal approval and require a new seeded session. Neither diagnostic includes private source values.

## Reviewed updates to the existing source

After held-out paired validation, a human tenant administrator can explicitly choose **Update the existing source agent**. Creating a separate agent remains the default. The review names the current source and revision; the durable request binds that revision, the exact selected lane and held-out candidate. The server rechecks current agent/scope authority, the frozen source fingerprint and complete paired scoring evidence before writing. A same-request retry recovers the committed receipt; changed inputs conflict rather than applying another update. Applying the change and its settings history, exact prior/applied settings and private owned prompt definitions, immutable scoring receipt and metadata-only audit use one transaction.

This bounded path applies validated model/runtime settings, prompt composition/owned prompt changes and tool/skill/artifact selection changes. It preserves agent identity, routing, parents, guardrails, KBs, approval overrides and credential storage. A changed selection is written like an agent editor save: the selected assignments become explicit user decisions, deselected rows are archived with their configuration, and required-tool grants are reconverged. The receipt retains the prior and applied assignments with each one's provenance (`system_default` or `user`) and each tool's per-agent configuration, and restore writes those back exactly. Receipts retained before provenance was recorded restore IDs only, as explicit user decisions. A personal prompt composition is fork-only. Provenance and tool configuration stay server-side: the review response leaves them out, and the receipt carries no credential payload. Evaluation runs apply a scored candidate through the same path (`POST /evals/runs/{run}/configurations/{position}/apply`, see [evaluation-improvements.md](evaluation-improvements.md)); their receipts carry `origin: "evaluation_run"`.

**Review saved change** loads the exact prior/applied settings and owned prompt definitions only after current admin/agent/scope checks. **Restore original settings, prompts and assignments** requires another explicit review and is permitted only while the source is at the applied revision and a person has left it as applied. It returns what the change altered to its earlier value and keeps what a deploy added or refreshed since, such as a new default tool or a built-in agent's default nobody overrode. Changes elsewhere in the graph, such as system tool descriptions or a sub-agent edit, do not block it because restoring writes none of them. It creates the next settings revision; it never rewinds history. Current prompt ownership and availability are checked again, newly created owned prompts are retired with history, changed owned definitions are restored, and shared definitions remain current. Revoked authority or any intervening source change refuses rollback. Apply and restore each retain their request identity after a lost response. Source receipts belong to the agent and survive deletion of the originating Lab session; deleting the agent removes them.

The existing positive-cap **Check the updated source** action measures this same agent at the exact applied fingerprint using the retained held-out questions and judge contract. It uses the existing durable evaluation queue and records source/validated/applied outcomes separately. Viewing a receipt starts no provider work. After rollback, historical measured outcomes remain readable and another paid check of the old applied version is refused. Local provider-result fixtures and recorded-API browser checks prove lifecycle, access, comparison and recovery; they do not establish hosted model quality, staged rollout, automatic scheduling or full effective-configuration analytics. Runtime feedback separately exposes the loaded saved definition receipt.

Migration `0416_lab_source_changes` is additive after `0415_new_agent_retrieval_default`. Its physical schema is checked against ORM metadata on a disposable migrated database. No existing tenant rows are rewritten. Deploy compatible API before the UI; an older API rejects the explicit source request. Downgrade refuses a populated receipt table to preserve reviewed history.
