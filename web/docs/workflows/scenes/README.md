# Agent create/edit scene sessions

This guide is for the 17 sessions that build the agent creation and editing scope, one review scene each (P01–P17 in the [prototype map](../agent-create-edit-prototype-map.md)). It says which files a scene owns, which it must leave alone, and what a finished scene has to show.

**Decision on 2026-11-13 (the user):** scenes are built test-first and wired to the installed SDK against synthetic Auth0 and Core HTTP boundaries. This skips the per-row "preview approved before implementation" gate for this scope only. See `PROJECT_PLAN.md`, "Decision: test-first scene sessions".

**Local passing tests are not connected verification.** No session may advance a row's `e2e`, `preview`, `approval` or `manual_qa` status in `docs/behaviors.json`.

## What you are given

| File | Use |
| --- | --- |
| `docs/workflows/scenes/pNN.json` | Your manifest: every Behavior ID in the scene with its basis, primary checkpoint, catalog workflow and `e2e_test_id`. Generated; do not edit. |
| `docs/behaviors.json` | Canonical trigger, expected outcome, conditions and combination matrix for each ID. Read only. |
| `docs/workflows/agent-create-edit-catalog.md` | Source evidence and transitions for each workflow (W01–W37). |
| `docs/workflows/agent-create-edit-prototype-map.md` | Your scene's checkpoints (section 3) and state boundaries (section 2). |
| `.agents/skills/acorn-ui-product-design-extension/SKILL.md` | App design rules. Shared Acorn guidance is in the Acorn repository under `context/product-design/`. |

## Environment

- Node 24.15.0 (`.nvmrc`). The default shell Node 20 fails: `export PATH="$HOME/.nvm/versions/node/v24.15.0/bin:$PATH"`.
- Each session uses its own browser-test port so parallel sessions do not share a server: `AGENTFLOW_LOCAL_TEST_PORT=52NN` for scene PNN (P03 uses 5203).
- Work in your own git worktree, on a branch cut from `andy-codex/agent-create-edit-integration` after every scene in the earlier waves has merged.

## Waves

A scene starts only after all scenes in earlier waves are merged. Scenes in one wave run in parallel and own disjoint files.

| Wave | Scenes |
| --- | --- |
| 1 | P01, P08 |
| 2 | P02, P03, P05 |
| 3 | P09, P12, P13, P14 |
| 4 | P10, P06, P07, P17 |
| 5 | P11, P15 |
| 6 | P16 |

## File ownership

Every scene owns its spec, its report, its scene definition `src/lib/agents/scenes/pNN.ts`, and every component file whose name starts with its scene ID (add more `PNN*.vue` files beside the placeholder as needed). The fixture and repository modules are shared between at most two scenes in different waves; the later scene builds on what the earlier one merged.

| Scene | Wave | Spec in `tests/browser/agent-create-edit/` | Fixture module in `tests/fixtures/sdk/` | Repository module in `src/lib/agents/` | Components in `src/components/agents/` | Existing files it may also change |
| --- | --- | --- | --- | --- | --- | --- |
| P01 | 1 | `p01-create-workspace.spec.ts` | `create.ts` | `create.ts` | `create/P01*.vue` | — |
| P02 | 2 | `p02-identity-model.spec.ts` | `config.ts` (after P08) | `config.ts` (after P08) | `create/P02*.vue` | `AgentConfigSection.vue` |
| P03 | 2 | `p03-response-format.spec.ts` | `response-format.ts` | `response-format.ts` | `create/P03*.vue` | — |
| P05 | 2 | `p05-starting-prompts.spec.ts` | `chips.ts` | `chips.ts` | `create/P05*.vue` | — |
| P06 | 4 | `p06-creation-instructions.spec.ts` | `instructions.ts` (after P09) | `instructions.ts` (after P09) | `create/P06*.vue` | — |
| P07 | 4 | `p07-create-recovery.spec.ts` | `create.ts` (after P01) | `create.ts` (after P01) | `create/P07*.vue` | — |
| P08 | 1 | `p08-saved-detail.spec.ts` | `config.ts` | `config.ts` | `edit/P08*.vue` | `src/composables/useAgentsWorkspace.ts` |
| P09 | 3 | `p09-instructions.spec.ts` | `instructions.ts` | `instructions.ts` | `edit/P09*.vue` | `AgentInstructionsSection.vue` |
| P10 | 4 | `p10-prompt-builder.spec.ts` | `prompt-builder.ts` | `prompt-builder.ts` | `edit/P10*.vue` | — |
| P11 | 5 | `p11-prompt-block.spec.ts` | `prompt-builder.ts` (after P10) | `prompt-builder.ts` (after P10) | `edit/P11*.vue` | — |
| P12 | 3 | `p12-resource-assignments.spec.ts` | `resources.ts` | `resources.ts` | `edit/P12*.vue` | `AgentResourcesSection.vue`, `AgentResourcesCollection.vue` |
| P13 | 3 | `p13-resource-details.spec.ts` | `resource-details.ts` | `resource-details.ts` | `edit/P13*.vue` | `CollectionDetailDrawer.vue` |
| P14 | 3 | `p14-relationships.spec.ts` | `relationships.ts` | `relationships.ts` | `edit/P14*.vue` | `AgentsTable.vue` |
| P15 | 5 | `p15-aggregate-save.spec.ts` | `aggregate-save.ts` | `aggregate-save.ts` | `edit/P15*.vue` | `src/composables/useAgentsWorkspace.ts` (after P08) |
| P16 | 6 | `p16-access-variants.spec.ts` | — | — | `edit/P16*.vue` | See "P16" below |
| P17 | 4 | `p17-delete-agent.spec.ts` | `delete.ts` | `delete.ts` | `edit/P17*.vue` | `AgentsTable.vue` (after P14) |

Unit tests go in a new `tests/agents-pNN-<topic>.test.ts`. If your scene deliberately changes behavior that an existing test in `tests/sdk-agents.test.ts`, `tests/agents.test.ts` or an existing browser spec asserts, change only those assertions and list each one in your report.

**P16** runs alone after everything else has merged. Its variants (viewer, inherited, unrelated, system, feature flag) cut across scenes, so it may make the smallest necessary edits to merged scene files. Each such edit is listed in its report.

### Files no scene edits

