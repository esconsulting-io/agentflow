# P12 Existing resource assignments and recovery: scene report

- Branch and PR: `claude/agent-create-edit-p12-a1c6fc`, PR against `andy-codex/agent-create-edit-integration` (number in the PR itself)
- Base commit on the integration branch: `d81ad19`
- Date: 2026-11-14

## Result

54 behaviors in the manifest, 54 tests written, 54 passing, 0 failing, 0 skipped. Three extra browser tests (`p12/…`) and ten unit tests (`p12/…`) also pass.

| Gate | Command | Result |
| --- | --- | --- |
| Unit | `pnpm test` | 232 passed, 0 failed |
| Build | `pnpm build` | passes |
| Browser, full | `AGENTFLOW_LOCAL_TEST_PORT=5212 pnpm test:browser` | 461 passed, 0 failed at `8910817`. The one later commit changes only how the screen-reader announcement is worded and this line; after it the P12 spec was re-run alone (57 passed) and CI runs the full suite |
| Coverage | `node scripts/agent-scenes.mjs coverage --scene p12` | `P12 54/54 covered`, exit 0 |
| Acorn warnings | `acornWarnings(page)` asserted empty in all 54 tests and the three extras | none |
| Registry status | `git diff d81ad19 -- docs/behaviors.json` | no change |

Screens were rendered at 1440×900 and 390×844 (main-agent tools in read mode and Edit, the Add picker, a refused change, an unconfirmed change, the reconciled state, the bulk menu, the Remove all confirmation, an empty section, an unavailable and a missing assignment, and a failed load) and checked against Acorn `grading.md`. My own estimate is about 91%; it is not the reviewer's grade. The deductions I expect are listed under "Follow-ups" (the repeated section heading on three pages, and the assigned table scrolling sideways at 390).

## Red evidence

Red commit `6b98262`: the spec, the wire handlers in `tests/fixtures/sdk/resources.ts` and `tests/agents-p12-resources.test.ts`, with no application change.

```
AGENTFLOW_LOCAL_TEST_PORT=5212 npx playwright test --config playwright.local.config.ts \
  tests/browser/agent-create-edit/p12-resource-assignments.spec.ts --reporter=line
  54 failed
node --experimental-strip-types --test tests/agents-p12-resources.test.ts
  tests 10, pass 0, fail 10
```

All 54 failed because the immediate-assignment UI did not exist. 53 failed at the first thing every test waits for, the assignment panel's own heading (`getByRole('main').getByRole('heading', { name: 'Tools', exact: true, level: 3 })` and the same for the other types); `tool-error` failed at its "Couldn’t load tools." message. That is one shared first assertion rather than 54 different ones: the old page had no heading, picker, row controls or alerts for any of these behaviors to reach. No test failed on a compile error, an import, a fixture gap or an unimplemented synthetic endpoint.

### Test changes after the red commit

The red tests were written against Acorn ResourceAssignment's `drawer` surface. The first green run showed that a modal drawer hides the page behind it, so a refused assignment's alert was invisible while the picker was open. The picker was changed to the non-modal `compact` surface, and the tests' way of reaching the picker changed with it. No expected outcome, wire assertion or read-back was removed.

| Change | Reason |
| --- | --- |
| Picker locators: `dialog "Select <type>"` with checkboxes became `dialog "Search <type>"` with a `combobox` and `option`s; `check()` became `click()`; checked/enabled became `aria-selected` / `aria-disabled`; "Close" became Escape; "No matching resources." became "No matching options."; category headings are read as `group` names | The `compact` surface has different roles and wording |
| `chooser.cancel` dismisses with Escape and with a click outside, instead of Close and Escape | `compact` has no Close button |
| `search-add.clear` uses the picker's own "Clear search" button | It exists on `compact` |
| `tool-busy`: while the write is pending the picker shows "Saving…" with no options, instead of disabled checkboxes; the test also checks the other Remove button and Bulk actions are disabled | `status: "loading"` on `compact` replaces the list |
| Category list is `["Calendar", "Email", "Other"]` (was two) | Uncategorised tools read as part of the last category, so they get an "Other" heading |
| Titles: Artifacts and Knowledge Bases (were "Artifact types", "Knowledge bases"); the empty heading follows the title | The title is now the navigation label, so each page has one name |
| "Try again", "Reload …" and "Retry loading tools" are found in `main`, not inside `role="alert"` | InlineAlert puts `role="alert"` on its message only; its actions are a sibling |
| `read-only` closes each details Panel with its "Close resource details" button, not Escape | Escape closes the scene Panel only when focus is inside it, and P13's heading is not there yet |
| `tool-approval-draft`: after Cancel the test waits for "Edit agent" instead of clicking Discard | The header Cancel discards without a dialog; my test was wrong |
| Section links use `a[href*="/config?"]` | `/config` also matched `/configuration/…`; my locator was wrong |
| 19 one-line tests got an `/* asserts in addOne */` style comment | The coverage checker needs it for a test whose assertions are in a helper (amended into the red commit before any implementation was committed) |

