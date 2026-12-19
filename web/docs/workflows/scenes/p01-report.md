# P01 Create workspace, identity and local selections: scene report

- Branch and PR: `claude/p01-create-workspace` → `andy-codex/agent-create-edit-integration` (PR link in the PR itself)
- Base commit on the integration branch: 63489bd
- Date: 2026-11-13

## Result

40 behaviors in the manifest, 40 tests written (`sdk/<behavior-id>`), 40 passing, 0 failing, 0 skipped.

| Checkpoint | Tests | Passing |
| --- | --- | --- |
| P01.A open, cancel, reopen, denied | 4 | 4 |
| P01.B defaults, identity, label/colour, parents, model | 9 | 9 |
| P01.C sections | 7 | 7 |
| P01.D resource snapshots and searches | 17 | 17 |
| P01.E guardrail defaults and catalog states | 3 | 3 |

Gates, Node 24.15.0:

- `AGENTFLOW_LOCAL_TEST_PORT=5201 npx playwright test --config playwright.local.config.ts tests/browser/agent-create-edit/p01-create-workspace.spec.ts`: 40 passed.
- `pnpm test`: 175 passed, 0 failed (after merging PR #24).
- `pnpm build`: passes.
- `AGENTFLOW_LOCAL_TEST_PORT=5201 pnpm test:browser`: 276 passed, 0 failed (after merging PR #24) (after the seam-test update below). The `DataCloneError` console line in that run comes from the seam spec's deliberate `uncloneable` probe, not from P01.
- `node --experimental-strip-types --test tests/agents-p01-create.test.ts`: 7 passed (flow, hidden KBs, stale scope switch, uncertain check against a snapshot, changed defaults, refresh failure).
- `node scripts/agent-scenes.mjs coverage --scene p01`: 40/40 covered, exit 0.
- No `acorn-` warnings: every P01 test asserts `acornWarnings(page)` is empty.

## Red evidence

Red commit c56d755 (tests and the P01 fixture module only). `AGENTFLOW_LOCAL_TEST_PORT=5201 npx playwright test … p01-create-workspace.spec.ts`: **40 failed, 0 passed**. Every test failed on its first behavior assertion, the creation entry (`expect(getByRole('button', { name: 'New agent' })).toBeEnabled()` / `toBeVisible()`), because no New agent action existed. No import, typo or fixture failure.

## What was built

- **Route and entry.** `scenes/p01.ts` claims `create-workspace`. The one New agent entry is the agents table's existing Collection primary action, enabled only when the catalog is loaded and `permissions.create` is true; P01's `list` wrapper handles its `collection-action-request` (the repository must also be live). P01's `permissions` grants `create` at tenant scope and returns nothing elsewhere, so it never overrides a denial or a later scene's decision (P16 viewers); creation is tenant-level until P07 adds descendant-scope setup. Opening the create URL directly starts a fresh draft when permitted, otherwise shows “You can’t create an agent right now” with a way back.
- **Draft.** Everything is in the creation session (slices declared in `src/lib/agents/create.ts`): `config.identity`, `config.parents`, `config.model` ("" = Default), `resources.skills|artifacts|tools|knowledge-bases`, `resources.guardrails` {useDefaults, ids}, and `create.resolved` (written by Create just before the request). Cancel drops it; reopening starts fresh on Config with earlier errors cleared and reads the models and tenant default guardrails again. A leave guard asks before leaving would drop a changed draft (Discard only; it cannot be saved), and while a create that may have happened is unchecked; that create is kept, and New agent returns to it with **Check whether it was created**.
- **Components** (Acorn only, no app CSS added): `P01CreateWorkspace.vue` (regions, shared reads, Create), `P01Identity.vue` (ContentSection, Form, FormField with native input/textarea, ColorPicker in defined mode), `P01Assignment.vue` (ResourceAssignment, drawer surface, for the five resource types and parents). Guardrails use Switch, InlineAlert, ContentSection and List.
- **Identity rules.** Create is disabled unless the trimmed name is 2–50 and the trimmed description is 1–500. Each field’s help text gives the bounds and remaining or over-limit count; the field error appears only past the maximum. No banner.
- **Reads** (repository, `create.ts`): `creationModels` → `models.list()`; `creationCatalog(kind)` → `skills.list`, `artifacts.list_types`, `tools.catalog`, `knowledge_bases.list`; `creationGuardrails` → `settings.list_guardrails`. Each catalog is read and fails on its own. Models and tenant guardrails load when creation opens; resource catalogs load when their section is first shown and are read again when a failed section is revisited. Loading, failed (with Retry) and confirmed empty are distinct.
- **Create flow API** (`src/lib/agents/create.ts`, framework-free; P07 extends it in wave 4 without editing `P01*.vue`):
  - `createFromDraft(flow)` reads the models and, with tenant defaults on, the default guardrails afresh; resolves Default; writes `create.resolved`; calls `flow.submit()` (`scene.submitCreation()`). Returns a `CreationResult`: `blocked` (nothing sent), `created {id}`, `rejected`, `uncertain`, `absent`, or `stale` (the session or scope changed while waiting; dropped without touching the new workspace).
  - Right before the request, `createFromDraft` lists every specialist under the main agent (`creationSpecialists`, the same read the check uses, not the scope-filtered catalog) and keeps their IDs in `create.resolved.specialistsBefore`. SDK 2.2.23 has no idempotency key or client request ID on `agents.subagents.create`, so this snapshot is the only way to tell a new agent apart.
  - `checkUncertainCreation(flow, chosen?)` lists them again and counts only specialists that were not in the snapshot and have the sent name and description. None: the draft is editable again. One or more: `ambiguous` with the candidates, because the lost answer was the only proof of which agent is ours and another admin may have created a same-named one meanwhile; the page asks the user to open one (“Open the agent created …”) or keep the draft (“None of these — keep my draft”), and nothing closes until they choose. Confirming one runs `session.reconcile(id)` and the remaining setup (no second create). If a future SDK answer or idempotency key identifies the agent, that should replace the question. Creation is tenant-level, so scope cannot narrow the match further.
  - Before sending, the default guardrails are read again; if they differ from the ones the page shows, Create stops, says so and refreshes the Guardrails section (review N3).
  - `finishCreated(session, id, host)` refreshes the list; if that fails, `host.retainCreated` keeps the earlier list plus the created row (`knownAgent`), then closes the session and opens the detail. The page then shows “Agent created. The agents list couldn’t be refreshed.” with Retry (P07.C).
  - `CreationFlow` = `{ session, repository, submit, current, knowledgeBases }`; messages are in `creationMessages`. The component only renders results; it keeps the Create and Cancel buttons and the notices.
- **Create.** Settles Default model (first model with `available !== false` and `provider_accessible !== false`) and, with tenant defaults on, the tenant’s default guardrails (`enabled` in tenant settings), then calls `scene.submitCreation()`. P01’s `createPayload` sends name, description, label, icon_color, parent_ids, `llm_config.model` and all five ID arrays (empty arrays included). A failed model or guardrail read, or no executable model, stops before any request with an explanation and keeps the draft. On a confirmed create P01 reloads the catalog, closes the session and opens the new agent’s detail. A hidden Knowledge Bases section (`scene.layout.create.hiddenSections`, P16's flag) sends `kb_ids: []`, and its URL shows “This section isn’t available” with a way back to Config.
- **Repository.** `createSpecialist` → `agents.subagents.create(mainAgentId, input)` through `context.writer().send`, and records the new handle so its detail can open even if the following list read fails. `findCreatedSpecialist` → `agents.subagents.list`; `knownAgent` returns a known row.
- **Fixture** (`tests/fixtures/sdk/create.ts`): `GET /api/v1/models` with `setCreationModels`/`modelInfo`, and `seedCreationCatalogs` (two of each resource type, one default-on and one default-off tenant guardrail). All shapes were checked against the installed SDK parsers.

## Definition problems and SDK gaps

- `config.agents.create.open.denied`: there is no SDK read for a manager/viewer role. Tested: agents loading, agents failed, a direct create URL while denied, and a product scope where create is not permitted. Viewer/manager variants are P16’s.
- `config.agents.create.section.knowledge-bases`: Core `GET /api/v1/features` returns only `goals`, and the SDK has no Knowledge Bases flag. P01 treats KBs as enabled unless `scene.layout.create.hiddenSections` hides them; then `kb_ids` is sent as [] (unit test) and the section URL shows the hidden state. Nothing in the product sets the flag yet, so the hidden variant has no browser test; it is P16’s.
- `config.agents.create.guardrail-defaults` / `guardrails.restore`: the SDK requires `guardrail_ids` on create, so “tenant defaults” cannot be sent as undefined (the source draft did). P01 resolves it at submission to the tenant guardrails whose `enabled` is true. If the tenant read failed, Create is blocked.
- `config.agents.create.default-resolution`: P01 implements only “first executable runtime model”. The scoped-default/pinned/selected priority and the reviewer Default belong to P02/P04. “Required capabilities” is not checked beyond `available` and `provider_accessible`; no capability requirement is defined for specialists.
- `config.agents.create.defaults`: reflection and dispatch approval are not sent by P01 (P04/P02 own those fields); Core defaults are off. The source’s default `llmConfig` is `{}` (agentflow-ui df5bb35, `subAgentDraft.ts`), so P01 sends `llm_config: { model }` only.
- `config.agents.create.section.instructions`: P01 renders the Instructions section and mounts P06; the custom-instructions field and prospective builder are P06’s, so this test asserts the section, draft retention and no writes, not P06’s content.
- `config.agents.create.catalog-partial`: there is no per-catalog Retry in the source (G17). The Retry in each picker is a standalone correction.

## Coverage limits

- Unresolved scope (a `ScopePath` with `resolved: false`) and descendant-scope creation are not exercised; P01 permits creation at tenant scope only.
- Covered here because P01's flow handles them: a lost create answer (leave guard, reopen, check absent and found) in `reopen`, and a failed list refresh after Create in `default-resolution`. Rejected-with-detail, pending-create guards and scope setup are P07’s.
- A5 (low): Skills/Artifacts searches are not kept across closing the picker or changing section. Acorn ResourceAssignment clears its picker query on open and has no property to restore it; see Acorn gaps.
- Same-name tools (G11) are not exercised in the creation picker; P01’s tests use distinct names.
- Phone-width creation is not separately asserted beyond what the foundation seam spec covers.

## Changes outside owned files

- `tests/agent-scene-registry.test.ts`, test “the registry lists all seventeen scenes once…”: two assertions changed because P01 deliberately claims `create-workspace` (not `list-header-actions`) and grants `create` at tenant scope.
- `tests/browser/agent-scene-seams.spec.ts`, test “foundation/seams without the probe the application registers nothing extra”, updated at the coordinating session's request (this test's hunk only). Its create-route lines held only while nothing claimed `create-workspace`; P01 now claims it and its own spec covers the route. They are replaced with checks that, with the probe off, a saved agent's Config shows no probe group or field (“Probe settings”, “Probe reflection”), no scene companion Panel, the split in `primary` view and the `constrained` body preset. The “no Create agent link” check is kept.
- `src/components/agents/AgentsWorkspace.vue`, create header only (D4, asked for by the coordinating session): the create heading no longer shows the agent icon. The detail header is untouched.
- `docs/workflows/scenes/README.md`, “Acorn gaps to file”: six rows added at the coordinating session's request (D1, D9 and the other gaps P01 found).
- `src/components/agents/AgentsTable.vue` (owned by P14 from wave 3), approved by the coordinating session: the Collection's New agent `primaryAction` was hard-coded `disabled: true`; it is now disabled while the catalog loads or failed, or when `permissions.create` is not true (read through `useAgentScene().workspace.catalog`). Its activation bubbles to P01's `list` wrapper, and when it is disabled the Collection description says “You can’t create agents in this scope.” (D7). Reason: one New agent entry instead of a duplicate header button. The two `agents.spec.ts` assertions on the disabled entry were not changed and pass.

## Not connected verification

All results are local, against synthetic Auth0 and Core HTTP boundaries with the real app and installed SDK 2.2.23. No `docs/behaviors.json` status was advanced.

## Acorn gaps to file

Recorded in the README's “Acorn gaps to file” table: ResourceAssignment ignores ancestor `inert`/`aria-hidden` changes (D1; P01 re-assigns its value, no styling), has a fixed `h3` title (D9), clears its picker search on open (A5) and throws for a selected ID missing from `resources`; SurfaceHeader caps actions at half the width (D4); Toast needs host placement CSS (A3 uses a Dialog). FormField has no remaining-character feedback, and ConfigurationForm rebuilds controls when `helpText` changes, so Identity uses Form/FormField.

## Design decisions (product-design grade round)

- **Cancel (D3).** The source discards directly: catalog W01 “Cancel discards the session” and row `config.agents.create.cancel` (“The creation draft and errors are cleared”). P01 keeps that: Cancel is the explicit discard, while leaving by navigation with a changed draft asks first. An uncertain create is never discarded by Cancel; it goes through the leave guard.
- **Leave dialog (D2, re-check N2).** P01's guard has no `save`, so P08's dialog (merged from PR #24) makes Discard primary, disables Save changes and says “The new agent can’t be saved from here. Discard or keep editing.” While a create is uncertain the guard's `mode()` is `"uncertain"`: the dialog asks “Leave without confirming?” (“The new agent may already have been created. Leave and check later, or stay.”), Leave keeps the create for checking without calling `discard`, and in-app navigation is guarded only when it leaves the creation page, so later navigation is not asked again. Leaving the workspace (scope change, sign-out, reload, close) stays guarded from any page while a create is uncertain, because it would drop the create left for checking (targeted check F2). Both are tested in `cancel` and `reopen`. P01 does not edit the dialog.
- **Header at 390 (D4).** Cancel is an icon-only button named “Cancel” so both actions fit the header's actions column; the create heading drops the agent icon (a new agent has none), so the breadcrumb no longer puts the icon on its own line. The breadcrumb's wrapping beside the menu button comes from the shared header CSS, which the detail header has too.
- **Instructions (D5).** One line, “Instructions can be added after the agent is created.”, with P06's mount below. Depends on P06 for creation-time instructions.
- **Denied state (D10).** The denied body shows a reason and Go to agents. The section links stay: they belong to the foundation navigation, and hiding them through `hiddenSections` would also hide the foundation seam test's probe sections. Follow-up for the coordinating session if the links should go.
- **Colours (D12).** Icon colours are read at runtime from Acorn's Avatar palette tokens (`--acorn-avatar-palette-light-*-foreground`); no colour values in app source.

## Follow-ups

- Design re-grade lows (93.4, A) not fixed in P01:
  - F6 (Acorn): at 390, ResourceAssignment's selected table scrolls sideways and Remove is partly off-screen.
  - F7: the pickers share one document observer for `inert`/`aria-hidden`; it is a workaround for the Acorn gap and goes when Acorn observes ancestor suppression.
  - F8: a denied create route still shows the foundation's section links (see Design decisions).
  - F9 (Acorn): ResourceAssignment's empty text reads “No applied guardrails assigned”.
  - F10: at 390, a long breadcrumb wraps under the menu button in the shared header (detail header too).
  - F5, partly: “Agents list not refreshed” after a failed refresh is still a Dialog, now with `role=status`, because P01 has no region on the detail page and Toast needs host placement CSS. A non-modal notice needs a detail-page mount for P01 or P07.
- Future scenes (targeted check F3): if an uncertain create is left while another guard holds unsaved work, P08's dialog uses its “discard” form, and its Discard does not drop the uncertain create (the guard keeps it). Not reachable today; a scene adding a second creation-time guard should check it.
- P07 (review N4): after a failed list refresh, `retainCreated` writes the workspace's catalog itself (earlier rows plus the new one) and the list then shows no error. P07 should own this recovery, ideally through a workspace method rather than writing its state.
- P07: extend the Create flow API in `create.ts` (scope setup via `createSetup`, recovery messages); the buttons in `P01CreateWorkspace.vue` call it and render `CreationResult`. P07 also widens `create` beyond tenant scope. `createSpecialist` confirms through the list and detail reads that follow, not a dedicated read.
- P02: set the model through the `config.model` slice (P01 owns `llm_config.model`) and reuse the fixture’s `/api/v1/models` handler. Replace `resolveModel` with the full priority (coordinate, since `create.ts` passes to P07). P02 hosts any `composeConfigForm(…, "create")` fields in the create-config region.
- P16: Knowledge Bases flag (`hiddenSections`) and viewer/manager gating of New agent.