- `docs/behaviors.json` and `PROJECT_PLAN.md`. Put findings, definition problems and decisions needed in your report; the coordinating session records them.
- `src/components/agents/AgentsWorkspace.vue`, `scene-context.ts`, `SceneCompanionPanel.vue`, `SceneProbe.vue` and `create/CreateSceneMounts.vue`.
- The test-only seam: `src/lib/agents/scenes/test-only.ts`, `tests/browser/probes/` and `tests/browser/agent-scene-seams.spec.ts`. The two application files are empty; the local test server swaps in a probe scene so the foundation's seams are tested before a scene uses them. If your scene changes what those tests observe (for example a scene claiming list-header actions), say so in your report rather than editing them.
- `src/lib/agents.ts` (routes and the shared view types). The create route already exists; put new types in your own module.
- Another scene's spec, report, fixture module, repository module or `PNN*.vue` files.
- Foundation files: `docs/workflows/scenes/README.md` and `pNN.json`, `scripts/agent-scenes.mjs`, `tests/browser/agent-create-edit/helpers.ts`, `tests/browser/sdk-workspace-fixture.ts`, `tests/fixtures/sdk-agents-api.ts`, `tests/fixtures/sdk/core.ts`, `state.ts` and `types.ts`, and in `src/lib/agents/`: `repository.ts`, `sdk-context.ts`, `catalog.ts`, `fields.ts`, `errors.ts`, `write-outcome.ts`, `draft.ts`, `drafts.ts`, `edit-session.ts`, `creation-session.ts`, `scenes/registry.ts`, `scenes/index.ts`.
- `src/lib/demo-agents-repository.ts`, `public/demo/agents.json` and `src/components/agents/agents.css`. Use Acorn components and tokens only; add no app-owned component styling.
- `package.json` and the lockfile. A scene that needs a dependency stops and asks.

If the foundation is missing something you need (a region, a fixture control, a context field), do not work around it in a shared file. Stop, describe the gap in the shared notes folder, and ask the coordinating session.

## The seams

### Wire fixture (`tests/fixtures/sdk/`)

`sdkApiFixture()` composes one handler module per domain. A module exports a `WireDomain` with two optional hooks:

- `handle(request)` answers a request or returns `undefined` to pass. Use `request.target` (an agent addressed as `/api/v1/agent/{root}[/subagents/{sub}]…`), `request.agent` (an agent addressed by its own ID as `/api/v1/agents/{id}/…`, which Core uses for guardrail, knowledge-base, skill and artifact assignment), `request.state`, and `request.reply`, `request.fail`, `request.empty`.
- `patch(change)` inspects the fields of an agent PATCH that belong to your domain before they are applied; return `request.fail(...)` to reject. The config module owns the PATCH route and applies accepted fields.

An unhandled request answers `404 Unimplemented synthetic endpoint: METHOD path`, so a missing handler is obvious. Responses must match the Core API and the response checks in `src/lib/responses/`. Do not invent a shape; if the SDK has no method for something, say so in your report.

An accepted agent PATCH replaces each sent field, keeps the specialist's list row in step, and merges `llm_config` per key with `null` removing a key. That merge was verified against Core (`apply_llm_config_update`, used by both the agent and specialist update paths in the local Core checkout of 2026-09-02) and matches the SDK's `AgentLlmConfigUpdate` type.

**Open question: `memory_policy`.** The fixture replaces `memory_policy` wholesale, as the existing app code assumes ("Core accepts a complete nested policy"), while the SDK types it as a partial. Whether Core merges or replaces it has not been verified. P02 must confirm it against the pinned source before relying on either, and record the answer in its report.

Seed data lives in `state.ts`. Change it per test from the `prepare` callback of `connect()`, for example `connect(context, page, undefined, api => { api.state.catalogs.skills.push(...) })`.

Controls on the object `connect()` returns as `api`:

| Control | Purpose |
| --- | --- |
| `api.calls`, `api.callsSince(index, match?)` | Every request, in order, with method, path, body and headers. |
| `api.failures.set("GET /api/v1/…", 503)` | Fail every matching request until the entry is removed. |
| `api.failNth(match, n, status?)` | Fail the Nth matching request from now. `failNth(isWrite, 2)` stops a multi-step save at its second write; the first stays committed. |
| `api.failAfter({ write, read, status?, times? })` | Accept a write, then fail its confirming read. The write stays applied. |
| `api.hold(match, { nth?, when? })` | Hold one response until `release()`. The request is processed on arrival, so the late answer is stale. `await hold.held` waits until it is parked. |
| `api.problems` | Fixture misuse: a hold never released or a reorder with no second request answers after the wait limit and is recorded here. The `test` exported by `helpers.ts` asserts it is empty after every test. |
| `api.setWaitLimit(ms)`, `hold(match, { timeoutMs })` | The wait limit is 10 seconds by default. Raise it for a test that holds a response for long. |
| `api.reorder(match)` | The next matching response arrives after the one that follows it. |
| `api.setBeforeRequest(fn)` | Run code before each request is processed, for example to wait on a `deferred()`. |
| `api.setWritesEnabled(false)` | Writes answer success but change nothing, so the confirming read disagrees. |

`match` is `"METHOD /api/v1/path"`, a RegExp over that string, or a predicate.

### Test helpers (`tests/browser/agent-create-edit/helpers.ts`)

Import `test` and `expect` from `helpers.ts`, not from `@playwright/test`: that `test` fails a test whose fixture controls were misused. It also exports `connect`, `deferred`, the seeded IDs and paths, `agentsReady`, `openSpecialist`, `acornWarnings`, the wire assertions (`mark`, `callsTo`, `writes`, `writeSequence`, `expectCalls`, `expectBody`, `expectNoWrites`) and `reloadAndReadBack(page, api, read)`, which reloads and proves the value was read from the wire with no write.

Pick from an AcornCombobox (the searchable Model and Reviewer model pickers) with `chooseComboboxOption(input, option)`, never with a bare `input.click()` then `option.click()`. Acorn sets the list's height one frame after its options render and animates it for 300ms. An option the growing list still clips counts as visible to Playwright, which scrolls the list to it and presses; as the list grows the browser takes that scroll back, the rows slide, the press ends on another row, and the browser sends the click to the list, not to an option. Nothing is chosen, the old value stays and the list stays open. On a slow runner the press lands early in the animation, which is how this failed in CI about once in 300 tests. The helper waits for the option, then for `comboboxListSettled(input)` (the list has a height and has kept it, with no animation running, for two frames), then clicks once. It does not retry the pick. AcornSelect and the ResourceAssignment picker have no such animation and need no wait. This is not filed as an Acorn gap: a person cannot scroll a list that is still opening, so no real pick is lost.

Count writes exactly and reads loosely: `expectCalls(api, match, 1)` for a write, `expectCalls(api, match, { atLeast: 1 })` for a read. Other scenes add confirming and enrichment reads over time, so an exact read count in your test will fail on their legitimate changes. `openSpecialist` waits on the page heading and URL only, so it survives a scene rebuilding a section.

### Repository (`src/lib/agents/`)

`AgentsRepository` is the intersection of one interface per domain, composed in `repository.ts`. Your module exports its interface and an `sdk<Domain>(context)` factory. Stubs reject with `AgentOperationUnavailableError` through `notImplemented(operation, scene)`; replace the body in your own file. To add an operation, add it to your interface and factory. A factory must not call the SDK while it is being constructed. Preview mode needs no change: every contract operation it lacks rejects by name, and names outside the contract stay undefined.

`context` (`sdk-context.ts`) gives you the scoped SDK client, the known agent `handle(id, writable?)`, `getConfig`, `update` (one PATCH through the root or specialist method) and `readDetail`. `readDetail` returns the legacy `AgentDetail` the existing sections use; do not extend it. Read what your scene needs from `repository.readAgentConfig(id, signal)` and map it in your scene definition's `hydrate`.

Classify every write failure. A repository write has exactly three outcomes, and `context.writer()` produces the right error for each because it knows whether a request left:

```ts
const writer = context.writer(), sdk = writer.sdk;
await writer.send(() => context.update(sdk, value, fields));           // the write
const saved = await confirmRead(() => context.getConfig(sdk, value));   // the confirming read
```

- **Rejected, nothing saved.** No request left (your own validation, SDK payload validation, an abort before sending): `send` throws `WriteRejectedError`. Or the server answered 4xx: the SDK error passes through unchanged. The draft is kept and the same request can be retried.
- **Unconfirmed.** The request left and no definite answer came back (5xx, a network failure, a timeout, a response that could not be parsed), or the confirming read failed or disagreed, or a second write failed after the first was accepted: `WriteUnconfirmedError`. The write may have been applied; a read must reconcile it before any retry.
- **Confirmed.** The read shows what was sent. Never report success from the write response alone.

The existing `saveConfig`, `saveInstructions`, `saveResources`, `setAvailability` and `updateAgentFields` work this way. Do not call the SDK for a write outside `writer.send`: only it knows whether a request left. Code that has only a raw error uses `classifyWriteError(error, sent?)`; pass `sent` when you know it.

**A save the server normalises is confirmed.** `updateAgentFields` and the Config save compare the confirming read with what was sent using `reflects` (`fields.ts`): saved text matches when it is exactly what was sent or what was sent with surrounding whitespace removed; a list of IDs matches as a set in any order, with types respected; in an object only the sent keys are compared, so keys the server adds do not matter, and a sent empty object matches only an empty one. These rules cannot see a key removed by leaving it out of a sent object: remove a key by sending `null`, or supply `equivalent`. If your field needs another rule, give your `fields` contribution an `equivalent(field, sent, saved)`. When the read still does not reflect a sent field, the outcome is `unconfirmed` and carries the read as `observed`: the session adopts it as the baseline, keeps the draft dirty against it, and does not hold the domain, so the next Save sends again and Discard always settles it.

When you add an operation, add its name to the `…Operations` list beside your interface; the compiler rejects an incomplete list.

### Scene registry (`src/lib/agents/scenes/`)

Several things are one operation with many contributors: an aggregate Save writes Config fields that P02, P03 and P05 each own; the single create request carries fields from P01 to P06. So that no scene edits another's file, each scene declares its part in its own `scenes/pNN.ts`, and the foundation's compose functions put the parts together. `registry.ts` documents every hook; in short:

| Hook in `defineAgentScene({ ... })` | What the foundation does with it |
| --- | --- |
| `hydrate(config, agent)`: your edit slices from a saved SDK config | After every detail read, and after every confirmed Config save, your slices are loaded into the edit session. If your `hydrate` throws, only your slices stay unloaded (so your Config form fields are absent); the agent still loads, the error is logged and listed in `scene.hydrationProblems`. If it throws on the read that confirms a save, your sent draft stands as the confirmed value, because the fields you sent were already compared with that read. Two scenes returning the same slice is a reported mistake; the first keeps it. |
| `save`: `{ domain, kind: "fields", slices, fields }` adds fields to the domain's one PATCH. It is asked only while every slice it names is loaded; if one is missing, nothing of that contribution is sent and a dirty slice of it makes the Save report the domain as not saved, with the draft kept. `{ domain, kind: "step", run }` owns a whole domain (instructions, builder) | The header Save, the leave dialog's Save and `scene.saveEdits()` are one path: every dirty domain's owner runs in the order builder, instructions, config. A single-section Save leaves the other section dirty. |
| `save[].check(input)`: a pre-save check on a save contribution (optional) | Runs before **any** domain of a Save is sent, for every contribution with unsaved changes in the domains being saved. A refusal stops the whole Save with nothing written. See "Pre-save check" below. |
| `previewSlices(agent)`: your edit slices in preview mode | Loaded after each preview detail read, so contributed fields work there; preview saves are kept in memory for the session. Guarded like `hydrate`: if it throws you lose only your own slices, and a slice two scenes supply is reported with the first keeping it. |
| `createPayload(values)`: your fields of the create request | `scene.submitCreation()` merges them into one `createSpecialist` call. A missing or doubly-owned field is a retryable rejection and sends nothing. |
| `createResolve({ values, repository, signal })`: settle values that need a read right before the create request (optional) | Awaited inside the create step, in scene order, before `createPayload` is composed. It returns the slices it replaces for this request; the session's draft is not changed. See "Create resolve" below. |
| `createSetup(createdId, input)`: scope setup steps, with scene-prefixed IDs | Run in scene order after the ID is known; a retry resumes only unfinished steps. |
| `permissions({ scope, base })`: catalog permissions you decide, for example `create` | Applied by the catalog read. |
| `configForm(context)`: groups and fields inside the Config form | Rendered inside the Config form for a saved agent. P01 or P02 calls `composeConfigForm(scene.scenes, "create")` for creation. |
| `claims`: optional shell chrome you have populated | `AgentsWorkspace.vue` renders it. |

**Pre-save check**. A save contribution, `fields` or `step`, may declare `check`:

```ts
save: [{
  domain: "config", kind: "fields", slices: ["config.chips"],
  check: async ({ agentId, drafts, baselines, repository, signal }) => {
    // return nothing to pass, or refuse:
    return { reason: "Fix the starting prompts before saving.", section: "config" };   // `section` is optional
    // optional `target: { label, section, selector }`: the save alert then offers "Go to <label>"
  },
  fields: …,
}]
```