## What was built

**Model.** On a saved agent, assignment is an immediate write, not an edit-session draft. Choosing an item in the Add picker, or Remove on a row, saves at once; there is no staged selection and no Apply. `scenes/p12.ts` therefore registers nothing for the aggregate Save, the create request or the Config form. Config and Instructions drafts are untouched by an assignment, and Cancel does not undo one.

**Components.**
- `edit/P12Assignments.vue`: the assignment view for one section. Acorn `ResourceAssignment` (surface `compact`) supplies the title, the Add picker with search and categories, the assigned-rows search and the assigned table. Around it: an `InlineAlert` for a refused, part-saved or unconfirmed change with "Try again" or "Reload <type>"; a `Menu` "Bulk actions" (Add all, Remove all); a `ConfirmationDialog` before Remove all; a `Skeleton` while loading; an `InlineAlert` with "Retry loading <type>" when the catalogs cannot be read. Each row has a "View" button (named `View <name> details`); the main agent's tools have an Approval column with a `Switch` and its state in words (text only outside Edit).
- `AgentResourcesCollection.vue` and `AgentResourcesSection.vue` are now thin wrappers around it, so `AgentsWorkspace.vue` did not change. `edit/P12ResourceAssignments.vue` renders the slot in `detail-resources` and nothing in `assignments-dialog`: the Manage assignments dialog is no longer reachable.
- No app-owned styling was added. No CSS file changed.

**Repository** (`src/lib/agents/resources.ts`), every write through `context.writer().send` and confirmed by a read:

| Operation | SDK 2.2.23 calls | Used for |
| --- | --- | --- |
| `resources` | `get_config` / `subagents.retrieve_config`, `tools.catalog`, `skills.list`, `artifacts.list_types`, `knowledge_bases.list`, `settings.list_guardrails`, and for the main agent `agents.tools.list` | Every read |
| `saveResources` | `agents.update` / `agents.subagents.update` with one ID list | Skills, artifact types, knowledge bases |
| `changeTools` | Specialist: one `subagents.update({ tool_ids })`. Main agent: one `agents.update({ tool_ids })` per changed tool, adds then removes, then one read | Tools |
| `setGuardrails` | `agents.guardrails.assign` per new ID, then `agents.guardrails.detach` per removed ID, then a read | Guardrails |
| `setToolApproval` | `agents.tools.set_approval`, confirmed with `agents.tools.list` | Main agent per-tool approval |
| `assignGuardrail`, `detachGuardrail` | `agents.guardrails.assign` / `detach` | The single-ID operations the foundation declared |

All assignment writes for one agent share one queue, and a tool with a change in flight cannot be changed again until it settles. Outcomes: a refusal before anything was accepted passes through as a rejection; a failure after an accepted write, a failed confirming read, or a read that disagrees is `WriteUnconfirmedError`, carrying the saved state as `observed` when a read succeeded. A missing catalog record is named by type ("Unavailable tool"), never by ID.

**Recovery in the view.**
- Refused: the list stays as saved, the alert says nothing was saved, "Try again" sends the same IDs to the same agent.
- Unconfirmed with nothing read back: the previous display stays, every assignment control is disabled, and the only action is "Reload <type>". The reload reads first; if the change is there it says so and sends nothing; if not, "Try again" sends only what is still missing.
- Part saved (guardrails, or a read that disagrees): the list shows what is saved now, with "Try again" for the rest.
- A result that arrives after the user moved to another agent is ignored there; the agent it belongs to shows it when reopened.

**Wire fixture** (`tests/fixtures/sdk/resources.ts`): `GET /api/v1/agent/{root}/tools` (assigned tools with `requires_approval`), `PUT /api/v1/agent/{root}/tools/{tool}/approval` (answers `{ requires_approval }`), `PUT` and `DELETE /api/v1/agents/{id}/guardrails/{guardrail}` (answer `{ message }`), and a `patch` hook that rejects an assignment field that is not a list of ID strings. `toolApprovals(state)` seeds per-tool approval.

