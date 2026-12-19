# P02 Identity, model, reasoning, style and memory: scene report

- Branch and PR: `claude/agent-create-edit-p02-b41ac6`; the PR targets `andy-codex/agent-create-edit-integration` (number in the PR itself).
- Base commit on the integration branch: `fe6f284`.
- Date: 2026-11-14.

## Result

27 behaviors in the manifest, 27 tests written, 27 passing, 0 failing, 0 skipped. Sixteen more tests (titled `p02/…`, not Behavior IDs) cover review rounds 1 to 3 and the Combobox pick flake. Figures below are for the head after the flake fix.

**Default-model contract decision resolved on 2026-11-18.** The user approved the app's existing first-executable-model fallback and superseded the older scoped/pinned/selected preference tiers. The canonical row and catalog now match `sdk/config.agents.configure.default-model`: skip unavailable or provider-inaccessible models in catalog order and persist the concrete ID. The existing local test covers main and specialist agents with saved read-back after reload. The earlier 26-proven/1-open count described the old contract; the default-model contract gap is now closed. Connected acceptance and registry status objects remain unchanged. See [the project decision](../../../PROJECT_PLAN.md#model-default-requirement-decision--2026-11-18) and [workflow brief](../config.agents.configure.default-model.md).

| Gate | Command | Result |
| --- | --- | --- |
| Scene spec | `AGENTFLOW_LOCAL_TEST_PORT=5202 pnpm test:browser tests/browser/agent-create-edit/p02-identity-model.spec.ts` | 43 passed (27 `sdk/`, 16 `p02/`) |
| Full browser suite | `AGENTFLOW_LOCAL_TEST_PORT=5202 pnpm test:browser` | 317 passed, 0 failed |
| Unit tests | `pnpm test` | 177 passed, 0 failed (175 existing, 2 new in `tests/agents-p02-model.test.ts`) |
| Build | `pnpm build` | passes (`vue-tsc` and `vite build`) |
| Coverage | `node scripts/agent-scenes.mjs coverage --scene p02` | `P02 27/27 covered`, nothing missing, duplicated, skipped or foreign |
| Acorn warnings | `acornWarnings(page)` in eleven tests that render the new UI | none |

All on Node 24.15.0. No row's `e2e`, `preview`, `approval` or `manual_qa` status was changed.

## Red evidence

Red commit `968b0d8` holds the spec and the config wire fixture only.

`AGENTFLOW_LOCAL_TEST_PORT=5202 pnpm test:browser tests/browser/agent-create-edit/p02-identity-model.spec.ts` → **27 failed, 0 passed.**

Each test failed on a control or outcome that did not exist:

- Twenty failed an assertion on a missing control or wrong outcome, and one (model-search) failed when typing into the Model control, which was not an input: no "Specialist name" field (specialist-name, display-name); no description help text (agent-settings.save); no Model picker in creation (identity-validation, reasoning-create-model); "Parent agents" shown for the main agent (main-identity); the Model control was a select, not a searchable input (model, unavailable-model, model-picker.open, model-search); no models-failed alert (catalogue-unavailable); the reasoning list was not the fixed list (reasoning-detail-model); no "Response style and memory" group (voice, style, verbosity, saved-memory, past-conversations, style-memory.open, memory-preserve); no "Requires approval" switch (dispatch-approval, approval-distinction).
- Six failed by timing out on a click of a control or option that did not exist: the Icon select (icon), the "Default" model option (default-model, model-switch) and reasoning options the old list did not offer (reasoning, unsupported-reasoning, reasoning-default). These are behavior failures, but they surface as a 10-second click timeout rather than an assertion message.

### Test changes after the red commit

No test was weakened. Every change, in order:

| Test | Change | Reason |
| --- | --- | --- |
| `catalogue-unavailable` | The models-failed check went from "any text starting 'Models couldn’t be loaded.'" to the alert "Models couldn’t be loaded. The current model is kept." | The loose locator matched the Combobox's hidden status paragraph first. Stricter. |
| `model-search` | The no-match text went from "No models match your search." to Acorn's "No matching options." | Acorn Combobox shows a custom `statusMessage` beside listed options, so the picker cannot carry its own empty-search copy. |
| `unsupported-reasoning` | `toEqual` → `toMatchObject` in the first green commit, then back to an exact `toEqual` in review round 1 (A5). | My first expectation missed that the save also sends `temperature: null`. The exact body is now asserted, per case. |
| `model`, `unavailable-model`, `catalogue-unavailable`, `reasoning` | `llm_config` checks went from `toMatchObject` to exact `toEqual` (A5). | Stricter: the `temperature: null` reset and the pinned model are now visible in the assertions. |
| `saved-memory`, `past-conversations` | `memory_policy` checks went from `toMatchObject` on the two flags to `toEqual` on the complete eight-key policy. | Stricter. |
| `default-model` | Rewritten: the four priority cases became "Default resolves to the first model that can run", for a specialist and the main agent, with an exact body and a check that no settings or scope document is read. | A2: the priority tiers have no source in SDK 2.2.23 or Core (see below). The earlier cases only proved the app agreed with a fixture shape I had invented. The November 18 user decision adopts this fallback; the current standalone definition now matches this local test. |
| `catalogue-unavailable` (no executable model) | The trigger went from choosing Default to changing the reasoning effort, and the test now asserts that Default is not offered. | Design fix 3: Default is not offered when nothing can run. |
| `unavailable-model` | Added: the saved model's option is disabled and says why, in all three cases (A6). | New assertion. |
| `catalogue-unavailable` (round 2) | The refusal text is now asserted in the page's save alert, with "Go to Model", and asserted absent as a separate field error (count 0, no `aria-invalid`). Before, it was asserted as visible text anywhere. | Design round 2, fix 1: one message per problem. The retry alert at the field is still asserted. |
| All tests that read the Model field | The locator went from `getByRole("combobox", { name: "Model" })` to `getByLabel("Model", { exact: true })`. | Outside Edit the Model is now a read-only text field (round 2, fix 7). The role in each mode is asserted in `p02/the Model field's visible label is the one that names it`. |
| Tests that use "Specialist name" | The accessible name is now "Specialist name (required)". | Round 2, fix 6. |
| Partial-save helpers (three `p02/` tests) | Added: the alert's tone is `warning`, the Voice field is marked "Not saved. Save again to retry." exactly once, the mark goes after the second Save, and "Changes saved." is shown. | Round 2, fix 4. New assertions. |
| `p02/a failed save is a critical alert in view…` | Added: the "Config" heading is fully in view and the alert is below it, at 1280px and 390px. | Round 2, fix 5. New assertions. |
| `chooseModel` helper and the disabled-option click in `model-picker.open` | Open and pick through `chooseComboboxOption`, which waits for the list to finish opening. Assertions unchanged. | The Combobox pick flake (see below). |

## What was built

**Saved detail** (`src/components/agents/AgentConfigSection.vue`, with `create/P02ModelFields.vue` and `create/P02Models.ts`):