- **When it runs.** `saveEditSession` (the one path behind the header Save, a section Save, the leave dialog's Save and `scene.saveEdits()`) runs `checkSave` before any step sends anything. A `fields` contribution is checked when one of the slices it names has unsaved changes (if it names none, when its domain has any); a `step` when its domain has any. Only domains being saved count, so a section Save of Instructions does not run a Config check. A contribution with an unloaded slice is skipped; the Save reports that itself.
- **What a refusal does.** Nothing is sent in any domain: with Instructions and Config both unsaved, a Config check that refuses also stops Instructions. The outcome is `rejected` with a `SaveRefusedError` (a `WriteRejectedError`) carrying `reason`, `section` (default: the contribution's own section; `builder` maps to `instructions`) and `scene`. It is the session's `lastOutcome`, every draft is kept, and nothing is left to reconcile. `saveOutcomeMessage` shows "`<reason>` Nothing was saved. Your unsaved changes are still available." where Save was pressed, so write the reason as one or two sentences for the user. A scene can also read `lastOutcome` to show the reason beside its own control.
- **The session is busy while a check runs.** The check runs inside the session's save, at the start of the first step that would send something, so `busy` is true from the moment Save is pressed. While a check is pending: a draft cannot change (`change` throws, as during any save), so what was checked is what is sent; `stopEditing` returns false, even with `discard`, so a late refusal is still that Save's outcome; a change of agent (and back) drops the Save with nothing sent and no outcome recorded; and a second `saveEditSession` returns a `rejected` outcome ("A save is already in progress.") without running a second check or sending anything.
- **Sync or async, and abortable.** `signal` is aborted after `saveCheckTimeoutMs` (15 seconds) and the Save is then refused, so pass it to any read. A throw also refuses: a `WriteRejectedError`'s message becomes the reason and the error is kept as `cause`; anything else gets a generic reason.
- **A check may read before the first write.** P09's check reads the prompt's config and blocks before every instruction save, and its step reads them again before writing. A seam test should not assert that the first request after Save is the write; assert the number of writes and what may precede them.
- **Use it for** a condition that must stop the whole Save. A `fields` function may still be asynchronous and may still throw, but by then earlier domains have been written, so a refusal belongs in `check`. A scene with no `check` is unaffected.

**Create resolve**. `createPayload` is synchronous and has no repository. A scene that must read something at Create (P06 checks the selected prompt blocks against the blocks offered now) declares `createResolve`. It runs inside `scene.submitCreation()`, so creation is busy and a second Create cannot start. `signal` is aborted after `createResolveTimeoutMs` (15 seconds). A throw or rejection is a retryable rejection that posts nothing; throw a `WriteRejectedError` whose message is the reason for the user (P01 shows it as "The agent wasn’t created. `<message>` Your entries are still available."). Scenes without the hook are unaffected.

**Default owners.** The foundation owns two save domains until a scene takes them over. The existing Config form is the slice `config.base` and the instruction text is `instructions.base`, mirrored from the workspace's drafts. The default `config` owner sends the form's own changes and every scene's contributed fields in one PATCH; the default `instructions` owner saves the text. P02's and P09's own `step` for those domains replaces the default and receives those slices. An owner that does not set `acceptsFields` cannot be combined with `fields` contributors.

**Save order (user-approved, 2026-11-14).** A save-all runs builder, then Instructions, then Config, following the prototype map (P15.B), and stops at the first domain that fails. This differs from the previous app behavior in two ways, both approved by the user on 2026-11-14 ("Keep catalog order", relayed by the coordinating session): with Config and Instructions both dirty, Instructions is written before Config where it used to be written after; and an Instructions failure now stops before Config, so Config is not saved in a case where the previous order had already saved it. Each section's own Save button is unchanged. Do not reorder it in a scene.

**A save step returns what it saved.** A domain owner's `run` resolves the confirmed value of every dirty slice it sent. A dirty slice it leaves out stays dirty, so an unsent change can never read as saved: the Save reports the domain as not saved, or as partly saved when the step did save other slices. Give your slices `sliceLabels` in your scene definition so that message can name what was not saved; without a label it says only that some changes were not. The owner is given `unsentSlices` (contributors that could not take part) and must not return those.

**What the user is told.** A save that is not fully confirmed says what happened to the changes and names the action that exists (`saveOutcomeMessage` in `useAgentsWorkspace.ts`): refused; no definite answer; answered but not saved; or an earlier domain saved and a later one not. The condition decides the message, not which field was dirty. A message about a partial or unconfirmed save stays until the next save or a discard, and is shown only on the sections it concerns. One term throughout: unsaved changes are "still available", the wording the app already used. A change that could not be sent at all (a contribution whose other settings never loaded) gets a message that names it, gives that reason and says Save will reload the settings; the next Save does re-read the agent first. If the settings still have not loaded after that, the message says so and points to undoing or discarding the change instead. A save message goes away as soon as nothing is unsaved, so it never contradicts "No unsaved changes". A domain whose save is still unconfirmed counts as unsaved until a read settles it, even if the user types the old value back: its message stays, Save stays available, and Cancel and Discard read the agent back before leaving. The leave dialog then says what that read found ("Your earlier save was applied."), judged field by field against what that save sent, so it is right even if the user has edited the field again and can say which part was not applied. That read also re-reads the agent's name (`detail(id, signal, { refreshIdentity: true })`), because a name saved by a request whose answer was never seen is not in the catalog row. The dialog leads with one statement per situation and never two recommendations side by side. If the read fails, Cancel and Discard still leave, because dropping the changes is the user's choice, and the agent is read again on the next visit (at once, if they are still on its page, where Cancel then says so). A message that names an unsendable change goes when that change is undone, even with other edits left. When the only unsaved change is one that still could not be sent after a reload, Save is disabled and Discard becomes the leave dialog's main action. Do not tell the user to reload: a browser reload drops the draft, and Save already re-reads first.

You register; you do not compose. The compositions are already wired (`scenes/operations.ts`, `scene-context.ts`) and behave as before while nothing is registered. A scene definition file is loaded by the Node tests and the repository, so it imports only from `src/lib` (types from anywhere): never Vue, a `.vue` file, a component, a composable, or a value from `repository.ts`. A unit test enforces this.

Two scenes may both add keys under `llm_config`, `memory_policy` and `tool_approval_overrides`, and both append to `block_mutations`. Any other field, or the same nested key, set by two scenes is an error that names both. `block_ids` therefore has one owner, P06, which decides the order of every block ID including the ones P01 offers. Two owners for one save domain block that domain's Save with a message naming them. The blocked domain is reported after every other domain has saved, and a unit test fails if the committed registry has such a conflict.

After a confirmed Config save, the saved config is mapped back through every scene's `hydrate`, and the Config slices take what Core returned. Slices of other domains are left alone: a confirmed step never resets another domain's draft.

### Immediate writes: resource assignments (P12)

On a saved agent, assigning or removing a skill, artifact type, tool, knowledge base or guardrail is **not** part of the edit session. It has no draft slice, is not in the builder → Instructions → Config order, and is not undone by Cancel. Each action writes at once and concerns one section:

- The view sends a change as IDs to add and IDs to remove (`changeResources(id, section, { add, remove })`). The repository applies it to the list it reads at that moment, inside one queue per agent, so a change never overwrites an assignment saved elsewhere since the page loaded. "Try again" repeats the same add/remove, never a remembered full list.
- Skills, artifact types, knowledge bases and a specialist's tools: one PATCH of that section's resulting ID list. The main agent's tools: one PATCH per changed tool. Guardrails: `agents.guardrails.assign` for each added ID, then `detach` for each removed one. Per-tool approval (main agent only): `agents.tools.set_approval`.
- Outcomes are the same three as any write. A refusal leaves the list as saved. After a write whose result could not be read back, every assignment control of the agent is disabled until a reload succeeds; nothing is sent again before that read. The notice with "Reload <type>" is the one place that says why.
- A change reads the saved IDs and only its own section's catalog, before and after the write; the other sections come from the agent's last read. "Retry loading <type>" reads only that section.
- A resources read settles per catalog: one catalog that cannot be read fails only its own section (`failedSections(resources)`), and that section's count still comes from the agent's saved IDs.
- The details Panel of a row that is removed closes itself; `scene.companion.close({ returnFocus: false, fallback })` then focuses the fallback (the page heading) once the split layout has settled, because the opener no longer exists.
- A scene that saves immediately inside an Edit session tells the host with `scene.noteImmediateSave?.(label)` (seam built by P14), so Cancel does not claim that change was discarded.

### Session state (`src/lib/agents/edit-session.ts`, `creation-session.ts`)

- The **edit session** holds, per draft slice, a confirmed baseline and a local draft. It derives dirty state per save domain (`config`, `instructions`, `builder`), is busy during a save, and records the last `WriteOutcome`: `confirmed`, `rejected`, `unconfirmed` (accepted, or possibly accepted, but not confirmed) or `partial`. `save(steps)` skips clean domains, commits each confirmed step's own slices as the new baseline at once, and stops at the first failure with later drafts kept. A step that throws is reported in the outcome. The outcome is `confirmed` only when nothing dirty was left unsaved: a dirty domain with no step is reported as the failed step.
- **Reads.** Call `session.beginRead()` before starting a read and pass the ticket to `hydrate(slice, value, ticket)`; the ticket is required. A result older than a later save, hydrate or agent switch is ignored. A read that arrives while a slice is dirty is kept as `incoming` until `resolveIncoming`; if it equals the draft, the slice becomes clean.
- **After an unconfirmed save,** the domain is listed in `unreconciledDomains` and Save refuses to send it again. Read the saved state and `hydrate` each of the domain's slices; then either the slice is clean (the write landed) or the draft is still dirty against the real saved value and can be saved.
- **Switching agents** (`retarget`) drops every draft and closes open nested editors. A save still running for the previous agent stops before its next step and cannot touch the new agent's state. Returning to the same agent is a new target: results and tickets from the earlier visit are ignored. The earlier visit's request may still be in flight on the wire; the session cannot cancel it.
- The **creation session** holds local drafts only. `submit({ create, setup })` creates once, keeps the returned ID, and on retry resumes only the unfinished setup steps. A refusal, or an error before any request left (payload composition, validation), returns to `idle` with the draft kept. A request that left without a definite answer is `uncertain` and blocks another create until `reconcile(id | null)`. A setup step that fails without a definite answer must be settled with `reconcileStep(applied)` before a retry. A setup that cannot finish is left with `leaveSetup()`, which closes creation, keeps the agent and returns the ID with the steps still pending; `cancel()` refuses in that phase so unfinished scope setup is never dropped silently. The phase exits are listed at the top of `creation-session.ts`.
- `session.nested(slice, lens?)` gives a **nested editor** for response format: `start()` copies the parent draft, `apply()` writes the parent draft and never persists, `cancel()` drops only the editor's changes. `apply()` throws `NestedEditorConflictError` if the copied part of the parent changed meanwhile; give two editors on one slice different lenses.

Add your typed slices from your own module by declaration merging (see `drafts.ts`). A slice key is `<domain>` or `<domain>.<slice>`, for example `"config.chips"`.

**Unsaved work and leaving.** Edit-session work needs nothing from you: it counts as unsaved changes for the header status, Cancel and the leave dialog, saves with Save changes (or a section Save), and is discarded with Cancel or Discard. For work held elsewhere, such as the creation session, register a guard with `scene.workspace.registerLeaveGuard({ label, blocks, isBusy, discard, save })`. `blocks(target)` receives `{ kind: "navigate", path }`, `{ kind: "leave" }` (scope change, sign-out, unload) or `{ kind: "done" }` (Cancel finishing Edit; a guard that blocks it opens the leave dialog instead of discarding). The leave dialog names each blocking guard; a guard without `save` makes Discard the leave dialog's main action, disables "Save changes" and says the work can't be saved from here ("Discard or keep editing"). Such a guard may give `advice`: a complete sentence the dialog says in place of the generated one, with the guard's label left out of the "unsaved changes in …" list. Use it only when the work is also an edit-session draft the dialog already names (P09: an instructions draft in conflict), so the work is named once. A guard whose `mode()` is `"uncertain"` gets the other form of the dialog (Leave and Keep editing; the work is kept and `discard` is not called); it may give `leave: { title, advice }` to replace that form's generated title and sentence when "may already have been created" would be untrue (P07: an agent that exists with unfinished scope setup). `advice` is for a guard that blocks with Discard; `leave` is for one that is left as it is. `leave` is used only when it is the single blocking guard.

**Immediate saves and Cancel** (added with P14, 2026-11-15). Some controls on a saved agent save at once instead of joining the draft: parent agents (P14), resource assignments (P12). Cancel cannot undo them, so its message must not read as if it had. When such a write is confirmed during Edit, call `scene.noteImmediateSave(label)` with a plural noun phrase ("Parent agents", "Skill assignments"). The host keeps the distinct labels of the current Edit and Cancel then says (`cancelMessage` in `src/lib/agents/immediate-saves.ts`):

| During the Edit | Cancel says |
| --- | --- |
| No immediate save | Exactly what it said before: "Changes discarded.", a read-back finding, or nothing. |
| Immediate saves, no draft discarded | "Parent agents were already saved." |
| Immediate saves and drafts discarded | "Draft changes discarded. Parent agents were already saved." |
| Several labels | Joined as a list in the order first reported: "Parent agents and Skill assignments were already saved." |

A call outside Edit is ignored, and the labels are dropped when Edit ends. The Cancel notice carries the labels it named as `workspace.cancelNotice.value.saved`, so a scene can tell that its own save was named without reading the message (P14 uses it to bring the notice into view when Cancel was pressed far down the page; `scrollerOf(element)` in `scene-context.ts` finds the page's scroller). The seam only records that something was saved; it does not know about a later undo, so a scene that offers Undo should not rely on it to retract the sentence.

### Mount points (`src/components/agents/`)

`AgentsWorkspace.vue` mounts every scene component once per region and passes the region name as the `region` prop. Use `AgentSceneRegion` in `scene-context.ts` for the region names. Assigned resource details mount once alongside the page overlays.

- In a **wrapping** region the existing UI arrives as the default slot. The placeholder renders `<slot />`. To take an area over, render your UI instead of the slot for that region.
- In an **additive** region there is no slot content. Render your UI for that region, or nothing.
- **The single-element-root rule.** Acorn layout components place a child by its `slot` attribute, which the Vue bindings set on the root element of whatever fills a named slot. A scene component is a fragment and cannot carry an attribute, so never make one the direct content of a named Acorn slot (`#companion`, `#actions`, `#primary`, `#main-content`, a Dialog or Drawer body). Fill the slot with one element and put the component inside it. The foundation's mounts already follow this.
- State that several mounts of your scene share lives in the sessions or in `useAgentScene().state("pNN.<name>", create)`, which returns a ref that always holds the state for the current workspace scope. Config, Instructions and resource sections unmount when the section changes; `detail-builder` and `overlays` stay mounted.

Shell chrome a scene can use without editing `AgentsWorkspace.vue`:

| Need | How |
| --- | --- |
| Open New agent | The Agents collection action and the retired `/configuration/agents/new/<section>` URLs open the dialog owned by P01. P01 resolves the creation defaults, hosts P07 recovery and opens the saved agent’s Config page after confirmation. |
| An action in the agents list header | Claim `"list-header-actions"`; the `list-header` region is then rendered in the SurfaceHeader's actions slot. |
| A prompt-block details panel beside the page | Use `scene.companion.open({ owner, label, dismissLabel, subject, returnFocus })` and render the heading and body in `companion-panel`. Focus moves to the heading. Close and Escape return focus to `returnFocus`. Pass a `fallback` to `scene.companion.close()` if the opener may be removed. The companion closes when the section, agent, or page kind changes. |
| A section left out of a saved agent's navigation | `scene.layout.detail.hiddenSections = ["knowledge-bases"]` (added with P16, 2026-11-16). The section link is absent beside the page and in the phone drawer; the layout resets when the scope changes, so set it again for each repository. It only hides the link: the scene that hides a section also decides what its address does (P16 takes it to Config). |
| The `full-width` body preset for an editor such as Prompt Builder | Set `scene.layout.fullWidth = true` while the editor is shown and reset it when you hide it, including when the section changes. The foundation resets it only when the agent or the page kind changes. |
| A field or group inside the Config form | `configForm` in your scene definition, naming the `slices` its fields use. The fields appear only while those slices are loaded, so declare `previewSlices` too or they will be absent in preview mode. For a saved SDK agent the form's own groups are `identity`, `delegation` (specialists only) and `response`; the earlier `behavior` key still works and gets a "Behavior" group. A contributed field joins the group it names, and a field in `identity` is placed in the identity group. |
| A Config section a scene renders itself | The `detail-config` mounts of P03 and P05 fill the `scene-units` slot of `AgentConfigSection.vue` (P02's file; `AgentsWorkspace.vue` fills the slot). They render after the Config form's generated groups and before "Suggested starting prompts" and "Agent relationships", as direct children of the page's section grid, so each root element of a mount is one section with the same gap as the form's groups. The slot is outside the Config `<form>`: bring your own `AcornForm` and native form, and use `layout="sectioned"` on an `AcornConfigurationForm` so headings (h3, size `sm`), descriptions and full-width fields match. A mount that renders nothing leaves no gap. P14's `detail-config` mount stays after the whole Config section. |
| A reason on the page's save alert | Throw an error with a string `guidance` from your save preparation (P02's `ConfigFieldError` in `config.ts`). A refused save then reads "Couldn’t save changes. <guidance> Your unsaved changes are still available." Add `target: { label, section, selector }` to the same error and the alert offers "Go to <label>", which opens that section, focuses the control and centres it. The alert is an `AcornInlineAlert`: `warning` after a partial save (something was saved), `critical` otherwise. When it appears the page returns to its section heading, so the heading and the alert are both in view. After a confirmed save the same place says "Changes saved." until the next change. |

`useAgentScene()` returns the repository, the active scope, the scene registry, the existing workspace state (route, catalog, selection, detail, resources, navigation, leave guards), the layout settings, the companion, and the creation and edit sessions. `useSessionSnapshot(scene.edit)` gives a reactive snapshot.

### Opening an assigned resource's details (P13)

Read-only details of an assigned skill, artifact type, tool, knowledge base or guardrail open in the shared collection detail drawer. The assigned list stays mounted behind it with its current search, sort and filters.

```ts
import { openAssignedResourceDetails, openedResourceDetails } from "./edit/P13Open";

openAssignedResourceDetails(scene, { section, id: item.id, name: item.name, returnFocus: button });
```

| Field | Meaning |
| --- | --- |
| `section` | The resource type: `"skills"`, `"artifacts"`, `"tools"`, `"knowledge-bases"` or `"guardrails"`. |
| `id` | The record's exact catalog ID. Details are never looked up by name. |
| `name` | The display name, used for the drawer's title and label. A name that is blank or only repeats the ID is replaced by "Unavailable tool" (and so on), so no raw ID is shown. |
| `returnFocus` | The element focus returns to when the drawer closes, typically the control that opened it. |

- It is the same as `scene.companion.open({ owner: "P13", label: `${name} details`, dismissLabel: "Close resource details", subject: { section, id, name }, returnFocus })`. Extra `subject` fields are ignored.
- `openedResourceDetails(scene)?.id === item.id` is the row's `aria-expanded`.
- **Every assigned row, in all five sections, in read mode and in Edit, has exactly one control with the accessible name `View <resource name> details`** that opens the details through `openAssignedResourceDetails` (or the equivalent `scene.companion.open` call). Its visible text is the list's choice: the resource name, or "View" in a row's actions. No row has "Assigned" text of its own. A record missing from its catalog is named "Unavailable guardrail" (and so on) with no ID, in the row and in the control's name; `resourceTitle(section, id, name)` from `src/lib/agents/resource-details.ts` gives that name. P13's spec opens every overlay through this control, and `p13/every assigned row keeps its View details control` fails if a row loses it, gains a second one or shows "Assigned".
- A row that can be opened must be in `scene.workspace.resources.value[section]` with `assigned: true`. The drawer closes and moves focus to the page heading when its resource is no longer assigned there; a row shown optimistically before the resources read has it would open and close at once.
- No list emits `selectResource` any more: all five types call the opener themselves, and `AgentsWorkspace.vue` has no listener for it.
- Opening writes nothing, needs no Edit mode and changes no draft. Tool, knowledge-base and guardrail details read the catalog lists (`/agent/tools/catalog`, `/knowledge-bases`, `/tenant/guardrails`) and never request a record by ID; the fixture's `resource-details.ts` answers only `GET /skills/{id}`, `GET /skills/{id}/content` and `GET /artifact-types/{id}`.

## Browser tests run with two modules swapped

The local test server (`tests/browser/vite.config.ts`) serves `tests/browser/probes/probe-scenes.ts` in place of `src/lib/agents/scenes/test-only.ts`, and `tests/browser/probes/SceneProbe.vue` in place of `src/components/agents/SceneProbe.vue`. Both replacements do nothing unless a test sets `__agentSceneProbe` before the page loads, which only `tests/browser/agent-scene-seams.spec.ts` does. The application build has neither.

A scene must not rely on this. Do not set the flag in a scene spec, do not import from `tests/browser/probes/`, and do not use the `PROBE` scene, its `config.probe` slice or the probe's controls as if they were product. Your tests exercise your own scene through the production registry.

## Acorn gaps to file

| Component | Version | Defect | Workaround in this app |
| --- | --- | --- | --- |
| ButtonGroup | 0.87.53 | No segmented-control treatment: a connected group of pressed ghost buttons has no track or raised selected segment. (Evaluation run Pareto chart x axis) | `.evaluation-segmented` in `evaluation-visuals.css` draws the track and selected segment through button tokens. |
| Input | 0.87.53 | No slider (range) control. (Evaluation run accuracy target) | A native range input with an `acorn/no-raw-controls` disable and `accent-color` from a chart token in `evaluation-visuals.css`. |
| Chart | 0.87.53 | Coordinate axis labels take only fixed-digit formatting, so a cost axis cannot show a currency symbol. (Evaluation run Pareto chart) | None; tooltips and tables format currency. |
| Select | 0.84.3 | The native `<select>` is visually hidden with `position: absolute` and has no positioned ancestor, so it is laid out against `<body>`. In a long form inside a scroll container it makes the document taller than the viewport, giving the page a second scroll owner. | `position: relative` on `.agent-form-fields` in `agents.css`. Any other long form with a Select needs the same until Acorn contains the control. |
| ResourceAssignment | 0.84.3 | It decides whether its triggers and choices are usable from ancestor suppression (`inert`, `aria-hidden`), but observes only its own attributes. Rendered while a modal Drawer makes the page `aria-hidden` (phone navigation), it stays disabled after the Drawer closes. (P01, review D1) | `P01Assignment.vue` assigns a new `value` when an ancestor's `inert`/`aria-hidden` changes; no styling. Remove when Acorn observes ancestors. |
| ResourceAssignment | 0.84.3 | The title is always an `h3` at heading size `xl`; there is no heading-level option (Collection has `headingLevel`). Pages go from `h1` to `h3`. (P01, review D9) | None. |
| ResourceAssignment | 0.85.0 | A `status` other than `ready` is the only way to disable Add, the picker and every Remove, and since 0.85.0 it also replaces the assigned rows with the collection's loading or error panel. An immediate save therefore blanks the list, and an unconfirmed change cannot be read against its rows. (P12, P14; found when adopting 0.85.0) | `keepAssignedRowsInView` in `edit/P12AssignmentInternals.ts` hands the inner `acorn-collection` a `ready` result while there are rows; controls stay disabled. |
| ResourceAssignment | 0.85.0 | No slot beside Add and none between the header and the list (as before); 0.85.0 moved the header into `acorn-collection` (`slot="__collection-header"`), removed `data-acorn-assignment-header`, and made the Add controls' box a plain block. (P12) | `assignmentHostSlots` uses the new structure; `agents.css` lays the Add box out as a row when it holds Bulk actions. |
| TablerIcon | 0.85.0 | A fixed set of names; 13 starting-prompt icons the SDK's `PromptChipIcon` names map to are not in it (`tag`, `tags`, `flag`, `star`, `address-book`, `calendar-event`, `clipboard-check`, `bolt`, `filter`, `hash`, `layout-dashboard`, `chart-line`, `message-circle`). (P05) | `src/lib/app-icon-paths.ts` carries those Tabler outlines; `AppIcon.vue` draws them as Acorn draws its own. |
| ResourceAssignment | 0.84.3 | The picker search is internal and cleared on every open; a host cannot keep a query across closing the picker or a section change. (P01, review A5) | None. |
| ResourceAssignment | 0.84.3 | A selected ID absent from `resources` throws while rendering the combobox value (`resource.label` of undefined). | P01 adds a placeholder resource for each selected ID the catalog does not list. |
| SurfaceHeader | 0.84.3 | Actions are capped at `fit-content(50%)`, so two text buttons wrap under each other at 390px. (P01, review D4) | P01's Cancel is an icon-only button named “Cancel”. |
| ConfigurationForm | 0.84.3 | No searchable-select field kind and no way to place a host control inside a generated group. Its label style (14px, secondary colour) applies only to fields it generates, so a FormField beside it has FormField's own label (13px, default colour); the weight is the same. A collapsible group's heading is a Disclosure summary, which is set in from its sibling group headings. (P02) | The Config Model picker is a sibling FormField and Combobox between generated groups, with the FormField's visible label; outside Edit it is a one-field ConfigurationForm in display mode, so it matches. In Edit the size and colour difference is accepted so that the visible label is the one that names the input. None for the disclosure heading: the open and close behavior is required. |
| ConfigurationForm | 0.84.3 | An app `fieldErrors` entry is dropped when its field is edited or while an ancestor fieldset is disabled, and is not shown again unless a new record is assigned. Replacing `configuration` closes a collapsible group. (P02) | `AgentConfigSection.vue` assigns a new record after each edit and save, and passes `expanded` back from `disclosure-toggle`. |
| Combobox | 0.84.3 | A custom `statusMessage` shows in the ready state beside listed options. It has no display mode: a read-only Combobox keeps its chevron. FormField must wrap Combobox, not the other way round, or it logs a structure warning on connect (the supported order; not a gap). (P02) | No `statusMessage` while ready. Outside Edit, P02 renders a generated display field instead of the Combobox. |
| InlineAlert | 0.84.3 | Tones are `warning` and `critical` only; there is no success or neutral tone for a confirmation. (P02, design round 2) | "Changes saved." is plain `AcornText` in the notices area; the existing polite status announcement carries it to assistive technology. |
| MainContent | 0.84.3 | The constrained preset's scroller has no block-end inset, so the last control on a long page sits flush with the bottom and its focus ring is clipped. (P02, review 5c) | None: the fix is one line of page CSS in `agents.css`, which no scene edits. |
| SurfaceHeader | 0.84.3 | At 390px a record breadcrumb with a badge and three header actions wraps: the breadcrumb breaks, the badge splits and the actions stack (same 50% actions cap as above). (P02, review 5d) | None. |
| Toast | 0.84.3 | Placement is left to the host, and this app may not add component CSS, so a floating toast cannot be placed. | P01 shows “Agent created. The agents list couldn’t be refreshed.” in a Dialog. |
| ResourceAssignment | 0.84.3 | No bulk actions, no slot beside its Add button and none between its header and its list; no per-row or per-option disabled or busy state; `status: "loading"` on the `compact` surface replaces the options with the status message. (P12) | `edit/P12AssignmentInternals.ts` adds one host `div` as the first child of `[data-acorn-assignment-header-actions]` (the stack that holds Add) and one as the next sibling of `[data-acorn-assignment-header]` (the title and description), and `P12Assignments.vue` teleports Bulk actions and its notices into them. Nothing of Acorn's is restyled or moved. If either marker is missing, both render directly above the component instead. Browser tests check the positions at 1440 and 390 and the fallback. Acorn would need a header-actions slot and a slot for host status or notices between the header and the list. Every assignment control is disabled while one write is pending. |
| ResourceAssignment | 0.87.1 residual patch | The recorded package needs bounded resource identities, a separate responsive Description column and a trailing membership menu. | The Elements patch owns identity buttons, small icons, truncated-name tooltips, sorting and the Remove menu. Resource metadata supplies `icon`, `expanded` and `controls`; inspect requests expose their `opener` for focus return. P12 supplies the current detail state and uses this public identity action instead of adding a separate View button. Unavailable-resource consequences stay with the identity at narrow widths. The main agent's Approval property keeps its native column and independent control. |
| ResourceAssignment | 0.84.3 | The picker lists assigned items as selected (there is no add-only mode); its trigger text "Add" and its empty-state copy ("Choose resources to add them to this section.", shown even when the catalog is empty) are fixed; the table renders neither `group` nor a status badge; it has no empty-catalog message. Its row hint ("Press Enter or Space to inspect this resource…") is in the accessibility tree when `inspectable` is false. (P12) | An empty catalog gets a `statusMessage`. Rows are ordered by category. The category is not repeated in the description, because the same description is the picker option's, under its category heading. |
| ResourceAssignment | 0.87.0 | The host cannot close the picker: on the `drawer` surface the page behind is inert, so a host error about the choice just made is hidden until the user closes it. While `status` is `error` the picker shows its own "Retry" with no way to hide it. Nor is there a public way to focus the title. (P12) | P12 uses `drawer`. On a failed change, `closeAssignmentPicker` in `edit/P12AssignmentInternals.ts` activates the native Drawer close button before the notice's action takes focus; "Retry" does what the notice's Reload does; `focusAssignmentTitle` focuses the component's `h3`. Remove the dismissal reach-in when ResourceAssignment exposes a public close method. |
| Menu | 0.84.3 | Opened with the pointer and dismissed without choosing, focus does not return to its trigger. (P12) | `P12Assignments.vue` focuses the trigger on close when focus was left on the page or where it was before. |
| Stack | 0.84.3 | `align` is `stretch` or `start` only: an inline row cannot centre a Switch with its label. (P12) | None. |
| ReorderableList | 0.84.3 | A row has no slot for an action and its label is plain text, so a row cannot offer "View <name> details" (or any other row action) through the public contract. Items are `id`, `label` and `disabled` only: no description, badge or group. (P10) | None, and no reach-in: P10's ordered rows carry no action. A reorderable block's details open from "View" in the block library, which lists every such block; Remove, Duplicate and Add are in that details Panel. A required block, which the library does not list, has "View" on its own plain row. |
| ReorderableList | 0.84.3 | One list is one freely ordered set. It cannot hold a block that stays in place between others, or blocks that may only be ordered within a group, so a move or drop across such a boundary cannot be expressed inside one list. (P10) | One list per run of blocks that can be reordered among themselves; required and fixed blocks are plain List rows between the lists. A drop outside the dragged block's own list is cancelled by the component. |
| ReorderableList | 0.84.3 | Every `items` assignment is announced in the visible status line, the first one included, because the Vue binding assigns `items` after the element is connected. A `messages.replaced` formatter cannot return nothing, and the binding assigns `items` before `messages`, so the first line is always the default "Items updated by the app. Any pending move was cancelled." (P10) | `P10OrderRun.vue` supplies a `replaced` message that is true whenever it shows ("3 blocks in this group.") and sets `messages` on the element in its ref callback, before the binding assigns `items` (P06 does the same). A list with one block is not rendered as a ReorderableList at all. |
| ReorderableList | 0.84.3 | It inherits the host's font and has no size option, so its rows and status line render at the page's base size (1rem) beside `sm` and `md` Text. Page CSS may not set fonts. (P10) | The plain rows between the lists use Text `lg` so the prompt order has one text size. None for the status line. |
| Heading | 0.84.3 | The smallest size is `sm`. A section (h3) with sub-sections (h4) and groups (h5) has one heading size for all three levels. (P10) | None. |
| Disclosure | 0.84.3 | The summary inherits the host's font; `size` changes only its padding and chevron. Inside a `control-size="sm"` Form its label is set at the page's base size (1rem) beside 13px field labels and legends, so an optional group reads as larger than the fields around it. Page CSS may not set fonts, the label is a string with no slot, and Text refuses to wrap anything but one `p` or `span` (it logs a warning), so the size cannot be inherited from it either. (P11) | None. |
| Chart | 0.87.53 | The heatmap cannot activate or focus a single cell, so a cell cannot open its attempt. (Evaluation run Overview) | `EvaluationAttemptMatrix.vue` is a `role="grid"` of named native buttons with a roving tabindex; its paint and focus ring are in `evaluation-visuals.css` under one stylelint waiver. |
| Chart | 0.87.53 | The scatter has no interval bands, no point selection or inspection event and no per-point label. (Evaluation run Overview) | Candidate selection comes from the leaderboard; the 95% interval is text in the leaderboard and candidate panel; points are named in the tooltip and the accessible data table. |
| (none) | 0.87.53 | No proportion or stacked bar component for a handful of counts in a table row or summary. (Evaluation run Overview and Failures) | `EvaluationOutcomeBar.vue` and the failure-queue strip are app-drawn from published chart tokens in `evaluation-visuals.css`; each has a text or accessible-name equivalent. |

Add a row when your scene finds another. Do not work around an Acorn defect with app-owned component styling; report it here and ask.

## Procedure: red, then green

1. **Read.** Your manifest, each row in `docs/behaviors.json`, the catalog workflows and your checkpoints. Note any row whose definition is unclear or conflicts with the installed SDK; do not silently reinterpret it.
2. **Write the tests.** One Playwright test per Behavior ID, titled exactly `sdk/<behavior-id>`, in your spec. Remove the placeholder test. Each test drives the real app and SDK and asserts what the user sees, what was sent on the wire, and, for a save, what a reload reads back. Cover the row's conditions and combination matrix as cases inside that one test.
3. **Prove red.** Run your spec and confirm every test fails on its behavior assertion, not on a typo, a missing import or a timeout that would also hide a real failure. Commit the red tests on their own and keep the output for your report.
4. **Implement.** Acorn components only, wired through your repository module to the real SDK. No fixture-only success paths in application code.
5. **Prove green,** then run every gate below.

Check coverage at any time:

```bash
node scripts/agent-scenes.mjs coverage --scene pNN
```

It exits 1 unless every ID in the scene has exactly one countable test. It lists IDs with no test; IDs with more than one (including two in one file, which stops Playwright listing that file); tests that do not count because they are skipped, `fixme`, skip themselves when run, have an empty body, or never assert (if the assertions are in a helper the test calls, say so in a comment containing "asserts in"); tests in another scene's spec; other scenes' IDs in your spec; and `sdk/` titles that are not registered. Add `--report` to print the listing without failing. The whole-scope check (`pnpm scenes:coverage`) is not part of `pnpm test` yet, because it cannot pass until all 17 scenes have merged; the coordinating session adds it then.

## Gates

All of these, on Node 24.15.0, before you open the PR:

1. `pnpm test` passes.
2. `pnpm build` passes.
3. `AGENTFLOW_LOCAL_TEST_PORT=52NN pnpm test:browser` passes in full, including every earlier scene's tests.
4. `node scripts/agent-scenes.mjs coverage --scene pNN` exits 0: each of your IDs has exactly one countable test and your spec holds nothing else titled `sdk/`.
5. No new `acorn-` console warning. Use `acornWarnings(page)` in tests that render new UI.
6. The PR targets `andy-codex/agent-create-edit-integration`, not `main`. Do not merge it.
7. The PR receives an adversarial review and a product-design grade against Acorn `context/product-design/grading.md`. **A or higher is required** to merge.
8. No row's `e2e`, `preview`, `approval` or `manual_qa` status changed.

## Report: `docs/workflows/scenes/pNN-report.md`

Commit this file in your PR, with these headings:

```markdown
# PNN <scene title>: scene report

- Branch and PR:
- Base commit on the integration branch:
- Date:

## Result
Behaviors in the manifest, tests written, passing, failing or skipped. Gate results with the exact commands and counts.

## Red evidence
The command and summarized output showing every test failing before implementation, with the red commit SHA.

## What was built
Components, repository operations and SDK methods used, fixture handlers added.

## Definition problems and SDK gaps
Rows that were unclear, contradicted the installed SDK, or could not be implemented as written. One line per Behavior ID: what, why, what you did instead.

## Coverage limits
Combinations from a row's matrix that were not exercised, and the residual risk.

## Changes outside owned files
Every edit to an existing shared file or existing test assertion, and why.

## Not connected verification
A statement that the results are local, against synthetic Auth0 and Core boundaries, and that no registry status was advanced.

## Follow-ups
Work for a later scene or the coordinating session.
```