## Definition problems and SDK gaps

- `config.agents.resources.tool-main-queue`, `add-tool`, `remove-tool`, `bulk-add-tool`, `bulk-remove-tool`: the catalog describes main-agent tool assignment as a write per tool. SDK 2.2.23 has no method that assigns one catalog tool to a root agent (`agents.tools` has create, delete, enable, approval and assignment config; `assign_tool` / `unassign_tool` exist only under `agents.subagents`). I send `agents.update(id, { tool_ids })` once per changed tool, in order. Each request is a complete list, so it is a snapshot per step, not a per-tool route.
- `config.agents.resources.tool-main-queue`: while a write is pending every assignment control of the section is disabled, so a user cannot start a second tool change from the screen. The queue and the per-tool guard are in the repository and are proven by unit tests; the browser test proves the serialized per-tool writes of one bulk change, the single read after the last write, and that a second activation sends nothing.
- `config.agents.resources.tool-busy`: ResourceAssignment cannot disable one row or one option. All assignment controls are disabled while saving, not only that tool's.
- `config.agents.resources.eligibility`: "Already assigned items are excluded." The Acorn picker is a membership list: an assigned item is listed as selected, and choosing it again removes it. It cannot be added twice. Items that cannot be assigned here are left out entirely.
- `config.agents.resources.tool-search`, `search-add`: "grouped by category". The assigned table has no group rows, so assigned tools are ordered by category. In the picker only tools and knowledge bases have a category in SDK 2.2.23; skills, artifact types and guardrails are listed flat.
- `config.agents.resources.tool-approval-draft`: "per-tool approval is disabled" in creation and for specialists. I render no per-tool approval control there, rather than a control that can never be enabled. P02's Config helper text for a specialist says "Approval for individual tools is set on Tools.", which is only true for the main agent. That sentence needs a decision.
- `config.agents.resources.bulk-remove-*`: I added a confirmation before Remove all, which the rows do not mention, because it removes every assignment at once and some may not be addable again.
- `config.agents.resources.tool-main-partial` and `guardrail-partial` ask for different recoveries, and I followed each: tools keep the previous display until the user reloads; guardrails are reloaded at once.
- `config.agents.resources.tool-error`, `loading`: the five catalogs are read together by `loadResources` in `useAgentsWorkspace.ts`, so one failing catalog shows the error on all five sections. Reading per section needs a change in that file.
- `config.agents.resources.read-only`, `tool-identity`: details for tools, knowledge bases and guardrails open P13's companion Panel (`owner: "P13"`, subject agreed in the shared notes). Until P13 merges that Panel has no content.
- `config.agents.resources.bulk-add-kb` condition (knowledge bases only when the feature is enabled): no feature flag is read here; that is P16.
- Guardrail assignment state is read from the agent config's `guardrail_ids`. `agents.guardrails.list` is not called.

## Coverage limits

- Agent type: every add, remove and bulk row runs for the specialist and the main agent. System agents, viewers, inherited and unrelated scopes are not exercised (P16).
- Scope: "unavailable" is exercised as `available_in_catalog: false` at tenant scope only. HQ, organization and account wording was not rendered with a real scope path.
- Preview mode has one extra test (Remove on tools). The other preview paths share the same code with `saveResources` only.
- Stale catalog reads are the workspace's (P08's composable) and are not retested here. `agent-switch` covers a late write result.
- The queue's behavior with two changes started at the same moment is covered at repository level only.
- Rendered checks were Chromium only.

## Changes outside owned files

Existing assertions that named the old Manage assignments dialog or the old "Assigned tools" heading. Only those assertions changed.