- Identity: the existing "Name (required)" (the standalone display-name override), plus "Specialist name" and "Icon" for specialists, and Description.
- Model and reasoning: a searchable Model picker (Acorn Combobox, local search) and a generated Reasoning effort field with the fixed list. A saved model that is unavailable or no longer listed stays selected; models that cannot run are listed as disabled with the reason. A model that lacks the chosen effort is flagged on the field as soon as the two are paired, and refused at Save.
- Delegation: "Requires approval" for specialists only.
- Response style and memory (collapsible): Voice, Style, Verbosity and two independent recall switches.
- The main agent has no Specialist name, Icon, Parent agents or Requires approval.
- F10: every field has help text that says what the setting does or what follows from it. Group descriptions that only restated their fields were rewritten or removed, and the Config page description was removed.
- Loading, error and recovery: a failed models read shows an alert with "Retry loading models" while editing, and the Model reads "Current model (name unavailable)", never the raw ID. A refused save names the reason on the field (model, reasoning effort or specialist name) until that value changes, and in the page's save alert, which offers "Go to <field>". While the retry alert or the no-model statement is shown at the Model field, it speaks for the field and no second field error is added.
- No model can run: entering Edit says so under Model, and Default is neither offered nor explained.
- Save feedback: "Changes saved." after a confirmed save, until the next change. A partial save is a warning, and each P02 field whose change was not saved is marked "Not saved. Save again to retry." until it is edited or saved.
- Outside Edit the Model is a generated display field (a one-field `AcornConfigurationForm`), so its field and label are styled exactly as the read-only fields around it; in Edit it is the picker in a FormField. In both, the visible label is the one that names the input.
- **`scene-units` slot**: `<slot name="scene-units" />` between the Config form and the read-only sections. `AgentsWorkspace.vue` fills it with the `detail-config` mounts of P03, P04 and P05. It is outside the Config `<form>` and a direct child of the section grid. Documented in the scenes README.

**Creation** (`src/components/agents/create/P02IdentityModel.vue`, region `create-config`): Model and reasoning (choices follow the chosen model; an unsupported effort resets to Default; a Default-only picker is disabled), Requires approval, and Response style and memory. When no model can run, the section says so up front, names the recovery and offers no Default. It also renders any other scene's `configForm("create")` fields.

**Repository** (`src/lib/agents/config.ts`):

- New operation `configModels(signal)` → SDK `models.list()`.
- `saveConfig` saves only name, description and verbosity from the form's own draft. Model, reasoning, approval and memory arrive as SDK fields from P02's slices; the draft's display strings for them are never diffed (A1).
- Before any request it reads `models.list()` when the model or effort changed, resolves Default, and throws `ConfigFieldError` (a `WriteRejectedError` with `field` and `guidance`) for an unavailable model, an unsupported effort, a failed models read, no executable model or a blank specialist name.
- Writes are unchanged in kind: `agents.set_display_name`, then one `agents.update` or `agents.subagents.update`, then the confirming reads.

**Scene registry** (`src/lib/agents/scenes/p02.ts`): `hydrate` for five edit slices (`config.model`, `config.style`, `config.memory`, `config.identity`, `config.approval`), two `fields` save contributions, `createPayload` and `sliceLabels`.

**Wire fixture** (`tests/fixtures/sdk/config.ts`): `memory_policy` follows Core (below); a rename keeps the display name in step for a specialist with no label or override; `runtimeModel()`. It reuses P01's `GET /api/v1/models` handler.

### Side effects of a model or effort save (A5)

Declared, because one change can send more than the field touched:

- Changing the model **or only the reasoning effort** also sends `null` for each saved sampling value (`temperature`, `top_p`, `frequency_penalty`, `presence_penalty`) that the saved model does not support. This follows the reference host's save preparation.
- If the agent has no saved model, an effort-only save also **pins the model**: Default is resolved and sent as a concrete ID in the same request.

### `memory_policy`: merge or replace?

**Core replaces it, and resets what is left out.** Checked in the local Core checkout of 2026-09-02 (`7983f3979`):

- Both update request models type `memory_policy` as a complete `MemoryPolicy` (`app/endpoints/shared.py`, `app/endpoints/subagents.py`), whose fields all have defaults (`framework/models/memory_policy.py`).
- Both update paths dump the request with `model_dump(exclude_none=True)` (`management.py` `_apply_agent_config_updates`, `subagents.py` update) and store the result. There is no merge step for `memory_policy`, unlike `llm_config` (`apply_llm_config_update`).
- So a two-key patch such as `{ archival_auto_recall: true }` saves a policy whose other six keys are Core's defaults (`min_score` 0.25, limits 10 / 1 / 3000, both core flags true), not the agent's saved values.
- SDK 2.2.23 types the field as `Partial<MemoryPolicySettings>` and passes it through unchanged; it does not merge either.

