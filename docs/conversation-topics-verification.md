# Conversation topics verification

Implementation worktrees are based on AgentFlow `bb33882a1` and snc-spa `89074fbaa` (2026-09-12).

## Passing checks

- Backend repository-wide Ruff lint and format checks; lockfile validation; Alembic has one head, `0245_conversation_topics`.
- Backend Pyright: no errors repository-wide; topic modules and endpoint have no warnings. The repository-wide check reports existing warnings.
- All migrations applied from an empty PostgreSQL database. The new schema was also exercised through the existing disposable tenant provisioning fixture.
- 16 PostgreSQL tagging regressions cover historical eligibility, concurrent claims, source/catalog races, atomic assignments, continuation, archival/deletion, due retries, uncertain dispatch, oversized input, disable/weekly gates, budget deferral, a stalled-preflight deadline, and three concurrent runs sharing the ten-call ceiling. Sequential provider requests see newly committed topics.
- 27 existing maintenance-progress tests passed after sharing the retry constants/SQL.
- 80 API/helper/scheduler/strict-topic contract tests passed; the existing response-format suite also passed (53 tests).
- 24 tenant-budget integration tests passed with their dedicated Redis fixture configured.
- SPA settings/model/API/route/detail/row tests passed, including the real SDropdown showing persisted weekly cadence and topic chips being absent from all normal-chat row presentations.
- SPA ESLint passed for changed files. Type checking passes against the existing baseline, with no new errors; existing counts decreased by nine without changing the baseline file.
- SPA `build:vite:dev-next` passed using Node 22.22.2 with an 8 GB heap. The build reports existing large-chunk warnings. The default Node heap was insufficient; no project memory/build settings were changed.
- Authenticated in-app-browser verification used the two implementation worktrees, real Auth0, and a local disposable PostgreSQL/Redis stack. Verified Topics' distinct `label-3` icon, weekly save, topic creation, archival, admin-list chips, and read-only conversation drill-in. A dropdown key-prop bug found by the browser check was fixed and covered using the real dropdown.
- A transactional query probe with 50,000 conversations and 49,990 completion markers took 57.845 ms. It scanned historical rows, so this is not a constant-time claim. The production candidate queries have a two-second statement timeout.
- Negative mutation proof: forcing an uncertain dispatch back into retry made the paid-replay regression fail. The mutation existed only in the test process; production source was not altered.

## Full-suite limitations

The full repository profile was attempted. After fixing the new helper-key expectation and configuring local database prerequisites, the broad suite reached 2,096 passing tests before stopping at five failures/errors. The helper expectation now passes, and the two budget-fixture errors now pass with their required environment configured.

Two failures were reproduced on the unchanged AgentFlow base in a separate clean checkout and fresh database:

- `tests/integration/api/test_attachment_download_via_artifact.py::test_orphaned_attachment_is_not_authorized_by_editable_artifact_reference`: missing `podcast_episode` catalog fixture.
- `tests/integration/api/test_customer_toolkit_endpoints.py::test_register_javascript_tool_assigns_and_executes_for_target_agent`: fixture creates non-UUID `MainAgent` ID `itk-main-agent`; resource bootstrap correctly refuses it.

Those existing tests/runtime paths were not changed. The complete local repository suite is therefore not green. Hosted CI is tracked separately on the pull request.

## Live-provider follow-up (2026-09-12)

The initial deterministic verification was followed by explicitly authorized real-provider testing through the authenticated local app. A browser-created password-reset conversation received a real GPT-5.4 answer. Its topic classification used the configured `openai/gpt-5.4-mini`, the production strict response format, real budget admission, and PostgreSQL persistence. The model created **Account Access and Password Recovery** and assigned it to the conversation.