| File | Change |
| --- | --- |
| `tests/browser/agent-create-edit/p08-saved-detail.spec.ts` | `goSection` waits for the `h3` "Tools"; `assignCalendarTool` adds the tool through the Add picker instead of the dialog; six "Calendar lookup" heading checks became a row-header check in the "Selected Tools" table; `baseline.loading` checks the Add button instead of "Manage assignments"; `nested-cancel` dismisses the Add picker with Escape instead of cancelling the dialog (there is no staged selection to drop); the failed-read check expects "Couldn’t load tools." |
| `tests/browser/agent-create-edit/p02-identity-model.spec.ts` | `approval-distinction`: the Tools page is recognised by the `h3` "Tools" instead of "Assigned tools" |
| `tests/browser/agents-sdk-behaviors.spec.ts` | `deep-link.open` waits for the `h3` "Tools" (2 places); `detail.section.*` takes the first heading with the section's name, because Tools, Knowledge Bases and Guardrails now show it twice |
| `tests/browser/agents.spec.ts` | `deep-link.open` and the retry test wait for the `h3` "Tools" (3 places); `detail.section.*` takes the first matching heading; the assignment test removes "Send email" with its row's Remove instead of the dialog; the failed-load test expects "Couldn’t load tools." and "Retry loading tools" |

No other shared file changed. `AgentsWorkspace.vue`, `useAgentsWorkspace.ts`, `registry.ts`, `operations.ts`, `edit-session.ts`, `agents.css`, `docs/behaviors.json` and `PROJECT_PLAN.md` are untouched. `tests/browser/agent-scene-seams.spec.ts` and `tests/browser/agent-resource-details.spec.ts` pass unchanged.

## Review round 1 (design 78%, adversarial: 2 confirmed and 1 plausible Medium)

Everything above describes the PR as first opened (`16bc1cd`). This section is what changed after the first design grade and adversarial review. Where it differs from the text above, this section is current.

Gates after this round, before the rebase onto P09, P13 and P14: `pnpm test` 236 passed; `pnpm build` passes; `AGENTFLOW_LOCAL_TEST_PORT=5212 pnpm test:browser` 472 passed, 0 failed; coverage `P12 54/54`; the P12 spec now has 54 behavior tests and 14 `p12/` extras, and `tests/agents-p12-resources.test.ts` has 14.

**Adversarial findings**

| Finding | Fix |
| --- | --- |
| A1: "Try again" replayed a remembered full list and removed items the user never touched | A retry is now the add/remove of the refused change. It is applied to the current list, and when the list already shows it the notice goes and nothing is sent. Browser test: "Try again repeats only the refused change…" |
| A2: a change wrote the page's full list over assignments saved elsewhere since load | New repository operation `changeResources(id, section, { add, remove })`, used for all five types: the list is computed from the read made inside the agent's queue. Browser test for skills (PATCH body) and guardrails (only a PUT), and a unit test |
| A3: `knowledge_bases.list()` defaults to available-only and 100 rows | The read asks for `include_unavailable: true` and pages by 100 until a short page. Checked the other reads in SDK 2.2.23: `tools.catalog`, `skills.list`, `artifacts.list_types`, `settings.list_guardrails` and `agents.tools.list` have no paging; they already pass `include_disabled: true`. The fixture now honours `include_disabled`, `include_unavailable`, `limit` and `offset`, so dropping one loses rows in a unit test (130 knowledge bases; a disabled tool; a scope-unavailable skill). `create.ts` line 113 (P01) still calls `knowledge_bases.list()` with the defaults: not mine to change, listed below |
| A4: one failing catalog blanked all five sections | The read settles per catalog. The failed section shows its own error and "Retry loading <type>"; its count comes from the saved IDs; the other four work |
| A5: read mode had no Reload after an unconfirmed write | The notice keeps "Reload <type>" outside Edit |
| A6, A7: missing tests | Added: approval switched off, the announcement text, notice reset on agent switch, the Remove all "can't be added again" count, tool name precedence, eligibility, fixture parameters, and "View <name> details" for all five types, both agents, read mode and Edit |
| A8 | `docs/workflows/scenes/README.md`: a section on immediate writes and six Acorn gap rows (additive, approved). The artifacts section is titled "Artifact types" again, so its empty heading says "No artifact types assigned" |

**Design items**