The save therefore reads the config fresh and sends the complete policy with only the changed recall keys replaced. `sdk/config.agents.configure.memory-preserve` proves it, including a key another writer changed after the detail was opened. The fixture was replacing wholesale without the default reset; it now does both, so a two-key patch would fail that test.

## Historical SDK contract gap — resolved by the November 18 decision

- **`config.agents.configure.default-model` — original source gap, superseded.** The following observations explain the old multi-tier requirement and the original test rewrite. The approved standalone requirement now uses the first executable runtime model; no saved-default preference API is required. The UI already describes Default as "the first available model in this workspace". Historical SDK 2.2.23 observations:
  - `settings.get()` parses `settings.model` to `selected_chat_agent_id` only (`parseTenantSettings`, `dist/index.js`). `selected_model`, `pinned_default_model` and `sub_agent_model` are listed in `REMOVED_SETTINGS_PATCH_FIELDS.model` and rejected on write.
  - Core (local checkout 2026-09-02) has no `pinned_default_model`, `sub_agent_model` or `chat_settings` anywhere in `app/` or `framework/`.
  - The reference host reads them from `client.settings.get()` and, under a scope, from a scoped-config document at path `chat_settings` that the host itself writes. With SDK 2.2.23 the first read returns none of the three, and this app writes no such document.
  - My first version read `effective.config.chat_settings.model.*`. Nothing defines that shape; I removed it and its fixture helper. Default now resolves to the first runtime model that can run, the one tier with a contract.
  - The old requirement lacked an SDK read for workspace, specialist and user-selected defaults. Those reads are outside the approved first-executable fallback.

## Definition problems

- `default-model` (creation): creation's Default is P01's `resolveModel` in `create.ts` (first executable model), the same rule.
- `config.agents.configure.unavailable-model`: the reference host checks the model on every Config save. Here the model is checked only when the model or the reasoning effort changed, so an agent whose saved model was retired can still have its description edited.
- `config.agents.configure.icon`: "displayed for that specialist" is met by the Icon field's saved value. The app has no glyph renderer for AgentFlow icon names, so the icon is shown by name, and the offered list is a fixed subset of the AgentFlow icon set.
- `config.agents.configure.approval-distinction`: the MainAgent per-tool approval control belongs to W24 (P12) and does not exist yet. The test covers P02's half.
- `config.agents.configure.specialist-name`: with a display label or display-name override set, the Agents list shows that, not the specialist name. The test uses a specialist with neither.
- `config.agents.configure.identity-validation`: the creation limits are P01's fields; the test asserts them through Create's enabled state.
- `config.agents.configure.reasoning-detail-model` against design fix 4: the row keeps the fixed effort list on saved detail, so the list is not narrowed; the mismatch is flagged on the field instead.

### Acorn gaps (0.84.3)

Now in the scenes README table ("Acorn gaps to file"): ConfigurationForm has no searchable select, drops app field errors on edit or while disabled, styles only its own generated labels, and sets a collapsible group's heading in from its siblings; Combobox shows a custom status message while ready and has no display mode; InlineAlert has no success tone; MainContent has no block-end inset; SurfaceHeader wraps at 390px.

The Combobox connect warning recorded in round 1 was my wiring, not a gap: FormField must wrap Combobox. With that order there is no warning and no `aria-label`.

## Coverage limits

- Default resolution: first-available only, for a specialist and the main agent. The other tiers are open (above).
- Reasoning: all seven efforts are saved across two models; unsupported pairings cover three models. Not every model × effort pair.
- Sampling reset covers `temperature` and `top_p` in the browser; `frequency_penalty` and `presence_penalty` are not exercised.
- Partly reflected save: three variants (approval, recall, model), each with the voice not applied. Other field pairs are not exercised.
- `scene-units` slot: the test proves where the slot sits and that the read-only sections are outside the form. It cannot show another scene's section in the slot until P03, P04 or P05 is merged; none renders anything there on this branch.
- The `behavior` group fallback (A7) is documented and implemented but has no test: no scene contributes a `configForm` field, and the probe scene is foundation-owned.
- A stale models read (A6) is not tested: only one read can run at a time (it starts on mount, and Retry is offered only after a failure), so I removed the unreachable guard rather than test it.
- Preview (demo) data keeps the original seven-field Config form.
- The read-only fallback for unloaded slices (N5) has no test (see the re-check table).
- Field marks after a partial save are tested for Voice and Model only.