- Classification usage: 440 input tokens, 142 output tokens, recorded cost **$0.000969**, one successful `conversation_topics:` usage event.
- The conversation's idle timestamp was moved back 25 hours in the disposable database to exercise eligibility without waiting a day. No paid completion marker was reset.
- The successful assignment and completion marker survived a host restart. A fresh production claim returned `None`, the conversation was absent from candidates, and its usage-event count was unchanged.
- Local setup exposed a leftover invalid integration-test agent ID and missing budget enrollment. These disposable fixtures were repaired through normal bootstrap and budget activation. A direct test harness initially omitted the scheduler's service-principal context; those pre-dispatch failures incurred zero recorded provider cost. Normal budget reconciliation restored admission after the failed legacy usage records.
- Authenticated browser checks confirmed the live topic chip in the admin list and detail, including at 390px. The normal chat had no topic chip or topic API request.
- A separate disposable tenant exercised the real scheduled worker (`poll_tenant`) and real GPT-5.4-mini calls. The first due occurrence succeeded for four conversations, including a pre-dispatch retry. The next creation-disabled occurrence assigned Other. A continued completed conversation produced an empty execution result with no additional usage. A final conversation received exactly two existing topics: Account access and billing settings, and Usage report export.
- The worker evaluation made six successful classifications for **$0.00521175**. Six immutable settlement events were delivered through the normal accounting worker; reconciliation matched Redis to the recorded spend, with zero reserved funds and zero active attempts. The next occurrence was persisted for 03:00 UTC the following day.
- Deleting one successfully processed test conversation cascaded its assignment and completion marker. Its topic remained in the catalog and could still be assigned to the later two-topic conversation.
- Scheduled timestamps were advanced in the disposable database to exercise multiple occurrences today. These were real worker executions with real provider responses; no provider was mocked. The first combined-purpose conversation created one broad topic, so only the final two-label result is counted as multilabel proof.
- Live QA found a frontend model-selector blocker: the SPA incorrectly required selection-eligible rate-card models to already have complete pricing. The backend intentionally keeps model selection independent of dispatch-time price readiness. The stale cross-field assertion was removed; exact price-value validation and backend financial admission remain in place. The 72 API/model-settings regression tests passed, as did ESLint and Prettier checks. Authenticated browser verification confirmed populated helper selectors and GPT-5.4 Mini selection. Catalog create/edit/archive/reactivate, empty-form validation, and draft cancellation also passed.

Seven real topic classifications across the two disposable tenants cost **$0.00618075**. Including the real chat, title/helper and prewarm calls, the recorded successful usage for this live QA was **$0.06063550**.

The IAB sweep found a cramped Topics settings layout at 390px in the shared fixed-sidebar configuration shell, plus unnamed global icon links. These shared UI limitations remain; the admin conversation list/detail themselves passed the narrow-width check. Live testing did not deliberately interrupt a paid request mid-dispatch; the earlier deterministic PostgreSQL tests cover uncertain-dispatch replay protection.

Feature enablement defaults to false. Both test tenants were left disabled, the helper model restored to GPT-5.4 Mini, and QA-created categories archived. Temporary API/Vite services and dedicated PostgreSQL/Redis containers were stopped; the tracked SPA callback file was restored. No production databases, infrastructure, or original checkouts were changed.

## Explorer follow-up — September 12

The admin Explorer now filters topics through the paginated conversation list/count API,
including archived categories. Selecting a conversation uses the existing full-work-area
panel so the transcript has its own full-height scroll region. The duplicate detail title,
read-only alert, and empty Agent Lab navigation button were removed. A compact locked reply
bar explains its state on hover or keyboard focus. Topic badges share the title line, with
10rem per-badge and 45% group width limits; complete names remain available on hover.

Admins can use the existing response-level Test in Agent Lab action during read-only review.
It seeds the original prompt/response, and Back to chat returns to Explorer. Filters survive
navigation. No worker cadence, tagging eligibility, provider dispatch, or retry behavior changed.

Validation:
- Real authenticated browser at localhost:8082: inline badge truncation, topic selection,
  archived-topic matches, clear filters, full transcript, blocked-composer hover state,
  seeded Agent Lab comparison, and return to Explorer verified. Used the previously
  provider-generated password-recovery conversation, with no mocked browser responses.
- 163 backend endpoint/integration tests passed, including real disposable PostgreSQL
  topic filtering/count/pagination. Temporarily removing the topic predicate made its
  regression test fail; restoration passed. No mutation remains.
- 300 frontend tests passed across admin detail/filter, conversation composable, chat,
  message actions, and Agent Lab. These protect read-only composer replacement, admin
  response handoff, URL filter clearing, and return-surface preservation. Proposed frontend
  negative mutations: restore the read-only action exclusion, remove the compact-composer
  branch, omit topic_id serialization, or return all source chats to the normal chat route.
  Those mutations were not applied to the running HMR app.
- Python lint/format passed; targeted Pyright reported zero errors and 105 existing warnings.
  Frontend ESLint, UI-system validation, and test-policy validation passed.
  Frontend type checking passed against the existing baseline (1193 known errors).
- Filter adds zero SQL round trips: one correlated EXISTS predicate in each existing list
  and count statement, no per-row fetch or write. Catalog loads once per page; assignment
  retrieval keeps the existing batches of 100. No new migrations or provider calls.

Product-design assessment: information clarity 92/100 (A): primary value/action 18/20 (A),
row scanability 23/25 (A), copy economy 19/20 (A+), non-duplication 14/15 (A), progressive
disclosure 18/20 (A). Existing SLozenge, SDropdown, SIcon, and panel patterns suffice;
no UI guidance update is needed. The locked bar is a non-editable note, not an input control.
The preview remains running for user testing. Agent Lab's default comparison model may
require choosing an available model before sending; seeding the saved response is verified.