- 1: `scene.noteImmediateSave?.(label)` is called after each confirmed assignment or approval change; its test waits for the P14 rebase. The description says "Adding or removing saves immediately. Save changes and Cancel don’t apply here.", and a status line says "Saving…" then "Saved. Added <name>."
- 2: the Details column is gone. "View" is in the row's actions. The row name cannot be a control and the actions column is 8rem, so in Edit View wraps above Remove; at 390 the table is the component's own minimum width and Remove is reached by scrolling it sideways (Acorn gap, in the README).
- 3: a refused or unconfirmed change closes the picker and focuses "Try again" or "Reload", which brings the notice into view; a save that completes after its control lost focus puts focus on the section title.
- 6: Bulk actions is before the list, hidden while the list is filtered or the catalog is empty; the confirm buttons are destructive.
- 7, 8, 9: the status line; the refusal names its cause (no permission, changed since load, not accepted, or the local reason); an empty catalog says "No <type> available to add."
- 10: `P01Assignment.vue` shows "Unavailable item" instead of a raw ID and imports the watcher from `edit/P12Suppression.ts`. The compact surface is kept: the drawer hides the notice for a refused choice.
- 11: ruled out by the `remove-*` rows (Remove removes with no confirmation). Instead the row of an unavailable or missing item says "· can’t be added back" in its secondary text before Remove is pressed, and the Remove all dialog keeps its count of such items.
- 15: the notice is the one owner of the unconfirmed state. The controls stay in place and disabled, as `tool-busy`, `confirmation-error` and `tool-approval-confirm` say; the picker only says "Unavailable until the reload above."
- 5: done with the approved host edit (`AgentsWorkspace.vue` line 354 uses `isResource`). Every resource section now has exactly one heading with its name, including while loading and after a failed read, where `P12Assignments.vue` renders the title itself. A test covers all five sections in those states.
- Not done, component limits: 12, 13 and the empty-state copy in 14.

**Further changes outside owned files in this round**

| File | Change |
| --- | --- |
| `src/components/agents/create/P01Assignment.vue` | "Unavailable item" / "No longer in the catalog" instead of `Unavailable (<id>)`; the suppression watcher is imported from `edit/P12Suppression.ts` (approved) |
| `docs/workflows/scenes/README.md` | The immediate-writes section and six gap rows (approved) |
| `tests/browser/agent-create-edit/p08-saved-detail.spec.ts` | `baseline.loading`: with only the tools catalog failing, the Tools count is the saved number ("Tools 1") instead of the "unavailable" badge |
| `tests/browser/agents.spec.ts`, `tests/browser/agents-sdk-behaviors.spec.ts` | `detail.section.artifacts` expects the heading "Artifact types"; the `.first()` added earlier is removed again |
| `src/components/agents/AgentsWorkspace.vue` | Line 354: the page-level `h2` and description are hidden on all five resource sections once detail has loaded, not only Skills and Artifacts (approved) |

**Changes to my own tests in this round** (none removes an outcome, wire or read-back assertion)

- After a refused choice the tests expect the picker closed and "Try again" focused and in view, then reopen the picker to check the item is not selected.
- While unconfirmed, the tests still expect Remove, Bulk actions and the approval switches disabled, and now also "Reload" focused and the picker's pointer text.
- Removing an unavailable or missing item expects the "can’t be added back" text on the row and no dialog.
- `loading` and `tool-error` no longer expect the section heading to be absent in those states: it is now the page's one heading.
- `tool-error` expects the other sections intact and the Tools count from the saved IDs (it expected five "unavailable" badges).
- The unconfirmed message lost its "Nothing was undone." sentence.

**Host follow-ups**

- `AgentsWorkspace.vue` still carries the Manage assignments dialog and its state (about lines 208 to 224, 386, 389 and 420). Nothing opens it now; it can be removed there.
- `create.ts` line 113 (P01): `knowledge_bases.list()` with the SDK defaults, so creation offers only the first 100 available knowledge bases.

## Review round 2 (no confirmed Medium or High; design 82.6%)

Where this differs from the sections above, this is current. Gates after this round, before the rebase: `pnpm test` 238 passed; `pnpm build` passes; `AGENTFLOW_LOCAL_TEST_PORT=5212 pnpm test:browser` 478 passed, 0 failed; coverage `P12 54/54`.