## Changes outside owned files

| File | Change | Why |
| --- | --- | --- |
| `src/components/agents/AgentsWorkspace.vue` (round 3) | "Go to" opens the target's section first, focuses the visible control and centres it; "Changes saved." is secondary text, cleared on a section change. | Design round 3 fixes 2 to 4. Requested by the coordinating session. |
| `src/composables/useAgentsWorkspace.ts` (round 3) | `saveErrorTarget` carries the target's `section`. | Same. |
| `src/components/agents/AgentsWorkspace.vue` | The P03, P04 and P05 `detail-config` mounts moved into `AgentConfigSection`'s `scene-units` slot. The Config page description is no longer rendered. The save message is an `AcornInlineAlert`. Round 2: its tone is `warning` after a partial save; it offers "Go to <field>" when the error names one; when it appears the page returns to the top, so the section heading and the alert are both in view; "Changes saved." is shown after a confirmed save. | Review 5a, design fix 1, review 5b; design round 2 fixes 1, 4 and 5. Requested by the coordinating session. |
| `src/composables/useAgentsWorkspace.ts` | `saveOutcomeMessage`: a refused save whose error carries `guidance` includes it. Round 2: three new refs, `saveErrorTone`, `saveErrorTarget` (from the error's `target`) and `savedNotice`. | Review 5b; design round 2 fixes 1, 4 and 5. |
| `docs/workflows/scenes/README.md` | Rows for the `scene-units` slot, the Config group keys and the save alert; five Acorn gap rows. | Requested in the review. |
| `tests/sdk-agents.test.ts` | 2 tests: a changed model, approval or memory string in the draft now writes nothing (was: rejected with "authoritative model catalog"); the memory test sends `memory_policy` as a field instead of `memory: "Enabled"`. | A1: those strings are no longer a second source for fields the slices own. |
| `tests/browser/agents-sdk.spec.ts` | 2 assertions: Model `toHaveText` → `toHaveValue`; `aria-readonly="true"` → `readonly` attribute. Round 2: the read-mode Model role is `textbox`, and "a click does not open it" is asserted as no listbox and no option (was `aria-expanded="false"`). | The Model control is an input; outside Edit it is a read-only text field with nothing to expand. |
| `tests/browser/agent-create-edit/p08-saved-detail.spec.ts` | 2 assertions: Model `toContainText` → `toHaveValue`. Round 2: the read-mode one uses role `textbox`. | Same. |
| `tests/agent-scene-registry.test.ts` | 1 assertion: `composeSaveSteps(...)` `[]` → domains `["config"]`. | P02 registers Config save contributions; identical to P04's and P05's edit. |

`create/P02ModelFields.vue` reads P01's `scene.state("p01.workspace").models` in creation, read-only. No P01 file was edited.

## Review round 1 (PR #29)

| Finding | Outcome |
| --- | --- |
| A1 high | Fixed. Cause: `saveConfig` diffed the draft's model, reasoning, approval and memory display strings as well as the slices. It no longer does, the form keeps those strings equal to the saved detail, and the recall flags have their own slice so a save that lands them is not reported as unsaved. Three browser tests. |
| A2 medium | Confirmed. The invented source was removed; Default is first-available. Open for a decision (above). |
| A3 medium | Fixed: creation body fields asserted, untouched and changed. |
| A4 low | Fixed: "Enter a specialist name." on the field with `aria-invalid`; a trailing space is trimmed and not kept in the field. |
| A5 low | Fixed: exact bodies restored; side effects declared above. |
| A6 low | Disabled-option reason asserted. The stale-read guard was unreachable and was removed. |
| A7 low | `behavior` still works as a group key; documented in the README. Not tested. |
| A8 low | Not changed: `reloadAndReadBack` is a foundation helper. The test did not flake in three full runs here. |
| 5a slot | Done: `scene-units`. |
| 5b save alert | Done, tested at 1280px and 390px. |
| 5c bottom inset | **Open.** The inset belongs to MainContent's scroller. The fix is page CSS in `agents.css`, which no scene edits; recorded as an Acorn gap. |
| 5d 390px header | **Open.** SurfaceHeader's behavior with a badge and three actions; recorded as an Acorn gap. The header actions are P08's and P15's. |
| Design 1–7 | Done: page description removed; Reasoning effort is a generated field with display mode; no-models in creation is said up front; effort mismatch flagged on model change; critical alert with the reason; one label style on saved Config; one owner per models message (P01 in creation, P02 on saved detail). |
| Design 8 | Open (5d). |
| Design 9 | Done: section description, no raw ID while loading, invalid state on a refused Model. The `aria-label` and the read-mode chevron were removed in round 2. Not done: the disclosure indent is Acorn's; "Save changes" against "Save config" is P08's and P15's header. |

## Design review round 2 (PR #29)

| Fix | Outcome |
| --- | --- |
| 1 One models message | Done. After a refused save with the models read failed there are two messages: the page's save alert, with "Go to Model", and the retry alert at the field. The field error is not added. The raw model ID is never shown when the read fails, in read or edit mode. |
| 2 Model label | Done, with one difference left. The FormField's visible label names the input; the hidden label, the `aria-hidden` text and the `aria-label` are gone. FormField now wraps Combobox, which is Acorn's supported order, so there is no connect warning. Weight matches the generated fields (500). Size and colour do not: FormField's label is 13px in the default colour, and ConfigurationForm styles only its own labels at 14px secondary. Acorn offers no way to give a FormField that style, and `AcornText` cannot carry the weight, so the choice was between a matching look and a label that is the programmatic one. I kept the programmatic label. Recorded as an Acorn gap. |
| 3 No runnable model on saved detail | Done: said under Model on entering Edit; Default is not offered or explained. |
| 4 Feedback | Done: "Changes saved." after a confirmed save (plain text: InlineAlert has only warning and critical tones); a partial save is a warning; unsaved P02 fields are marked. |
| 5 Failed save from far down | Done: "Go to <field>" focuses the field the save refused; the page returns to the top, so "Config" is in view with the page's inset above it. If the alert would not fit from the top it is scrolled into view as before. |
| 6 Copy | Done: Model help only in Edit; the "Model and reasoning" description is removed; "Specialist name (required)". |
| 7 Hierarchy | Partly. Outside Edit the Model is a read-only field with no chevron. "Response style and memory" stays a disclosure: `config.agents.configure.style-memory.open` requires it to expand and collapse, and its heading style is Acorn's (recorded as a gap). |

## Design review round 3 (PR #29)

| Fix | Outcome |
| --- | --- |
| 1 Read-mode Model styling | Fixed. It was a bare `<input readonly>` in a FormField, which took the browser's defaults. It is now a generated display field. The label test compares its border, fill, text colour, size and radius, and its label's size, colour and weight, with the read-only Specialist name field; it fails if they differ. In read mode this also removes the label size and colour difference from round 2; that difference remains in Edit, where the field is the Combobox. |
| 2 "Go to" from another section | Fixed. The target carries its section; "Go to" opens Config first, then focuses. Tested from Tools. |
| 3 Centre and focus ring | Centred: done, and the retry alert under Model is asserted in view. Focus now lands on the Select's trigger, not its hidden native select. Focus ring: **not achieved in Chromium.** `focus({ focusVisible: true })` is requested, but Chromium ignores that option, so after a pointer press on "Go to" the Select trigger takes focus without a ring; pressing "Go to" from the keyboard shows it. Text fields (Model, Specialist name) show their ring either way. No assertion was kept for the ring. |
| 4 Polish | Done: no Default help while the models read is in error; "Changes saved." is secondary text and is cleared on a section change; tests added for a mark clearing when its field is edited, the Model marked "Not saved", and "Changes saved." absent after a partial save. Absent after an **unconfirmed** save is not tested. |

## Adversarial re-check at `67932b2` (lows)

| Finding | Outcome |
| --- | --- |
| N2 slot seam | Fixed. The slot has a hidden marker, `<span hidden data-config-scene-units>`, which takes no space and no gap. The seam test finds the slot by it, asserts it is outside `#agent-config-form` and its `acorn-form` host, after the form, beside it in the section grid, and before "Agent relationships". It no longer refers to "Suggested starting prompts", so P05's removal of that block does not break it. |
| N3 `aligned` untested | Fixed, and it found a defect. New test: after a partly reflected save, undoing the one unsaved field must leave nothing unsaved. It failed with `aligned` in place: a draft change made while a save runs was never copied into the session's `config.base` slice (the foundation skips that copy during a save), so the page stayed "Unsaved changes" with nothing to undo. The form now hands the draft to the session again once the save is over. The test fails when `aligned` is disabled (checked). |
| N4 creation Default | Fixed: the creation no-model test asserts that no option is offered, Default included. |
| N5 unloaded slices | Implemented, **not tested**. For a live agent whose P02 slices did not load, Model, Reasoning effort, Approval policy and Memory are shown read-only with "These settings couldn’t be loaded for editing. Reload the page to change them."; Name, Description and Verbosity stay editable. I could not reach that state through the wire: a config the SDK parses always hydrates, and one it rejects fails the whole detail read. |

## Combobox pick flake (after merge)

CI failed three times, on three branches, in `chooseModel` (this spec) and `chooseReviewer` (P04): after choosing an option the old value was still shown and the list was still open.

| Question | Answer |
| --- | --- |
| Cause | A test-helper race, not an app or Acorn defect. Acorn animates the Combobox list's height for 300ms as it opens. Playwright scrolled an option the growing list still clipped into view and pressed; as the list grew the browser took the scroll back, the rows slid, and the press ended on another row. The browser then sends the click to the list, so nothing is chosen. All three CI failures chose the last option. |
| Evidence | Reproduced once in 280 tests in a 1-CPU Linux container (never on macOS, even with 20x CPU throttling). The event trace shows pointer-down on "Second model", pointer-up 10ms later on "Ready model", the click on the list element, then the list scrolling for the rest of the animation. |
| Fix | `chooseComboboxOption` and `comboboxListSettled` in `helpers.ts` (see the scenes README). `chooseModel`, the disabled-option click and P04's `chooseReviewer` use it. No assertion changed. |
| Pin | `p02/a model pick waits for the option list to finish opening` stretches the animation and holds the press. Without the wait it fails every time with the CI symptom; with it, it passes. |
| Ruled out | The app rewriting `options` or `value` during a press, a status change, a re-render, and a save in progress: none drops a pick (each was tried between pointer-down and pointer-up). |

## Not connected verification

These results are local, against synthetic Auth0 and Core HTTP boundaries with the real app and SDK 2.2.23. The `memory_policy` finding comes from reading a local Core checkout, not from a connected run. No registry status was advanced.

## Follow-ups

- P05 deletes the "Suggested starting prompts" block from `AgentConfigSection.vue`. I left that block as it was so the deletion merges cleanly; `main-identity` asserts only that the heading exists.
- P07: add a create-time check that the model supports the chosen effort (the picker already prevents it for a loaded catalogue).
- P12: the per-tool approval control, then extend `approval-distinction`.
- Coordinator: decide what Default should resolve from (above); decide whether a retired saved model should block every Config save; approve or assign the bottom inset and the 390px header.
