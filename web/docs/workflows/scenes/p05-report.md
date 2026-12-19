# P05 Suggested starting prompts: scene report

- Branch and PR: `claude/agent-create-edit-p05-a26e39`, [esconsulting-io/agentflow-standalone-app#26](https://github.com/esconsulting-io/agentflow-standalone-app/pull/26)
- Base commit on the integration branch: fe6f284 (`andy-codex/agent-create-edit-integration`)
- Date: 2026-11-14

## Result

17 behaviors in the manifest, 17 tests written, 17 passing, 0 failing, 0 skipped. Eight more browser tests, titled `p05/…`, cover the review round 1 findings and states.

| Gate | Command (Node 24.15.0) | Result |
| --- | --- | --- |
| Unit | `pnpm test` | 211 pass, 0 fail (10 in `tests/agents-p05-chips.test.ts`) |
| Build | `pnpm build` | passes |
| Browser, full | `AGENTFLOW_LOCAL_TEST_PORT=5205 pnpm test:browser` | 367 passed, 0 failed, 0 skipped (9.5 min, on the merged base): 25 in the P05 spec and every other spec |
| Scene coverage | `node scripts/agent-scenes.mjs coverage --scene p05` | exit 0: `P05 17/17 covered`, missing 0, duplicated 0, misplaced 0, skipped or empty 0, foreign 0, unregistered 0 |
| Acorn warnings | `acornWarnings(page)` asserted empty in the 17 behavior tests and the new state tests | none |
| Registry statuses | `git diff fe6f284 -- docs/behaviors.json PROJECT_PLAN.md` | no change |

States covered: empty by default, empty by explicit override, the eight-prompt limit, invalid and over-limit feedback, a refused Save (one alert naming the field, with a "Go to" action that focuses it), a Save refused as a whole when Instructions is also unsaved, a Save that Core answers but does not apply, a Save whose confirming read fails and its recovery, a refused Create, a new agent's defaults loading, failed and retried, and preview data.

**Round 2:** the integration branch (`f81641a`, with P02 and P04) is merged in. A1 and design fix 2 are closed: chip validation is a pre-save `check` (the seam P04 added to `registry.ts`), so an incomplete prompt refuses the whole Save before any domain is written, and the page's save alert is the only notice.

## Red evidence

Red commit 0227b00 (tests and the wire fixture only, no application code).

```
AGENTFLOW_LOCAL_TEST_PORT=5205 pnpm test:browser tests/browser/agent-create-edit/p05-starting-prompts.spec.ts
17 failed
```

All 17 failed the same way: each connected, opened the agent (or the creation page) and then failed on its first P05 assertion, `expect(getByRole('region', { name: 'Suggested starting prompts' })).toBeVisible()`, "element(s) not found". No compile error, fixture gap or timeout elsewhere.

Two wording changes were made to the spec between that run and the red commit, neither of which a red run could reach (both come after the region assertion): the icon name for `label-3` became "Labels", and the creation test looks for the explanation in the creation page's notice rather than inside the section (see `config.agents.create.chips-invalid-submit` below).

**Test changes after the red commit.** None weakens an assertion; each follows a change to what the page shows.

| Test | Change | Why |
| --- | --- | --- |
| `sdk/config.agents.chips.edit-icon` | Options asserted by count and accessible name instead of `toHaveText`. | Acorn Select puts its selection mark ("✓") in every option's text. |
| All (helpers `row`, `rows`) | A row is found by `/^N\. /` instead of the exact name "Prompt N". | Review design fix 6: a row is now titled by its position and label ("2. Quick summary"). |
| `sdk/config.agents.chips.invalid`, `.feedback` | The banner is matched against the message for that case ("Prompt 1 needs a label.", "…has a prompt over 4,000 characters.") instead of one generic sentence. | Review design fix 1: the notice names the field to fix. Stricter than before: each case now checks which problem is named. |
| `sdk/config.agents.chips.invalid`, `.feedback` (round 2, helper `expectBlocked`) | The refusal is now looked for in the page's save alert instead of a banner inside the section, with its whole opening text ("Prompt 1 needs a label. Nothing was saved. Your unsaved changes are still available."). Added: exactly one such alert, no alert inside the section, and no "Couldn’t save" text on the page. In `.feedback`, the focus assertion now follows a click on the alert's "Go to Prompt 1" instead of expecting focus to move by itself. | A1 and design fix 2: the refusal is a pre-save check, and the page's alert is its one owner. Focus moves when the user asks, as for P02's and P04's refusals. The focus assertion is kept; how focus gets there changed. |
| `sdk/config.agents.create.chips-invalid-submit` | The notice is matched against "Prompt 1 needs a prompt."; added: exactly one alert on the page, and the prompt field is focused. | Same. |

New tests, all in the P05 spec: `p05/an unconfirmed chip save is not sent again…` (A2, both repros), `p05/a save Core answers but does not apply is never confirmed by a list that equals the defaults` (A3), `p05/an edit that lands back on the saved prompts is not a change` (A4), `p05/a new agent starts on the defaults it is shown…` (A5 and the creation defaults states), `p05/Use defaults can be undone before saving`, `p05/a refused Save names the first prompt to fix and its alert leads to that field` (renamed in round 2 from "…and moves focus to it"; it now saves twice, follows "Go to Prompt 2" and "Go to Prompt 3", and ends with a confirmed save), `p05/an incomplete prompt refuses the whole Save before Instructions is written` (A1, round 2: Instructions dirty and a blank fifth prompt, Save pressed on Instructions; no PUT, no PATCH, the reason shown there, "Go to Prompt 5", then the same Save writes Instructions and Config in order), `p05/preview shows the demo prompts and offers no editor`.

## What was built

**Scene definition** (`src/lib/agents/scenes/p05.ts`): `hydrate` maps a saved config to the `config.chips` slice; a `fields` contribution adds `prompt_chips` to the one Config save, with an `equivalent` rule for it; `createPayload` adds `prompt_chips` to the create request; `sliceLabels` names the slice "Starting prompts".

**Domain module** (`src/lib/agents/chips.ts`): the draft type and its rules as pure functions, validation on trimmed text, and what is sent:

| Draft | `prompt_chips` sent |
| --- | --- |
| The agent's own list | Full `{ icon, label, prompt }` objects in order, text trimmed |
| Own list, every chip removed | `[]` (an explicit "none"; the defaults do not return) |
| Use defaults | `null` (clears the agent's list) |
| Unchanged, or edited back to what is saved | Field not sent |

The slice holds only what Core holds: `source`, trimmed chip objects and the defaults. Row identity and the text exactly as typed are editor state in the component. So a read of the saved agent that shows what was sent equals the draft and settles it (A2), outer whitespace alone is not a change, and an agent on the defaults whose list is the defaults again is unchanged rather than pinned to a copy (A4).

**Confirmation** (A3): a saved config shows a sent value only when the source agrees as well as the list (`startingPromptsApplied`). The registry's `equivalent` hook is given the field values only, so the rule finds the saved config through `repository.cachedAgentConfig`: the confirming read is that cached config, and its `prompt_chips` is the very value the hook is handed. `p05.ts` keeps, per agent ID, the repository the chips were last sent through; an entry is used once. If a future Config owner compares with something other than the repository's read, a sent list is still judged item for item and a sent `null` is reported unconfirmed rather than assumed.

Repository operation `readStartingPrompts` reads the chip fields of a config; creation uses it to read the defaults from the main agent. `saveStartingPrompts` was removed: saving goes through the registry, and an unused second write path was a liability.

**SDK methods used**, all through the foundation: `agents.subagents.update` and `agents.update` with `prompt_chips`; `agents.subagents.retrieve_config` and `agents.get_config` (`prompt_chips`, `prompt_chips_source`, `default_prompt_chips`); `agents.subagents.create` with `prompt_chips`.

**Component** (`src/components/agents/create/P05StartingPrompts.vue`), one file for both hosts:

- `detail-config`: read mode lists each prompt with its icon, label and prompt and says where the list comes from; while editing it is the editor. It is one child of the Config page's `scene-units` slot, after Reflection and before Agent relationships: a single column with an h3 `sm` heading, full-width fields and the page's own gap between sections (measured: 56px above and below, headings 14px/500, fields at the same left edge and width as P02's).
- `create-config`: the same editor for a new agent, in the creation page's single-column sections. It shows the default prompts the agent starts on (loading, failed with Retry, none, or the list).
- `overlays`: renders nothing. It notices a Save or Create refused for an incomplete prompt and turns on the field messages. For creation it also returns to Config and focuses the first field to fix.

Each row is titled by position and label, with its icon. Use defaults can be undone until the next change. A refused Save is said once, by the page's save alert where Save was pressed: the first field to fix and how many more, "Nothing was saved.", and "Go to Prompt N", which opens Config and focuses that field. The fields themselves show what is missing. A refused Create focuses the field directly.

Acorn components: ContentSection, Heading, Text, Button, Form, FormField, Input, TextArea, Select (`fit-content`), Stack, List, ListItem, InlineAlert. Icons through `AppIcon`. The component has one scoped style block of arrangement rules only (grid columns, gaps from Acorn spacing tokens, the field column width, wrapping); it replaces the classes round 1 borrowed from `agents.css`, and sets no color, font, border or control size.

**Why not `AcornConfigurationForm`.** Two things the rows require cannot be expressed in it: a list whose rows are added, removed and reordered (its fields are fixed per configuration, and it has no per-group actions), and feedback that changes while typing (a remaining count that follows the text, and over-limit text kept and marked invalid; its help text is fixed and its length limit is the native one). So the section composes Form and FormField directly and mirrors the form's geometry. Saving still goes through the registry's `fields` seam, so the header Save, the section Save and the leave dialog all carry the chips.

**Wire fixture** (`tests/fixtures/sdk/chips.ts`): `seedChips(state, id, { override, defaults })` and `savedOverride(state, id)`. The saved config then behaves as Core does: a nullable per-agent list, defaults shared by all agents, `prompt_chips_source` derived from whether the list is null. The PATCH hook rejects what Core would (more than eight, unknown icon or key, blank or untrimmed text, over-length text) with 422. Checked against the local Core checkout of 2026-09-02 (`prompt_chip_source`, `DEFAULT_PROMPT_CHIPS` in `app/endpoints/subagents.py` and `management.py`).

**Unit tests** (`tests/agents-p05-chips.test.ts`, 9 tests): the offered icons equal the SDK's `PROMPT_CHIP_ICONS` and each has an app icon; the draft holds no client-only data; the back-on-the-defaults rule; validation and its messages; what is sent; the source-aware confirmation rule; the scene contributions; and saves through the real SDK and repository for a specialist and the root agent, including the case where an unapplied write reads the same list.

## Definition problems and SDK gaps

No SDK gap. The foundation hand-over note that the SDK rejects `prompt_chips: null` on a specialist update is a misreading: `rejectExplicitNulls(payload, allowed)` lists the keys that may be null, and `prompt_chips`, `reflection_model` and `reflection_criteria` are on it. The unit tests send null for a specialist and for the root agent through the real SDK.

- `config.agents.chips.add`, `.limit`, `.defaults`: the rows say "Add chip" and "Prompt chips". This app's section has always been "Suggested starting prompts", so the controls are "Add prompt" and "Use defaults" and a row is "Prompt 1". One term on the page instead of two.
- `config.agents.chips.source`, `.defaults` (creation): the source app starts a new agent with an explicit empty list and always sends `prompt_chips: []`, and offers "Restore defaults" only when defaults exist. Here a new agent starts on the defaults, which are shown, and sends no `prompt_chips`, because the merged P01 test for default creation asserts the create body has none. Once the draft is the agent's own list, creation offers the same "Use defaults" as a saved agent. **Decision needed:** confirm that new agents should start on the defaults rather than with no starting prompts.
- `config.agents.chips.source` (creation): the defaults are read from the main agent's config (`default_prompt_chips`). Core has one default list for every agent (local Core checkout), so the main agent's is the new agent's. If the scope has no main agent, none are shown and none are claimed.
- `config.agents.chips.invalid`, `.feedback`: "Save is blocked" is a refusal before any request of the Save leaves, not a disabled Save button (the buttons are P08's). The scene's pre-save `check` returns the reason and the field as the alert's target. "The chip validation banner" is therefore the page's save alert, not a banner inside the section.
- `config.agents.create.chips-invalid-submit`: "the chip validation banner" is the creation page's existing notice (P01), which carries P05's message ("Prompt 1 needs a prompt."). It is the only alert; the section adds the field message, the return to Config and focus on the field.
- `config.agents.chips.edit-label`, `.edit-prompt`, `.feedback`: the remaining count follows the trimmed text, as in the source app. Review design fix 5 asked for counters only near the limit. The rows require the count to update as the text changes, and the tests assert it at ordinary lengths, so the count stays; the rest of the per-field help was removed.
- `config.agents.chips.save-confirm`: closed in round 1 (A3). Confirmation checks `prompt_chips_source` as well as the list.

## Coverage limits

- Root (main) agent: its chips are covered by unit tests through the SDK, not in the browser.
- The section renders only when its slice is loaded. The slice is hydrated with the detail read, and the SDK parser rejects a malformed chip before `hydrate` could fail, so no separate "loading" or "unreadable" state can be reached; round 1's two unreachable branches were removed rather than tested.
- A newer saved value arriving while the chips are dirty (`incoming`) is left to the foundation's session rules and not exercised here.
- Narrow width (390px) was checked in a rendered page, not asserted in the spec.
- The `chips.invalid` matrix covers blank, whitespace-only, at-limit and over-limit for each field and the two mixed at-limit/over-limit pairs, on one chip. Not every pair of label and prompt states.
- The confirmation rule depends on the Config owner comparing with the repository's cached read. Both foundation paths do (`saveConfig`, `updateAgentFields`), and the browser and unit tests go through them. A replacement owner that does not would make Use defaults report "not saved" (never falsely "saved").
- Review design items not taken: collapsing all rows but the one being edited (a collapsed row could hide a field the alert leads to; at most eight rows); glyphs inside the icon choices (Acorn Select options are plain text; the chosen glyph is shown in the row title).

## Changes outside owned files

| File | Change | Why |
| --- | --- | --- |
| `src/components/agents/AgentConfigSection.vue` (P02) | Removed the legacy "Suggested starting prompts" block (badges from `detail.startingPrompts`) and the unused `AcornBadge` import. Against the merged base: 12 lines out, 1 changed (the import). The merge conflict with P02's rewrite was resolved by taking P02's file and repeating this removal. | P05 renders the section in its own `detail-config` mount. Left in place, the page would show the heading twice with different content. |
| `src/lib/icons.ts` | Added `action.remove` and 21 `chip.<SDK icon name>` roles. | The app's icon rule keeps every Tabler class in this map; the chips need an icon for each SDK icon and a remove icon. |
| `tests/agent-scene-registry.test.ts` (foundation) | One assertion: `composeSaveSteps(agentScenes, …)` was expected to be `[]`; it now expects the composed domains to be `["config"]`. | The old assertion meant "no scene has registered a save yet". Any wave 2 scene that registers one breaks it. The new line holds for P02, P03 and P04 too; the exact text is in the shared notes so the four PRs make the same edit. |

No change to `docs/behaviors.json`, `PROJECT_PLAN.md`, `AgentsWorkspace.vue`, `agents.css`, `package.json` or another scene's spec.

## Acorn gaps

For the README table (not edited here, since four sessions would touch the same lines):

| Component | Version | Defect | What P05 did |
| --- | --- | --- | --- |
| ReorderableList | 0.84.3 | Items are `{ id, label }` only, with no slot for item content, so it cannot order rows that hold their own fields. | Each row has Move up, Move down and Remove as native buttons in AcornButton, with the list's rules: the ends are disabled, focus stays on the moved row, and a polite status announces the result. |
| ConfigurationForm | 0.84.3 | No repeatable group (add, remove, reorder), no per-group actions, and help text fixed per configuration, so a field cannot show feedback that follows typing. | P05 composes Form and FormField in the page's single-column section arrangement. |
| Select | 0.84.3 | Every option's text includes the selection mark ("✓"), so text queries and copy see "Star✓". The accessible name is correct. Options are plain text, so an icon choice cannot show its glyph. | Tests assert options by accessible name. The chosen glyph is shown in the row title. |
| FormField, Input, TextArea | 0.84.3 | No character-count affordance. | The remaining count is part of the field's help text, so it is in the accessible description. |
| List | 0.84.3 | No block gap between items. | A scoped arrangement rule sets the gap. |

## Not connected verification

These results are local: the real application and installed SDK 2.2.23 against synthetic Auth0 and Core HTTP boundaries. The Core semantics the fixture models were read from a local Core checkout, not observed on a connected tenant. No `e2e`, `preview`, `approval` or `manual_qa` status was advanced.

## Follow-ups

- Coordinating session: the decision on a new agent's starting state (defaults or none), above.
- Coordinating session: add the Acorn rows above to the README table.