- **Placement (rulings 1 and 2).** Nothing of P12's is above the section title any more. The notices (alert, then the status line) are between the component's title and description and its list, and Bulk actions is beside Add. ResourceAssignment has no slot at either place, so `edit/P12AssignmentInternals.ts` adds one host element at each and the view teleports into them. This is a reach-in on the component's own markers, kept in that one file, recorded in the README and checked by a browser test at 1440 and 390.
- **Status line (N2, N10).** "Saved. …" appears only when a write was sent: a change the saved list already had shows the fresh list and says nothing. It is cleared on changing section and on leaving Edit. It is the only success region; the hidden workspace announcement is no longer written for assignments.
- **N3.** After any refusal the section is read again, for every type, so the picker no longer offers an item that cannot be added.
- **N4.** A main-agent tools change that fails part-way now reads what is saved (as guardrails do) and shows it with "Couldn’t add 3 tools completely. The list shows what is saved now." Only when that read fails too does the previous display stay, with a message that no longer claims a read was the problem: "The request to … was sent, but whether it was saved isn’t known. Reload the tools to see what is saved." `tool-main-partial` covers both; its first case used to expect the previous display, which is the registry row's wording, so this follows the review over the row.
- **N5.** A change reads the saved IDs and its own section's catalog, before and after the write, instead of all five catalogs twice. "Retry loading <type>" reads only that section (`resources(id, signal, { only })`).
- **N6.** Knowledge-base paging stops on an empty page or a page with nothing new, and advances by what it received.
- **N11.** While unconfirmed the picker's own "Retry" does what the notice's Reload does (tested); the picker is closed when the state becomes unconfirmed, so it cannot cover Reload at 390 (tested). The component has no way to hide that Retry.
- **N8.** README corrected: controls are disabled, not removed; the gap rows say what `inspectable` does and does not give.
- **Copy (10).** A row that cannot be assigned here shows one fact plus the consequence ("Not available at Tenant · can’t be added back"), without the catalog description. The approval switch and its "Required" / "Not required" text are inside one `label`. The component's "Choose resources to add them to this section." under an empty catalog cannot be suppressed.
- **Category in the description (8):** not done. The same description is the picker option's, where the category is already the heading above it, so "Calendar · Suggests meeting slots" would repeat there.
- **N12 tests added:** the per-agent queue across sections; a write refused when its own catalog failed in the starting read; a notice only on its own section and replaced by a new change; `include_disabled` on every list including `agents.tools.list`; the picker closing on failure. Two are not there: "Try again disabled while blocked" cannot be reached (starting any change removes the notice, and Reload replaces Try again while unconfirmed), and P01's "Unavailable item" cannot be reached through the creation UI, because each creation catalog is read once before anything can be selected.

## Merge with P13 (PR #31)

Gates on the merged tree: `pnpm test` 245 passed; `pnpm build` passes; `AGENTFLOW_LOCAL_TEST_PORT=5212 pnpm test:browser` 496 passed, 0 failed; coverage `P12 54/54`. P09 and P14 are not merged in yet.

- Conflicts: `AgentResourcesSection.vue` and `tests/fixtures/sdk/resources.ts` keep P12's version; `src/lib/agents/resources.ts` keeps P12's read and uses P13's `unavailableName` for a missing record.
- All five types open details through P13's `openAssignedResourceDetails` (skills and artifact types too, now in the companion Panel). The row button's `aria-expanded` comes from `openedResourceDetails`. `AgentResourcesCollection.vue` no longer emits `selectResource`.
- Two P13 tests were adapted without changing what they assert: same-name tools are found by row text instead of position (P12 orders rows by category and shows why a row cannot be added back instead of its description), and "details close when their resource stops being assigned" removes the tool with its row's Remove instead of the Manage dialog.
- Found by that test: with an immediate Remove, the split layout takes focus for itself after the details Panel has sent it to the page heading. `P12Assignments.vue` gives the page heading focus again once the layout has settled.

## Merge with P09 (PR #33)

Gates on the merged tree: `pnpm test` 259 passed; `pnpm build` passes; `AGENTFLOW_LOCAL_TEST_PORT=5212 pnpm test:browser` 534 passed, 0 failed; coverage `P12 54/54`. P14 is not merged in yet; the `noteImmediateSave` test follows it.

Conflicts: `AgentsWorkspace.vue` keeps `isResource` for the page-level heading and takes P09's Heading size; `p08-saved-detail.spec.ts` combines P09's Instructions checks with P12's Tools heading and assigned-tool row.

## Rulings after round 2

Gates at this point (P13 and P09 merged, P14 not yet): `pnpm test` 259 passed; `pnpm build` passes; `AGENTFLOW_LOCAL_TEST_PORT=5212 pnpm test:browser` 535 passed, 0 failed; coverage `P12 54/54`.

