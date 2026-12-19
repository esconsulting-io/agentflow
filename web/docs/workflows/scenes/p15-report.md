# P15 Aggregate Save and partial completion: scene report

- Branch and PR: `claude/agent-create-edit-p15-db762c`, PR [esconsulting-io/agentflow-standalone-app#42](https://github.com/esconsulting-io/agentflow-standalone-app/pull/42) against `andy-codex/agent-create-edit-integration`
- Base commit on the integration branch: `62bf263` at the red commit; gates were run on the tree merged with `138c5ad` (P06, P07, P10, P11, P17)
- Date: 2026-11-16

## Result

12 behaviors in the manifest, 12 `sdk/` tests written (one per Behavior ID), 12 passing, none failing or skipped. Eight more browser tests titled `p15/…` (seven added in review round 1) and 4 unit tests (`tests/agents-p15-aggregate-save.test.ts`) cover edges beyond the manifest.

| Gate | Command | Result |
| --- | --- | --- |
| Scene spec | `AGENTFLOW_LOCAL_TEST_PORT=5215 pnpm test:browser tests/browser/agent-create-edit/p15-aggregate-save.spec.ts` | 20 passed (12 `sdk/…` and 8 `p15/…`) |
| Full browser suite | `AGENTFLOW_LOCAL_TEST_PORT=5215 pnpm test:browser` | 736 passed, 0 failed (25.2 minutes), on the tree merged with the integration branch at `138c5ad`, after the review round 1 fixes |
| Unit | `pnpm test` | 357 passed, 0 failed (4 in `tests/agents-p15-aggregate-save.test.ts`) |
| Build | `pnpm build` | passes |
| Coverage | `node scripts/agent-scenes.mjs coverage --scene p15` | `P15  12/12 covered`, nothing missing, duplicated, misplaced, skipped, foreign or unregistered; exit 0 |
| Acorn and Vue warnings | every test collects console warnings containing `acorn-` or `[Vue warn]` and asserts none | none |

All on Node 24.15.0. No row's `e2e`, `preview`, `approval` or `manual_qa` status was changed.

**`config.agents.instructions.save-confirmation` (P09's row, held at `not_started`) now passes as its row reads.** Its test (`p09-instructions.spec.ts`) asserts that Save changes is available only while dirty and not busy, that there is no separate prompt Save in the section, and that a successful Save changes leaves Edit mode with "Changes saved." shown once and focus on Edit agent. The same holds for the other three tests P09's A8 note named (`clear`, `config.instructions.save`, and `save-rejected`'s retry).

## Red evidence

Red commit `0c941bd` holds the spec and the fixture module, with no application code.

```
AGENTFLOW_LOCAL_TEST_PORT=5215 pnpm test:browser tests/browser/agent-create-edit/p15-aggregate-save.spec.ts
  10 failed
  2 passed
```

The app connected, opened the specialist and entered Edit in every test. The ten failures were behavioral:

| Tests | Failed on |
| --- | --- |
| `busy`, `save-done`, `retry`, `confirmation-error`, `partial-retry`, `save-order` | Edit did not end after a fully successful Save changes (Edit agent never appeared). |
| `save-tab`, `partial-save` | Cancel said "Changes discarded." although Instructions or Config had been saved in this Edit. |
| `permission-changed` | A 403 was reported with the generic message; no access error. |
| `builder-text-conflict` | The partial alert did not say why Instructions was not saved. |

Two rows already passed. The mutations that prove their tests are real:

| Test | Mutation | Result |
| --- | --- | --- |
| `save-noop` | `!dirty` removed from the Save changes `:disabled` in `P08SavedDetail.vue` | fails: Save changes is enabled with nothing unsaved |
| `error` | `saveError.value = null` in place of the message assignment in `useAgentsWorkspace.ts` | fails: no alert where Save was pressed |

### Tests changed after the red commit

No assertion was weakened.

| Test | Change | Why |
| --- | --- | --- |
| `save-tab` | A `sectionSaved` helper polls for the section Save's writes before the next step. | The red version asserted the wire calls while the section Save was still running (`toBeDisabled` is also true while busy). |
| `permission-changed` | Two unused variables removed. | Left over from drafting. |
| `save-order` | Imports `matches` to find each step's index in the call list. | The red version compared paths, which cannot tell the two prompt saves apart. |
| `builder-text-conflict` | Goes to Instructions before asserting; asserts the alert text there (`conflictHere`), exactly two alerts, no "Go to" button, the conflict note's text for a partial Save, and no "Nothing was saved" anywhere. A forced click on Save config was removed. | A Config section Save is not blocked by the instructions conflict, so the forced click asserted something no row says. The rest was added with fixes (below). |
| `busy` | Ends with focus on Edit agent. | Added with the focus fix for a second press on the busy button. |
| `save-done` | Asserts the polite status announcement "Changes saved and confirmed by AgentFlow." | Coordinator condition: the confirmation must be announced and still visible in read mode. |
| `confirmation-error` | New block: a Save that stops at the read-back of an earlier unconfirmed save names no step. | Added with the fix (below). |
| `p15/a Save that fails in the leave dialog…` | New test. | Added with the focus fix (below). |

## What was built

Header **Save changes** now ends Edit when the whole sequence succeeds; a section Save stays in Edit; the leave dialog's Save goes on to its destination. A partial, refused or unconfirmed Save keeps Edit open.

- `src/lib/agents/aggregate-save.ts`: the aggregate order (`builder`, `instructions`, `config`); `dueDomains` (which domains a Save is about to send); `accessDenied` and `refusalStatus` (a 403 anywhere in the error's cause chain); `instructionsConflict`; `savedLabels` (what Cancel names as already saved).
- `src/composables/useAgentsWorkspace.ts`:
  - `save()` ends Edit after a confirmed header Save, unless a leave guard still holds work for Edit.
  - `saveOutcomeMessage` gained: an access message for a 403 (nothing saved, and after an earlier step was saved); unconfirmed messages that name the step that could not be confirmed and the steps not yet sent; the instructions conflict as the reason in a partial Save.
  - The conflict message is reworded when the user moves to Instructions, where the section states the conflict beside Reload instructions, and "Go to Instructions" is not offered there.
  - Cancel names the sections this Edit already saved ("Draft changes discarded. Instructions were already saved.").
  - Focus: back to the pressed control when the Save failed; to the next usable button when that control is then disabled (the leave dialog's Save after it finds a conflict); to Edit agent when Edit ended and focus was left on the page or a container.
- `tests/fixtures/sdk/aggregate-save.ts`: matchers for the three steps and their confirming reads, and `instructionsChangeWithBuilderSave` (the saved instruction text changes as the builder's save is applied). No new endpoint: the steps are answered by the instructions, prompt-builder and config domains.
- No P15 component was needed: `P15AggregateSave.vue` and `scenes/p15.ts` are unchanged.

SDK methods are those P08, P09 and P10 already use. Wire steps, in order: `PUT …/prompts/config` (block IDs), `PUT …/prompts/config` (the `instructions` block mutation, after re-reading the prompt), `PATCH /api/v1/agent/{root}/subagents/{id}`, each followed by its confirming read.

### Fixes found while building, each with a committed test that fails without it

| Fix | Test |
| --- | --- |
| A second press on the busy Save changes left focus on the split-layout container after Edit ended. | `sdk/config.agents.edit.busy`; `sdk/config.agents.instructions.save-confirmation` (P09) |
| A Save refused in the leave dialog put focus back on its Save changes, which a later render disabled, dropping focus to `<body>`. | `p09/Save changes in the leave dialog that discovers the conflict…` (failed until fixed); `p15/a Save that fails in the leave dialog…` |
| "Go to Instructions" was offered on Instructions itself. | `sdk/config.agents.edit.builder-text-conflict` |
| A Save that stopped at the read-back of an earlier unconfirmed save named a step it had not sent. | `sdk/config.agents.edit.confirmation-error` |
| P09's conflict note said "Nothing was saved." after Prompt Builder had been saved by the same Save. | `sdk/config.agents.edit.builder-text-conflict` |

Mutation checks for the two tests added after red:

| Test | Mutation | Result |
| --- | --- | --- |
| `confirmation-error` (read-back block) | the Save's message is always given the due domains | fails: the alert names Config instead of the generic "Couldn’t confirm the save…" |
| `p15/a Save that fails in the leave dialog…` | `restoreFocus` not called after a Save | fails: the dialog's Save changes is not focused |

### Self-grade (Acorn `grading.md`)

Screenshots at 1440×900 and 390×844 of: clean, dirty, saving, partial save, retry (saved), unconfirmed, permission changed, conflict (on Config and on Instructions), Cancel after a partial save. In every state the alert and the focused control were in view and there was no horizontal overflow.

| Finding | Action |
| --- | --- |
| On Instructions the page alert ("Couldn’t save Instructions") and the conflict note ("Your instructions weren’t saved") said the same thing twice. | Fixed: after a partial Save the note states only the conflict and its way out. |
| While a Save runs, focus is on `<body>` (the pressed button is disabled). It is restored when the Save ends. | Fixed in review round 1 for the header's Save changes; the section Save and the leave dialog's Save are a follow-up. |
| At 390px the header breadcrumb wraps and the three actions stack. | Known Acorn gap (SurfaceHeader, already in the README table). |

## Definition problems and SDK gaps

- `config.agents.edit.save-done` and `config.agents.instructions.save-confirmation`: both say Edit ends after a successful Save; P08 had kept Edit open as a placeholder. Implemented as the rows read.
- `config.agents.edit.save-tab` and `save-done` together put two Save buttons in the header in Edit ("Save changes" and "Save config"/"Save instructions"). Kept: they are two commands with different results (one stays in Edit and saves one section, the other saves everything and ends Edit), and each row requires its own.
- `config.agents.edit.permission-changed`: the row asks for "an access error" and names no recovery. The message says so and the draft stays; Save can be pressed again. No "check access" action was added: re-reading the catalog would drop the drafts, and the access variants are P16's.
- `config.agents.edit.builder-text-conflict`: after Prompt Builder is saved and Instructions conflicts, later Saves are refused before sending anything until Reload instructions. A Config section Save is not blocked by it; no row says it should be.
- No SDK gap. No wire shape was invented.
- Core differences: none found for these rows. P09's fixture does not check Core's selection rule on the instruction text's save (`promptSelectionError` exists in the prompt-builder fixture and is applied to the builder's save only). Not changed: it is P09's fixture.

## Coverage limits

- A response that arrives after the user switched agent or workspace cannot be driven through the page: navigation and Change workspace do nothing while a Save is busy (the latter now has a test). The guard (`route.value.agentId !== id`) is in `save()` and is not exercised by a browser test.
- The branch where a leave guard blocks `done`, so a confirmed Save changes keeps Edit open, has no test: no merged scene registers such a guard for a state a successful Save leaves behind.
- `permission-changed` is exercised with 403 on each of the three steps, alone and after an earlier step was saved. 401 and a 403 on a confirming read are not.
- Unconfirmed is exercised per step with the write accepted and its read failing, with the write not applied, and with the later read-back failing. A lost response on the builder step followed by a different person's save is not.
- Phone width was graded from screenshots; the spec's assertions run at the default viewport.

## Changes outside owned files

Approved by the coordinator before editing (rows `config.agents.edit.save-done` and `config.agents.instructions.save-confirmation`).

**`tests/browser/agent-create-edit/helpers.ts`** (shared): two helpers added, nothing else changed. `expectSavedAndRead(page)`: Edit agent is visible and there is no Save changes. `expectSavedAndEditAgain(page)`: the same, then Edit agent is pressed and "No unsaved changes" is awaited.

**Earlier specs.** Every change replaces the wait for the in-Edit status "No unsaved changes" after a header Save changes with the helper, and re-enters Edit where the test goes on editing. No assertion on wire calls, order, counts, saved values or reload was removed or loosened. Message assertions did change in three places, each because a P15 row changes the message; they are listed below the table. `git diff --stat` for these files against the merge commit:

```
 tests/browser/agent-create-edit/helpers.ts         | 15 ++++++
 .../agent-create-edit/p02-identity-model.spec.ts   | 16 +++---
 .../agent-create-edit/p04-reflection.spec.ts       |  4 +-
 .../agent-create-edit/p05-starting-prompts.spec.ts |  4 +-
 .../agent-create-edit/p08-saved-detail.spec.ts     | 10 ++--
 .../agent-create-edit/p09-instructions.spec.ts     | 30 +++++------
 .../agent-create-edit/p10-prompt-builder.spec.ts   | 60 +++++++++++-----------
 .../agent-create-edit/p14-relationships.spec.ts    | 10 ++--
 .../agent-create-edit/p11-prompt-block.spec.ts     | 21 +++++-----
 tests/browser/agents-sdk.spec.ts                   |  2 +-
```

| Spec | Tests changed | What changed |
| --- | --- | --- |
| `p02-identity-model` | 27: 22 through the local `save()` helper alone (one line), 3 through `saveAgain()` (one line), and direct edits in `a second Save … still saves` (re-enter Edit), `a blank specialist name…` (wait), `a confirmed save is said on the page until the next change` (waits and re-entry) | Import; `save()` uses `expectSavedAndEditAgain`; `saveAgain()` and two direct waits use `expectSavedAndRead`. |
| `p04-reflection` | 11, all through the local `save()` helper | Import; `save()` uses `expectSavedAndEditAgain`. |
| `p05-starting-prompts` | 1: `an incomplete prompt refuses the whole Save…` | Import; the final wait. |
| `p08-saved-detail` | 2: `edit.tab-drafts`, `edit.background-refresh` | Import; waits. In `tab-drafts` the focus assertion after Save changes moved from Cancel to Edit agent (Edit has ended), then Edit is entered again. |
| `p09-instructions` | 6: `block-collapse`, `clear`, `save-confirmation`, `config.instructions.save`, `conflict-recover`, `save-rejected` | Import; waits; the `leaveEdit` comment. In `save-confirmation`, `clear` and `config.instructions.save` (its Save changes case) the test no longer leaves Edit with Cancel: it asserts that Edit ended (condition b), with focus on Edit agent and "Changes saved." visible in `save-confirmation`. Their read-mode assertions of the saved text are unchanged. |
| `p14-relationships` | 4: `an unconfirmed parent change does not block saving an unrelated Config draft`, `removing the parent a specialist is addressed under…`, `an unconfirmed change that moved the specialist's address does not block a Config save`, `parents cannot be changed while a Config save is in flight…` | Import; waits, with re-entry in three of them. |
| `p11-prompt-block` (after PR 41 merged) | 23: 22 through the local `save()` helper, and `a save whose confirming read failed is not sent twice…` directly | Import; `save()` uses `expectSavedAndRead` and then the spec's own `reopen(page)`, with a flag to skip the re-entry. `create-fixed` and `prompt.edit` assert "Changes saved." in the saved view before entering Edit again (the notice belongs to the saved view now); `prompt.edit` and the confirming-read test open the block's details again after re-entry before reading its field. |
| `p10-prompt-builder` | 21: `return-dirty`, `return-saved`, `include`, `remove`, `reorder`, `duplicate`, `placement`, `drag-drop`, `preview`, `save`, `save-error`, `busy`, `save-conflict`, `save-confirmation-error`, `host-controls`, and 6 `p10/…` tests | Import; waits; `reopen(page)` (the spec's own helper) where the test goes on in the builder, and one `view(page, "Preview").click()` in `preview` because the builder opens on Build after Edit is entered again. In `return-saved` the assertion that Cancel is visible after Save changes became `expectSavedAndRead` plus re-entry. |

**Edits that are not a wait or a re-entry**, each required by a P15 row. The first, third and fourth change a message assertion:

| Test | Edit | Row |
| --- | --- | --- |
| `p10` `sdk/config.agents.prompt.host-controls` | After a section Save of the builder and a further draft, Cancel's message is expected as "Draft changes discarded. Prompt Builder changes were already saved." instead of "Changes discarded." | `config.agents.edit.save-tab` and `partial-save`: Cancel must not claim to undo a write that was accepted, and names what was saved. |
| `agents-sdk.spec.ts` `a failed SDK save retains its draft and a retry confirms the accepted value` | The test fails its save with a 403; the alert is expected as "Couldn’t save changes. You don’t have permission to change this agent, so nothing was saved. Your unsaved changes are still available." instead of the generic message. | `config.agents.edit.permission-changed`: a rejected write is reported with an access error. |
| `agent-scene-seams.spec.ts` (foundation’s seam spec; approved by the coordinator) lines 254, 259, 262 | The rejected-partial message gains its next action: "Saved Instructions. Couldn’t save Config; those changes are still available. Save again to retry." Only the suffix was appended. | `config.agents.edit.partial-save`: "the failed change available to retry" (review F6). |
| `p08` `sdk/config.agents.edit.tab-drafts` | Focus after Save changes is expected on Edit agent, not Cancel. | `config.agents.edit.save-done`: Edit has ended, so Cancel is gone. |

`p03`, `p06`, `p07`, `p12`, `p13`, `p16`, `p17` and the other top-level specs needed no change. P11 changed no P10 case in a way that needed a further edit: the one P10 line both branches touched (`prompt.duplicate`) keeps P11's assertion and this branch's wait.

**`src/components/agents/edit/P09Instructions.vue`** (P09's, edited on the coordinator's instruction): one computed, `savedBeforeConflict`, and the conflict note's text. After a partial Save the note reads "The saved instructions changed after you started editing. Reloading replaces your draft."; otherwise it is unchanged ("… Nothing was saved. Reloading replaces your draft."). Test: `sdk/config.agents.edit.builder-text-conflict`.

**`src/composables/useAgentsWorkspace.ts`**: P15 may change it after P08; the changes are listed under What was built.

`docs/behaviors.json`, `PROJECT_PLAN.md`, `AgentsWorkspace.vue`, and P10's and P11's files were not edited.

**`src/components/agents/edit/P08SavedDetail.vue`** (P08's, edited for review F4 and for focus recovery):
- Save changes is no longer natively `disabled` while its own Save runs. Acorn's `loading` state marks it `aria-busy` and `aria-disabled` and ignores presses, so focus stays on the pressed button. Test: `p15/the workspace cannot be changed while a Save is pending…`.
- Its focus-recovery watcher treats focus on a non-interactive container as lost (a press on a control that is disabled while busy gives focus to the nearest focusable ancestor). Test: `sdk/config.agents.edit.busy`, and `save-confirmation` in P09's spec.

## Review round 1 (at `5ff456c`)

| # | Outcome |
| --- | --- |
| F1 | Fixed. A Save refused by Config validation is said where Save was pressed ("Enter an agent name in Config. Nothing was saved. Your unsaved changes are still available."), offers "Go to Name", is announced, and replaces any earlier alert; nothing is written. On arriving at Config the field states the reason. Every Save now clears the last one's messages before it validates. Tests: `p15/a Save that Config's validation refuses is said where Save was pressed…` (from Instructions and from Tools) and `p15/a validation refusal replaces the alert of an earlier Save`. |
| F2 | Kept scoped, comment fixed. The row says "stop the remaining aggregate save until explicit reload resolves it": Save changes is refused from every section while the conflict stands, which the row test asserts. A section Save is its own command (`save-tab`), and Save config is the only way to save Config without discarding the text draft, so it is not blocked. `p15/while the instructions conflict stands, Save instructions is refused and Save config saves Config alone` pins both. The forced press in the red version asserted that Save config writes nothing; that was my misreading of the row, not behavior a row requires. |
| F3 | Report corrected (above). |
| F4 | Fixed for header Save changes (above). The section Save and the leave dialog's Save are rendered in `AgentsWorkspace.vue`, which this scene may not edit: while those run, focus is still on `<body>` and is restored afterwards. Follow-up. |
| F5 | Fixed. Cancel uses the alerts' names: "Prompt Builder changes", "Instructions", "Config changes" … "were already saved." With the other scenes' labels ("Parent agents", "Skill assignments", "Tool approval settings") it still reads as one sentence: "Draft changes discarded. Config changes and Parent agents were already saved." Changed expectations: `p10` `prompt.host-controls` ("… Prompt Builder changes were already saved."), this scene's `save-tab` and `partial-save`, and the `savedLabels` unit test. No P12, P14 or P17 expectation changed. |
| F6 | Fixed. "…those changes are still available. Save again to retry." The access and conflict variants keep their own wording: retrying is not their next action (the conflict's is Reload instructions, beside it). |
| F7 | Fixed. Cancel after a read-back, when the Save had never sent another section's drafts, says "Your earlier save was applied. Your other draft changes were discarded. Prompt Builder changes were already saved." Test: `p15/Cancel after an unconfirmed step says the other drafts were discarded…`. |
| F8 | The Edit-agent query is gone from the composable: the header's own watcher (with its own ref) recovers focus. `restoreFocus` still looks for the next usable button in the pressed control's `footer` (a plain element, the leave dialog's); moving that behind a ref needs `AgentsWorkspace.vue`. Follow-up. The Name field selector the composable already used is now one constant. |
| F9 | `:350`, `:365`, `:503`: `p15/what a Save or a Cancel said does not outlive the next one…`. `:391`: `p15/a conflict found by a Save pressed on Instructions offers no way to Instructions`. `:404` (a leave guard that blocks `done` keeps Edit open after a confirmed Save) is still untested: the only merged guard that blocks `done` is P11's new-block form, which is a modal dialog, so Save changes cannot be pressed while it holds work; the probe scene's guards never block `done`. |

Probes the reviewer could not run:
- **Scope change while a Save is pending:** not possible; Change workspace does nothing while the Save is out, and the Save finishes once. Test: `p15/the workspace cannot be changed while a Save is pending, and the Save finishes once`.
- **Save while P17's delete is unconfirmed:** already covered by `p17/while a delete is unconfirmed, Save changes writes nothing until the delete is checked`, which passes unchanged on this tree: the Save is refused before anything is sent, and is sent once the check finds the agent still listed.

Second self-grade, from screenshots at 1440×900, 1024×768 and 390×844 of eleven states (the ten of the first pass and the validation refusal). In every state at every size the alert and the focused control were in view and there was no horizontal overflow; while the header Save is pending, focus is on Save changes.

| Group (weight) | Score | Deductions |
| --- | --- | --- |
| Visual design (25%) | 91 | Confirmation is plain text because InlineAlert has no success tone (Acorn). At 390 the header wraps (Acorn). |
| Workflow (20%) | 89 | Two Save commands in the header in Edit; focus is on the page while a section Save or the leave dialog's Save runs (host file). |
| Components and composition (25%) | 94 | The leave dialog's focus recovery reaches into its footer from the composable (host file). |
| Layout (20%) | 89 | Three header actions stack at 390; SurfaceHeader caps actions at half width (Acorn). |
| Information clarity (10%) | 90 | On Instructions a partial Save with a conflict shows two alerts, one for what was saved and one for the conflict. |

Weighted: 90.9%. Project checks: error states with a recovery action now pass (F1); the others pass or do not apply. These are my own scores; the reviewer's stand over them.

## Not connected verification

These results are local, from the real app and the installed SDK 2.2.23 against synthetic Auth0 and Core boundaries. Nothing here was verified against a connected Core, and no registry status was advanced.

## Follow-ups

- Foundation (`AgentsWorkspace.vue`): the section Save and the leave dialog's Save are natively `disabled` while they run, so focus is on `<body>` until the Save ends. The header's Save changes now uses Acorn's loading state instead; the same change there needs that file.
- P09: check the instruction text's save against Core's selection rule in the fixture, as the builder's save is.
- P16: a way to recover from a lost permission (re-read access without losing the draft), if a row asks for one.
- The P08, P09 and P10 reports record Save changes as staying in Edit (P08's placeholder); they are left as written, and this report supersedes them on that point.

## Acorn gaps

None new. The SurfaceHeader wrap at 390px (already in the README table) is the only Acorn limit visible in P15's states.