## Catalog and product review fixes — September 12

- Adopted Meeting Purposes shared table/modal/color-picker components. Persisted strict hex colors with additive migration 0246; color-only edits preserve revision fences and completed markers. No classifier cadence, token, or retry increase.
- Fixed Explorer origin filtering, empty results and hydrated dropdown labels; added mobile section navigation and bounded catalog columns. Added a direct model-helper anchor and clearer schedule/form/status copy.
- Fixed completion trace ownership: expected GeneratorExit after terminal-payload handoff is normal, while other failures remain visible.
- Real PostgreSQL topic suite: 30 passed. Removing the color-only revision guard made the new regression fail (revision 3 instead of 2); restoring it passed. Disposable test databases were removed by fixture teardown. Migration applied to the local preview database.
- Backend agent reported quick verification passing: 11,947 unit tests, Ruff/format and Pyright. Focused streaming/trace tests also passed.
- Frontend topic/modal/pill tests passed; model-settings suite 46 passed. One initial shared-load run timed out at five seconds; isolated rerun passed. Explorer/dropdown tests 29 passed; mobile Agent Lab tests 6 passed. Typecheck passed against the existing baseline, with its nine-error improvement ratcheted. UI-system and test-policy validation passed.
- Actual authenticated localhost browser: catalog/edit modal, color picker and save, green badge persisted into Explorer, Other filter empty state, desktop and 390px mobile layouts, and model-helper deep link verified. No browser responses were mocked.

- Final real-provider Agent Lab check: GPT-5.4 Mini returned “Catalog verification complete.” in about two seconds; the UI reported 15,514 input / 8 output tokens and $0.0116715. Trace showed successful completion with no GeneratorExit failure. Agent Lab composer now uses its lane-owned model validation instead of inheriting normal-chat model availability.
- Live create/archive exposed and fixed a modal callback-contract issue: the form now emits the shared `updated` event; the catalog refreshes immediately. The temporary QA topic was archived through the UI.

- Experiment list titles now use the first saved prompt via one bulk SQL query, with a 120-character projection cap and no trace-payload hydration. Explicit titles remain authoritative. All 75 Agent Lab endpoint tests pass; targeted final Pyright reports zero errors (49 existing warnings).
- Final shared composer/Agent Lab suites: 144 passed. The simplified list-title component suite: 9 passed.

## PR review remediation - September 13

- Topic generation validates context, structured-output support, and reasoning intent before claiming conversations. Budgeted thinking is explicitly disabled to fit the unchanged 1,000-token output cap; models that cannot honor that intent block the occurrence. A later reasoning-configuration rejection before dispatch releases the claim without terminalizing the conversation or consuming its failure budget.
- Claim acquisition now releases its exact token on cancellation or a failed acknowledgment after commit, following the existing maintenance pattern. Dispatched/uncertain work remains non-replayable.
- Topics settings exclusively own creation, enablement, and cadence of the optional job. It remains registered for execution and inspection, but is excluded from mandatory catalog seeding, drift warnings, and generic activation/repair. Repair or enable it through `/api/v1/conversation-topics/settings`; extensions cannot reuse its reserved job type.
- The eligibility index moves out of 0245's transaction into a concurrent step at the start of 0246. The completed 0245 revision is the restart boundary. A valid existing index is preserved; invalid residue from an interrupted concurrent build is removed and rebuilt. This changes the upgrade path without changing the final schema or dropping completion evidence.
- New regression tests first reproduced the model, interrupted-claim, scheduler-ownership, and write-lock failures. The corrected focused suite passed 73 tests, including real PostgreSQL upgrades with a concurrent conversation writer, restart after index-build interruption, and invalid-index recovery. The Haiku test runs the real generation-parameter validation before mocked admission; no live provider calls or spend were used.
- Final broader validation: 11,931 unit tests passed (18 existing skips), 58 topic/migration/maintenance/scheduler integration tests passed, and 148 conversation endpoint tests passed. Full Ruff lint/format checks passed; Pyright reported zero errors (893 existing warnings). Unit tests used importlib import mode to avoid the local `prompts` package collision; endpoint tests ran without the integration database override because their fixture selects a separate tenant.

Post-deploy, the deploying owner should check the first selected cadence occurrence: no `worker.scheduled.catalog_drift` warning for intentionally disabled topics, no new `conversation_topics.claim_release_failed` events, and no accumulating `claimed` rows from orderly shutdowns. Confirm `conversation_topic_eligible_idx` is valid and the stored schedule matches Topics settings. A blocked helper should expose a configuration error without consuming conversations. Disable tagging if these signals fail; preserve all terminal and dispatch evidence. The prior live-browser/provider evidence above predates these fixes.