- **Correction to registry row `config.agents.resources.tool-main-partial`, for the coordinator to raise with the user.** The row says the previous display and an error remain after a later main-agent tool write fails. P12 instead reads what is saved and, when that read succeeds, shows it with "Couldn’t add 3 tools completely. The list shows what is saved now." and a retry for the rest. The previous display stays only when that read fails too. Both cases are tested.
- **Reach-in for placement** is accepted provisionally. It is in `edit/P12AssignmentInternals.ts` only, restyles nothing, and fails safe: without the component's markers the notices and Bulk actions render directly above the component (tested by hiding the markers from the helper).
- Accepted as recorded above: the category is not in the row description; the component's "Choose resources to add them to this section." cannot be suppressed; the two unreachable tests. "Try again" keeps its `blocked` guard with a comment saying it cannot be true today.

## Review round 3 (one confirmed Medium; design 84.5% as scored)

Gates after this round (P13 and P09 merged, P14 not yet): `pnpm test` 261 passed; `pnpm build` passes; `AGENTFLOW_LOCAL_TEST_PORT=5212 pnpm test:browser` 539 passed, 0 failed; coverage `P12 54/54`.

1. **Medium, fixed: a saved approval was shown stale after a change in another section.** Round 2 cached each agent's tools read, approvals included, and `setToolApproval` did not update it. It now drops the cached tools before the write and stores the approvals from its confirming read; an unconfirmed approval write leaves them dropped, so the next read of any section reads tools again. A main-agent tools change already re-reads tools; a visit to an agent starts with a full read. Browser test in both directions (Edit and read mode) and a unit test.
2. The re-read after a refusal is dropped when a newer change has started since (a per-agent change counter). Test: the re-read is held, Try again confirms, the held read is released and the confirmed list and count stay.
3. The host elements inside the component are `hidden` while empty, so they add no gap.
4. `closeAssignmentPicker` is deleted: focusing the notice's action closes the popup by itself, and the tests that expect the picker closed after a refusal still pass. No reach-in to `data-acorn-combobox-control` remains.
5. The saved line uses the default Text tone, so it does not read as a second line of the secondary description.
6. Leaving Edit clears a refusal or part-saved notice (an unconfirmed one keeps its Reload).
7. Tests added: paging against a server that ignores `offset` and one that caps `limit` at 40 (fixture modes in `tests/fixtures/sdk/resources.ts`); `aria-controls` on the opener; the switch's label; no catalog description on unavailable rows. The switch's visible label is now "Require approval", which its accessible name ("Require approval: <tool>") contains; "Required" / "Not required" remains the read-mode text.
8. Shared edits, approved:
   - (a) `scene-context.ts`: `scene.companion.close` takes a `fallback` element, focused when the opener is gone and again once the split layout has settled. `P13ResourceDetails.vue` passes the page heading. P12's own `headingAfterDetails` is deleted. Tested by P13's "details close when their resource stops being assigned" and a P12 test for skills.
   - (b) `AgentsWorkspace.vue`: `primaryMin` 560 → 736. At 1440 the split is half and half by default (primary 696), which left the assignment 404px wide against the table's 448px minimum; 736 gives it 450px. Where 736 and the companion's 320 do not both fit (1024 wide), SplitLayout stacks the Panel under the page instead of clipping either. The main agent's Tools table (42rem with Approval) still scrolls sideways beside the Panel: fitting it would need a primary minimum of about 960, which leaves no room for a side Panel at 1440.
   - (c) `AgentsWorkspace.vue`: `selectAgentResource` and its `@select-resource` listener are removed. Nothing emits `selectResource` in live or preview mode, since every row opens details through `openAssignedResourceDetails`. `resourceSelection` and the old `AgentResourceDetailsPanel` branch are also never set now; they are left for the host to remove with the Manage dialog.
9. Navigation says "Artifacts" and the section title "Artifact types". The label is in `src/lib/agents.ts` (`agentSections`), which no scene may edit, so it is recorded here.

## Merge with P14 (PR #32)

The merge was clean. `P12Assignments.vue` now calls `scene.noteImmediateSave(label)` directly, and a test covers it: with a Config draft and an immediate add, Cancel says "Draft changes discarded. Skill assignments were already saved."; with only immediate saves in that Edit, nothing says "discarded".

Gates on the fully merged tree (P09, P13 and P14): `pnpm test` 275 passed; `pnpm build` passes; coverage `P12 54/54`. `AGENTFLOW_LOCAL_TEST_PORT=5212 pnpm test:browser`: 579 passed, 1 failed. The failure was `tool-refresh-error`, in a test helper: `closePicker` checked that the picker was open and then pressed Escape, and the picker sometimes closed by itself in between (it closes when focus moves to the notice). The helper now tolerates that. After the change the P12 spec was run twice over (160 passed, 0 failed), and the full suite was then run again at `727cf18`: 580 passed, 0 failed.

## Review round 4 (no Medium or High; design 86.7% as scored, 95.6% without Acorn and host deductions)

The last round. Gates at the final head, with the integration tip `41fa78f` merged: `pnpm test` 275 passed; `pnpm build` passes; `AGENTFLOW_LOCAL_TEST_PORT=5212 pnpm test:browser` 585 passed, 0 failed; coverage `P12 54/54`.

- **N1.** An approval change now counts as a change, so a read started before it is dropped by the view; and the repository's remembered catalogs carry a stamp per section, so an older read never replaces a newer entry. Test: a refused add whose tools re-read is held, an approval switched on, the read released; the switch stays on, also after a change in another section.
- **N2.** The remembered catalogs are no longer changed in place. An approval write replaces the agent's entry with a new one that has no tools rows, and puts a new one back after its confirming read, so a read of another section that finishes meanwhile neither reports the tools as unreadable nor loses the restore. Test with both requests held.
- **N3.** `noteImmediateSave` is also called when Reload shows that an unconfirmed change did save, and when a change was part saved. Test: a dirty Config draft plus each recovery path, then Cancel names the assignments.
- **Tests.** The empty host elements are checked by their `hidden` attribute. `agent-scene-seams.spec.ts` has a test for `close({ fallback })`: with the opener present the opener gets focus; with the opener removed the fallback does, and still has it after the layout settles (the test probe gained two buttons for this). The double-frame refocus in `scene-context.ts` is pinned by that test and by P13's "details close when their resource stops being assigned". The immediate-save labels are tested: "Tool approval settings" for an approval change, "Tool assignments" for tools, and nothing for a refused change or one that sent nothing.
- **Docs.** The README no longer says a list may emit `selectResource`, and its seam table describes `fallback`. The unused `selectResource` emit declaration is removed from `AgentResourcesCollection.vue`.

Changes outside owned files in this round, approved: `tests/browser/agent-scene-seams.spec.ts` (one test added), `tests/browser/probes/SceneProbe.vue` (two buttons in the probe Panel), `docs/workflows/scenes/README.md`.

## Not connected verification

Every result here is local, against synthetic Auth0 and Core HTTP boundaries, with the real application and the installed SDK 2.2.23. Nothing was run against a connected environment, and no `e2e`, `preview`, `approval` or `manual_qa` status in `docs/behaviors.json` was advanced.

## Follow-ups

For the coordinating session:
- **Section name shown twice.** `AgentsWorkspace.vue` line 354 hides the page-level `h2` and description only for Skills and Artifacts. On Tools, Knowledge Bases and Guardrails the name appears as the shell's `h2` and again as the assignment's title. Using `isResource` in that condition fixes it; the two `detail.section.*` tests then need no `.first()`.
- **P08 and P02 assertions** listed above: please confirm, since they are in other scenes' specs.
- **P02 helper text** for specialists ("Approval for individual tools is set on Tools.").
- **Per-section resource reads** if one failing catalog should not blank the other four sections (`useAgentsWorkspace.ts`).

Acorn gaps found (0.84.3), for the README table:
- ResourceAssignment has no bulk actions and no per-row or per-option disabled state.
- Its row actions column is fixed at 8rem: a second control beside Remove wraps under it. Details therefore has its own property column, and each property column adds 14rem to the table's minimum width (42rem, or 56rem with Approval), so the table scrolls sideways at 390.
- Its picker lists assigned items as selected; there is no add-only mode.
- With `status: "loading"` the `compact` picker replaces its options with the status message, so the list collapses during each save.
- Its row hint ("Press Enter or Space to inspect this resource…") is in the accessibility tree when `inspectable` is false.
- On the `drawer` surface the page behind is inert, so a host error about the choice just made cannot be seen until the drawer closes.
- Menu: opened with the pointer and dismissed with Escape, focus does not return to its trigger. `P12Assignments.vue` puts it there on close.
- Stack has no centre alignment for an inline row (switch and its label align to the top).

For later scenes:
- P13: take P12's `AgentResourcesSection.vue` in the merge; the button name and the `scene.companion.open` call match P13's contract.
- P16: read-only is the `editable` prop; Knowledge Bases on/off and viewer or inherited variants are not handled here.
