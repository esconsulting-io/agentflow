import { agentModelPicker, chooseAgentModelSetting, modelSelectionLabel } from "./helpers";
import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import type { Page } from "@playwright/test";
import { acornWarnings, agentsPath, agentsReady, callsTo, connect, deferred, detailPath, expect, expectCalls, expectNoWrites, expectSavedAndRead, isWrite, mark, openSpecialist, reloadAndReadBack, rootId, specialistId, test, wirePaths, writeSequence, writes } from "./helpers";
import type { SdkApiFixture } from "./helpers";

// P08 · Saved detail, edit session and leaving — 18 behaviors, listed in docs/workflows/scenes/p08.json.
// Local, against synthetic Auth0 and Core boundaries; not connected verification.

const calendarTool = { id: "90000000-0000-4000-8000-000000000012", name: "Calendar lookup", description: "Reads calendar availability", available: true };
const withCalendarTool = (api: SdkApiFixture) => { api.state.catalogs.tools.push({ ...calendarTool }); };
/** Scoped availability off for the specialist (ScopedResourceBinding, as the relationships handler writes it). */
const unavailable = (api: SdkApiFixture) => { api.state.effective.resource_bindings.push({ id: "binding-off", provider: "standalone", scope_type: "tenant", scope_id: "tenant", resource_type: "sub_agent", resource_id: specialistId, binding_action: "override", binding_document: { enabled: false }, inheritance_policy: "inherit", included_external_scope_ids: [], excluded_external_scope_ids: [], created_at: null, updated_at: null }); };
const specialistConfig = `${wirePaths.specialist}`;
const specialistPatch = `PATCH ${wirePaths.specialist}`;
const displayName = (id: string) => `PATCH /api/v1/agents/${id}`;
const instructionsPut = `PUT ${wirePaths.specialist}/prompt-blocks`;

const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
/** The header's leave-Edit control. */
const cancelButton = (page: Page) => page.getByRole("banner").or(page.locator("acorn-surface-header")).getByRole("button", { name: "Cancel", exact: true }).first();
/** The header Save for the section in view (asserts in callers). */
/** Leave Edit from the header: Cancel must be there to press. */
async function cancelEditing(page: Page) { await expect(cancelButton(page), "the header offers Cancel while editing").toBeVisible();await cancelButton(page).click(); }
const sectionSave = (page: Page) => page.getByRole("button", { name: /^Save (config|instructions)$/ });
const nameBox = (page: Page) => page.getByRole("textbox", { name: "Name", exact: true });
const descriptionBox = (page: Page) => page.getByRole("textbox", { name: "Description", exact: true });
const instructionsBox = (page: Page) => page.getByRole("textbox", { name: "Agent instructions", exact: true });
const leaveDialog = (page: Page) => page.getByRole("dialog", { name: "Unsaved changes", exact: true });
const status = (page: Page, text: "Unsaved changes" | "No unsaved changes") => page.getByRole("main").getByText(text, { exact: true });
const sections = (page: Page) => page.getByRole("navigation", { name: "Agent sections", exact: true });
async function goSection(page: Page, label: "Agent Settings" | "Instructions" | "Tools") {
  await sections(page).getByRole("link", { name: new RegExp(`^${label}`) }).click();
  // P09: Instructions opens on its view switch (Full Preview outside Edit, Block Preview in Edit).
  if (label === "Instructions") await expect(page.getByRole("tablist", { name: "Instruction views", exact: true })).toBeVisible();
  else await expect(page.getByRole("heading", label === "Tools" ? { name: "Tools", exact: true, level: 3 } : { name: "Identity", exact: true })).toBeVisible();
}
/** P09: the saved instruction text is in Block Preview's "Agent instructions" section. Selects that view. */
async function savedInstructions(page: Page) {
  await page.getByRole("tab", { name: "Block Preview", exact: true }).click();
  return page.getByRole("region", { name: "Agent instructions", exact: true });
}
async function backToAgents(page: Page) { await page.getByRole("link", { name: "Back to agents", exact: true }).click(); }
/** Config keeps its controls editable after returning to confirmed values. */
async function expectSavedConfig(page: Page, name: string, description = "Authoritative saved description") {
  await expect(page.getByRole('button',{name:'Save changes',exact:true})).toHaveCount(0);
  await expect(nameBox(page)).toBeEditable();await expect(nameBox(page)).toHaveValue(name);
  await expect(descriptionBox(page)).toHaveValue(description);
  await expect(page.locator("#agents-page-heading")).toContainText(name);
}
/** P12: an assigned tool is a row of the "Selected Tools" table. */
const assignedTool = (page: Page, name: string) => page.getByRole("table", { name: "Selected Tools", exact: true }).getByRole("rowheader").filter({ has: page.getByText(name, { exact: true }) });
async function assignCalendarTool(page: Page) {
  await goSection(page, "Tools");
  // P12: assignment is immediate. Choosing the tool in the Add picker saves it; there is no dialog to save.
  await page.getByRole("button", { name: "Select tools", exact: true }).click();
  const picker = page.getByRole("dialog", { name: "Select tools", exact: true });
  await picker.getByRole("checkbox", { name: /Calendar lookup/ }).click();
  await page.keyboard.press("Escape");await expect(picker).toBeHidden();
  await expect(assignedTool(page, "Calendar lookup")).toBeVisible();
}

test("sdk/config.agents.create.configure-disabled", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(context, page, undefined, api => { withCalendarTool(api);unavailable(api); });await openSpecialist(page);
  const availability = page.getByRole("definition").filter({ hasText: /^(Available|Unavailable)/ });
  await expect(availability).toContainText("Unavailable");
  const since = mark(api);
  // A Config setting saves while the agent stays unavailable.
  await enterAgentEdit(page);await descriptionBox(page).fill("Saved while unavailable");
  await sectionSave(page).click();await expect(status(page, "No unsaved changes")).toBeVisible();
  // An assignment saves too.
  await assignCalendarTool(page);
  const sent = writes(api, since);
  expect(sent.map(call => `${call.method} ${call.path}`)).toEqual([specialistPatch, `PUT ${wirePaths.specialist}/tools/90000000-0000-4000-8000-000000000012`]);
  for (const call of sent) expect(Object.keys(call.body)).not.toContain("enabled");
  expect(sent[0].body).toEqual({ description: "Saved while unavailable" });
  expect(sent[1]).toMatchObject({method:"PUT",path:`${wirePaths.specialist}/tools/${calendarTool.id}`,body:{}});
  expect(writes(api, since).some(call => /availability|enable|scopes\/.*binding/i.test(call.path))).toBe(false);
  expect(api.state.effective.resource_bindings.filter(binding => binding.resource_id === specialistId).map(binding => binding.binding_document)).toEqual([{ enabled: false }]);
  await expect(availability).toContainText("Unavailable");
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(reloaded.getByRole("heading", { name: "Tools", exact: true, level: 3 })).toBeVisible();
    await expect(assignedTool(reloaded, "Calendar lookup")).toBeVisible();
    await expect(availability).toContainText("Unavailable");
    await goSection(reloaded, "Agent Settings");await expect(descriptionBox(reloaded)).toHaveValue("Saved while unavailable");
  });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.edit.start", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(context, page);await openSpecialist(page);const since = mark(api);
  await expect(nameBox(page)).toBeEditable();
  await enterAgentEdit(page);
  // The header: Cancel and Save changes, which is disabled until something is dirty.
  await expect(cancelButton(page)).toBeVisible();await expect(cancelButton(page)).toBeEnabled();
  await expect(editButton(page)).toHaveCount(0);
  const save = page.getByRole("button", { name: "Save changes", exact: true });
  await expect(save).toBeDisabled();await expect(status(page, "No unsaved changes")).toBeVisible();
  // Configuration and instruction drafts are editable.
  await expect(nameBox(page)).toBeEditable();await expect(nameBox(page)).toHaveValue("SDK Specialist");
  await goSection(page, "Instructions");
  await expect(instructionsBox(page)).toBeEditable();await expect(instructionsBox(page)).toHaveValue("Authoritative saved instructions.");
  await expect(save).toBeDisabled();
  await instructionsBox(page).fill("A started draft");
  await expect(save).toBeEnabled();await expect(status(page, "Unsaved changes")).toBeVisible();
  // One group of edit actions with Save changes as its only primary action, on every section.
  const actions = page.getByRole("group", { name: "Edit actions", exact: true });
  for (const label of ["Instructions", "Tools"] as const) {
    await goSection(page, label);
    await expect(actions.locator('acorn-button[data-acorn-button-variant="primary"]')).toHaveCount(1);
    await expect(actions.locator('acorn-button[data-acorn-button-variant="primary"]')).toContainText("Save changes");
  }
  await goSection(page, "Instructions");await expect(actions.getByRole("button")).toHaveText(["Evaluate draft", "Save instructions", "Cancel", "Save changes"]);
  // At phone width the actions wrap as one group, inside the page.
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(actions.getByRole("button")).toHaveText(["Evaluate draft", "Save instructions", "Cancel", "Save changes"]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  for (const button of await actions.getByRole("button").all()) expect(await button.evaluate(element => { const box = element.getBoundingClientRect();return box.left >= 0 && box.right <= window.innerWidth; })).toBe(true);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.edit.saved-values", async ({ page, context }) => {
  const gate = deferred();
  const { api } = await connect(context, page, undefined, api => {
    api.setBeforeRequest(async call => { if (call.path === specialistConfig) await gate.promise; });
    api.state.configs[specialistId].llm_config = { model: "saved-detail-model", temperature: 0.2, reasoning: { mode: "effort", effort: "low" } };
    api.state.configs[specialistId].verbosity = "low";
  });
  await agentsReady(page);await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  // The summary is shown first; the form waits for the detailed configuration.
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
  await expect(page.getByRole("heading", { name: "Loading agent details…", exact: true })).toBeVisible();
  await expect(editButton(page)).toBeDisabled();
  await expect(descriptionBox(page)).toHaveCount(0);
  gate.resolve();
  await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
  await expect(descriptionBox(page)).toHaveValue("Authoritative saved description");
  await expect(modelSelectionLabel(agentModelPicker(page))).toHaveText("saved-detail-model");
  await enterAgentEdit(page);
  await expect(nameBox(page)).toHaveValue("SDK Specialist");
  await expect(descriptionBox(page)).toHaveValue("Authoritative saved description");
  await expect(modelSelectionLabel(agentModelPicker(page))).toHaveText("saved-detail-model");
  await expect(agentModelPicker(page)).toContainText("Low");
  await expectCalls(api, `GET ${specialistConfig}`, { atLeast: 1 });
});

test("agent Config loads with a child's structured reasoning and preserves it on an unrelated save", async ({ page, context }) => {
  const reasoning = { mode: "budget", reasoning_budget_tokens: 1024 } as const;
  const { api } = await connect(context, page, undefined, api => {
    api.state.configs[specialistId].llm_config = { ...api.state.configs[specialistId].llm_config, reasoning };
  });
  await agentsReady(page);
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await expect(page.getByRole("list", { name: "Selected Child agents", exact: true }).getByRole("listitem")).toHaveText(["SDK Specialist"]);

  await backToAgents(page);
  await openSpecialist(page);
  await expect(agentModelPicker(page)).toContainText("Budget (1,024 tokens)");
  await enterAgentEdit(page);
  const since = mark(api);
  await descriptionBox(page).fill("Reviews candidate answers");
  await chooseAgentModelSetting(page, "Reasoning effort", "Default");
  await chooseAgentModelSetting(page, "Reasoning effort", "Budget (1,024 tokens)");
  await expect(descriptionBox(page)).toHaveValue("Reviews candidate answers");
  await sectionSave(page).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(writes(api, since).map(call => call.body)).toEqual([{ description: "Reviews candidate answers" }]);
  expect(api.state.configs[specialistId].llm_config.reasoning).toEqual(reasoning);
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(descriptionBox(reloaded)).toHaveValue("Reviews candidate answers");
    await expect(agentModelPicker(reloaded)).toContainText("Budget (1,024 tokens)");
  });
});

test("sdk/config.agents.edit.tab-drafts", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);await nameBox(page).fill("Tab draft name");
  await goSection(page, "Instructions");await instructionsBox(page).fill("Tab draft text");
  // An unrelated section still reports the drafts held elsewhere.
  await goSection(page, "Tools");await expect(status(page, "Unsaved changes")).toBeVisible();
  await goSection(page, "Agent Settings");await expect(nameBox(page)).toHaveValue("Tab draft name");
  await goSection(page, "Instructions");await expect(instructionsBox(page)).toHaveValue("Tab draft text");
  // Header Save changes, pressed from a section that shows neither draft, saves every dirty domain.
  await goSection(page, "Tools");
  const saveAll = page.getByRole("button", { name: "Save changes", exact: true });
  // A failure is reported where the user acted, and focus stays on the usable Save.
  let since = mark(api);api.failNth(isWrite, 1, 400);
  await saveAll.click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText("still available");
  expect(writeSequence(api, since)).toEqual([instructionsPut]);
  await expect(saveAll).toBeEnabled();await expect(saveAll).toBeFocused();
  // While it runs, only the pressed button shows it is busy.
  since = mark(api);
  const held = api.hold(`PATCH /api/v1/agents/${specialistId}`);
  await saveAll.click();await held.held;
  await expect(page.locator('button[aria-busy="true"]:visible')).toHaveCount(1);
  await expect(page.locator('button[aria-busy="true"]:visible')).toHaveText("Save changes");
  held.release();
  await expectSavedAndRead(page);
  expect(writeSequence(api, since)).toEqual([instructionsPut, displayName(specialistId)]);
  // Edit has ended (P15, config.agents.edit.save-done); focus moved to Edit agent instead of the page.
  await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
  await expectAgentReadState(page,true);await enterAgentEdit(page);
  // A section Save shows loading only on itself, not on Save changes (re-check N4).
  await goSection(page, "Agent Settings");await nameBox(page).fill("Tab draft renamed");
  const sectionHeld = api.hold(`PATCH /api/v1/agents/${specialistId}`);
  await sectionSave(page).click();await sectionHeld.held;
  await expect(page.locator('button[aria-busy="true"]:visible')).toHaveText(["Save config"]);
  sectionHeld.release();await expect(status(page, "No unsaved changes")).toBeVisible();
  await backToAgents(page);await expect(leaveDialog(page)).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Tab draft renamed", exact: true })).toBeVisible();
  await reloadAndReadBack(page, api, async reloaded => {
    await reloaded.getByRole("link", { name: "Tab draft renamed", exact: true }).click();
    await goSection(reloaded, "Instructions");await expect(await savedInstructions(reloaded)).toContainText("Tab draft text");
  });
});

test("sdk/config.agents.edit.baseline.loading", async ({ page, context }) => {
  for (const pending of [specialistConfig, `${wirePaths.specialist}/prompt-blocks`, "/api/v1/tools"]) {
    const gate = deferred();
    const { api } = await connect(context, page, undefined, api => api.setBeforeRequest(async call => { if (call.path === pending) await gate.promise; }));
    await agentsReady(page);
    await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
    await sections(page).getByRole("link", { name: /^Tools/ }).click();
    await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
    if (pending === "/api/v1/tools") {
      // Detail is ready but assignments are not: no "none assigned" baseline, and no way to manage them.
      await expect(page.getByLabel("Loading assignment count", { exact: true })).toHaveCount(5);
      await expect(page.getByRole("heading", { name: "No tools assigned", exact: true })).toHaveCount(0);
      await enterAgentEdit(page);
      await expect(page.getByRole("button", { name: "Select tools", exact: true })).toHaveCount(0);
      gate.resolve();
      await expect(page.getByRole("button", { name: "Select tools", exact: true })).toBeEnabled();
    } else {
      // Config or instructions still loading: every dependent editor is pending; nothing reads as empty.
      await expect(page.getByRole("heading", { name: "Loading agent details…", exact: true })).toBeVisible();
      await expect(editButton(page)).toBeDisabled();
      await expect(sections(page).getByRole("link", { name: /^Instructions/ }).getByLabel("Loading assignment count", { exact: true })).toBeVisible();
      await expect(page.getByText("No agent instructions have been added.", { exact: true })).toHaveCount(0);
      await sections(page).getByRole("link", { name: /^Instructions/ }).click();
      await expect(page.getByText("No agent instructions have been added.", { exact: true })).toHaveCount(0);
      await expect(instructionsBox(page)).toHaveCount(0);
      gate.resolve();
      await expect(await savedInstructions(page)).toContainText("Authoritative saved instructions.");
    }
    expectNoWrites(api);
    await context.unrouteAll({ behavior: "ignoreErrors" });await context.clearCookies();
  }
  // A failed read is unavailable, never an empty baseline.
  await connect(context, page, undefined, api => api.failures.set("GET /api/v1/tools", 503), detailPath("tools"));
  await expect(page.getByText("Couldn’t load tools.", { exact: true })).toBeVisible();
  // P12: one failed catalog fails only its own section. Its count still comes from the agent's saved IDs; it is never shown as zero.
  await expect(page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: "Tools 1", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "No tools assigned", exact: true })).toHaveCount(0);
});

test("sdk/config.agents.edit.reopen", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);await descriptionBox(page).fill("Reopened description");
  await sectionSave(page).click();await expect(status(page, "No unsaved changes")).toBeVisible();
  await goSection(page, "Instructions");await instructionsBox(page).fill("Reopened instructions");
  await sectionSave(page).click();await expect(status(page, "No unsaved changes")).toBeVisible();
  // Leaving a clean Edit session needs no decision.
  await backToAgents(page);await agentsReady(page);
  const since = mark(api);
  await openSpecialist(page);
  await expectCalls(api, `GET ${specialistConfig}`, { atLeast: 1 }, since);
  await expectSavedConfig(page, "SDK Specialist", "Reopened description");
  await enterAgentEdit(page);await expect(descriptionBox(page)).toHaveValue("Reopened description");
  await goSection(page, "Instructions");await expect(instructionsBox(page)).toHaveValue("Reopened instructions");
  // The editor took the current prompt revision: another versioned save is accepted.
  const revision = api.state.block.revision;
  await instructionsBox(page).fill("Second reopened save");await sectionSave(page).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  const put = callsTo(api, instructionsPut, since).at(-1)!;
  expect(JSON.stringify(put.body)).toContain(`"expected_revision":${revision}`);
  expect(api.state.block.body).toBe("Second reopened save");
});

test("sdk/config.agents.edit.agent-switch", async ({ page, context }) => {
  const gate = deferred();let initialRead = true;
  const { api } = await connect(context, page, undefined, api => api.setBeforeRequest(async call => {
    // Hold the abandoned detail read while allowing the coordinator's parent checks to finish.
    if (call.path === specialistConfig && initialRead) { initialRead = false;await gate.promise; }
  }));
  await agentsReady(page);await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Loading agent details…", exact: true })).toBeVisible();
  await backToAgents(page);await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  gate.resolve();await page.waitForLoadState("networkidle");
  // Only the selected agent's read completes into the page and its drafts.
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await expect(nameBox(page)).toHaveValue("SDK Coordinator");
  await enterAgentEdit(page);await expect(nameBox(page)).toHaveValue("SDK Coordinator");
  const since = mark(api);
  await descriptionBox(page).fill("Coordinator draft");await sectionSave(page).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  const sent = writes(api, since);
  expect(sent.length).toBe(1);expect(sent[0].path).toContain(rootId);expect(sent[0].path).not.toContain(specialistId);
  expect(api.state.configs[specialistId].description).toBe("Authoritative saved description");
});

test("sdk/config.agents.edit.done-clean", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(context, page);await openSpecialist(page);const since = mark(api);
  await enterAgentEdit(page);await expect(nameBox(page)).toBeEditable();
  await cancelEditing(page);
  await expect(leaveDialog(page)).toHaveCount(0);
  await expectAgentReadState(page);await expect(cancelButton(page)).toHaveCount(0);
  await expectSavedConfig(page, "SDK Specialist");
  await expect(page.getByRole("main").getByText("Changes discarded.", { exact: true })).toHaveCount(0);
  // Focus stays on the control, now Edit agent.
  await expectAgentReadState(page,true);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.edit.done-dirty", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  for (const dirty of [["config"], ["instructions"], ["config", "instructions"]]) {
    const since = mark(api);
    await goSection(page, "Agent Settings");await enterAgentEdit(page);
    if (dirty.includes("config")) await nameBox(page).fill("Cancelled name");
    if (dirty.includes("instructions")) { await goSection(page, "Instructions");await instructionsBox(page).fill("Cancelled text"); }
    await expect(status(page, "Unsaved changes")).toBeVisible();
    await cancelEditing(page);
    // No whole-agent confirmation: Edit ends and the drafts return to their saved baselines.
    await expect(leaveDialog(page)).toHaveCount(0);await expectAgentReadState(page);
    await expect(page.getByRole("main").getByText("Changes discarded.", { exact: true })).toBeVisible();
    if (dirty.includes("instructions")) await expect(await savedInstructions(page)).toContainText("Authoritative saved instructions.");
    await goSection(page, "Agent Settings");await expectSavedConfig(page, "SDK Specialist");
    await enterAgentEdit(page);await expect(nameBox(page)).toHaveValue("SDK Specialist");
    await goSection(page, "Instructions");await expect(instructionsBox(page)).toHaveValue("Authoritative saved instructions.");
    await cancelEditing(page);await expectAgentReadState(page);
    expectNoWrites(api, since);
  }
});

test("sdk/config.agents.edit.keep", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);await nameBox(page).fill("Kept draft");const since = mark(api);
  const dialog = leaveDialog(page), close = dialog.getByRole("button", { name: "Close dialog", exact: true });
  for (const dismiss of ["Close dialog", "Escape"]) {
    await backToAgents(page);await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("button")).toHaveCount(3);
    await expect(close).toBeFocused();
    if (dismiss === "Escape") await page.keyboard.press("Escape");else await close.click();
    await expect(dialog).toHaveCount(0);
    await expect(page).toHaveURL(new RegExp(`${detailPath()}(\\?|$)`));
    await expect(nameBox(page)).toHaveValue("Kept draft");await expect(status(page, "Unsaved changes")).toBeVisible();
  }
  expectNoWrites(api, since);
});

test("sdk/config.agents.edit.discard", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);await nameBox(page).fill("Discarded name");
  await goSection(page, "Instructions");await instructionsBox(page).fill("Discarded text");const since = mark(api);
  await backToAgents(page);
  await expect(leaveDialog(page)).toContainText("You have unsaved changes in Config and Instructions. Save these edits before leaving. Discarding will permanently remove your unsaved edits.");
  await leaveDialog(page).getByRole("button", { name: "Discard changes", exact: true }).click();
  await agentsReady(page);await expect(page.getByRole("link", { name: "Discarded name", exact: true })).toHaveCount(0);
  expectNoWrites(api, since);
  await openSpecialist(page);await expectSavedConfig(page, "SDK Specialist");
  await enterAgentEdit(page);await expect(nameBox(page)).toHaveValue("SDK Specialist");
  await goSection(page, "Instructions");await expect(instructionsBox(page)).toHaveValue("Authoritative saved instructions.");
});

test("sdk/config.agents.edit.navigation-dirty", async ({ page, context }) => {
  for (const destination of ["Back to agents", "history back"] as const) {
    const { api } = await connect(context, page);await openSpecialist(page);
    const name = `Saved on leave ${destination}`;await nameBox(page).fill(name);const since = mark(api);
    if (destination === "history back") await page.goBack();else await backToAgents(page);
    // The decision keeps its destination until a choice is made.
    await expect(leaveDialog(page)).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`${detailPath()}(\\?|$)`));
    for (const label of ["Close dialog", "Discard changes", "Save changes"]) await expect(leaveDialog(page).getByRole("button", { name: label, exact: true })).toBeEnabled();
    await leaveDialog(page).getByRole("button", { name: "Save changes", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`${agentsPath}(\\?|$)`));
    await expect(page.getByRole("link", { name, exact: true })).toBeVisible();
    expect(writeSequence(api, since)).toEqual([displayName(specialistId)]);
    await context.unrouteAll({ behavior: "ignoreErrors" });await context.clearCookies();
  }
});

test("sdk/config.agents.edit.navigation-save-error", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);await descriptionBox(page).fill("Retried description");
  await goSection(page, "Instructions");await instructionsBox(page).fill("Saved before the failure");
  await backToAgents(page);await expect(leaveDialog(page)).toBeVisible();
  const since = mark(api);api.failNth(isWrite, 2, 400);
  await leaveDialog(page).getByRole("button", { name: "Save changes", exact: true }).click();
  // Instructions saved, Config refused: the destination stays pending and Edit stays open.
  await expect(leaveDialog(page).getByRole("alert")).toContainText("Saved Instructions. Couldn’t save Config; those changes are still available.");
  await expect(page).toHaveURL(new RegExp(`${detailPath("instructions")}(\\?|$)`));
  expect(writeSequence(api, since)).toEqual([instructionsPut, specialistPatch]);
  expect(api.state.block.body).toBe("Saved before the failure");
  expect(api.state.configs[specialistId].description).toBe("Authoritative saved description");
  await expect(leaveDialog(page)).toContainText("You have unsaved changes in Config.");
  // Retrying from the same decision sends only the unfinished domain and reaches the retained destination.
  await leaveDialog(page).getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`${agentsPath}(\\?|$)`));
  expect(writeSequence(api, since)).toEqual([instructionsPut, specialistPatch, specialistPatch]);
  await openSpecialist(page);await expectSavedConfig(page, "SDK Specialist", "Retried description");
  await enterAgentEdit(page);await descriptionBox(page).fill("Failed again");
  await goSection(page, "Instructions");await instructionsBox(page).fill("Saved before the second failure");
  await backToAgents(page);api.failNth(isWrite, 2, 400);
  await leaveDialog(page).getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(leaveDialog(page).getByRole("alert")).toBeVisible();
  await leaveDialog(page).getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(instructionsBox(page)).toHaveValue("Saved before the second failure");
  await goSection(page, "Agent Settings");await expect(descriptionBox(page)).toHaveValue("Failed again");
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await goSection(page, "Instructions");await expect(sectionSave(page)).toBeDisabled();
});

test("sdk/config.agents.edit.reload-dirty", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);await nameBox(page).fill("Lost on reload");
  await goSection(page, "Instructions");await instructionsBox(page).fill("Lost text");
  page.on("dialog", dialog => void dialog.accept());
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(await savedInstructions(reloaded)).toContainText("Authoritative saved instructions.");
    await expect(editButton(reloaded)).toBeVisible();await expect(instructionsBox(reloaded)).toHaveCount(0);
    await goSection(reloaded, "Agent Settings");await expectSavedConfig(reloaded, "SDK Specialist");
    await enterAgentEdit(reloaded);await expect(nameBox(reloaded)).toHaveValue("SDK Specialist");
    await expect(status(reloaded, "No unsaved changes")).toBeVisible();
  });
});

test("sdk/config.agents.edit.nested-cancel", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, withCalendarTool);await openSpecialist(page);
  await enterAgentEdit(page);await nameBox(page).fill("Draft kept by nested cancel");const since = mark(api);
  // P12: the Add picker has no staged selection. Dismissing it without choosing changes nothing and keeps the agent draft.
  await goSection(page, "Tools");await page.getByRole("button", { name: "Select tools", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Select tools", exact: true });
  await expect(dialog.getByRole("checkbox", { name: /Calendar lookup/ })).toBeVisible();
  await page.keyboard.press("Escape");await expect(dialog).toBeHidden();
  expectNoWrites(api, since);
  await expect(assignedTool(page, "Calendar lookup")).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await goSection(page, "Agent Settings");await expect(nameBox(page)).toHaveValue("Draft kept by nested cancel");
  // A committed assignment, then Cancel on the whole editor: agent drafts go, the assignment stays.
  await assignCalendarTool(page);const committed = mark(api);
  await cancelEditing(page);
  await expect(leaveDialog(page)).toHaveCount(0);await expectAgentReadState(page);
  expectNoWrites(api, committed);
  await expect(assignedTool(page, "Calendar lookup")).toBeVisible();
  await goSection(page, "Agent Settings");await expectSavedConfig(page, "SDK Specialist");
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(reloaded.locator("#agents-page-heading")).toContainText("SDK Specialist");
    await goSection(reloaded, "Tools");await expect(assignedTool(reloaded, "Calendar lookup")).toBeVisible();
  });
});

test("sdk/config.agents.edit.background-refresh", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, withCalendarTool);await openSpecialist(page);
  await enterAgentEdit(page);await nameBox(page).fill("Draft across a refresh");
  // Another writer changes the saved description; an assignment save then re-reads this agent's saved configuration.
  api.state.configs[specialistId].description = "Changed elsewhere";
  await assignCalendarTool(page);
  await goSection(page, "Agent Settings");
  // The dirty edit is retained and still reported as unsaved, not presented as saved or reset.
  await expect(nameBox(page)).toHaveValue("Draft across a refresh");await expect(status(page, "Unsaved changes")).toBeVisible();
  const since = mark(api);
  await sectionSave(page).click();await expect(status(page, "No unsaved changes")).toBeVisible();
  // Saving sends only what the user changed: the refreshed description is not overwritten with the stale one.
  expect(writeSequence(api, since)).toEqual([displayName(specialistId)]);
  expect(api.state.configs[specialistId].description).toBe("Changed elsewhere");
  await cancelEditing(page);
  await expectSavedConfig(page, "Draft across a refresh", "Changed elsewhere");
  await context.unrouteAll({ behavior: "ignoreErrors" });await context.clearCookies();

  // One baseline (review B1): a read an Instructions save made carries another writer's Config. With
  // Config clean, the form, the session and the next Config save all take it; a later name-only save
  // sends only the name, and a third writer's description survives.
  {
    const { api } = await connect(context, page);await openSpecialist(page, "instructions");
    await enterAgentEdit(page);
    api.state.configs[specialistId].description = "Changed elsewhere";
    await instructionsBox(page).fill("Saved with another writer about");await sectionSave(page).click();
    await expect(status(page, "No unsaved changes")).toBeVisible();
    await cancelEditing(page);await enterAgentEdit(page);
    // The newer saved Config is the baseline: nothing reads as unsaved.
    await expect(status(page, "No unsaved changes")).toBeVisible();
    api.state.configs[specialistId].description = "Third writer";
    await goSection(page, "Agent Settings");await expect(descriptionBox(page)).toHaveValue("Changed elsewhere");
    await nameBox(page).fill("Renamed once");
    const since = mark(api);
    await sectionSave(page).click();await expect(status(page, "No unsaved changes")).toBeVisible();
    expect(writeSequence(api, since)).toEqual([displayName(specialistId)]);
    expect(api.state.configs[specialistId].description).toBe("Third writer");
    await expect(descriptionBox(page)).toHaveValue("Third writer");
    // Typing the value from before that read back is a real change now, and Save sends it (pre-existing gap).
    await descriptionBox(page).fill("Authoritative saved description");await expect(status(page, "Unsaved changes")).toBeVisible();
    const again = mark(api);
    await sectionSave(page).click();await expect(status(page, "No unsaved changes")).toBeVisible();
    expect(writes(api, again).map(call => call.body)).toEqual([{ description: "Authoritative saved description" }]);
    await context.unrouteAll({ behavior: "ignoreErrors" });await context.clearCookies();
  }
  // The same through an answered-but-unapplied Instructions save (acceptBaseline).
  {
    const { api } = await connect(context, page);await openSpecialist(page, "instructions");
    await enterAgentEdit(page);
    api.state.configs[specialistId].description = "Changed elsewhere";
    await instructionsBox(page).fill("Ignored instructions");api.setWritesEnabled(false);
    await sectionSave(page).click();await expect(page.getByRole("main").getByRole("alert")).toBeVisible();
    api.setWritesEnabled(true);
    await goSection(page, "Agent Settings");await nameBox(page).fill("Renamed after an unapplied save");
    const since = mark(api);
    await sectionSave(page).click();await expect(nameBox(page)).toHaveValue("Renamed after an unapplied save");
    await expect.poll(() => writeSequence(api, since)).toEqual([displayName(specialistId)]);
    expect(api.state.configs[specialistId].description).toBe("Changed elsewhere");
    await context.unrouteAll({ behavior: "ignoreErrors" });await context.clearCookies();
  }
  // That read set aside while Config was dirty is shown once Cancel resets the drafts (re-check N1).
  {
    const { api } = await connect(context, page);await openSpecialist(page);
    await enterAgentEdit(page);await nameBox(page).fill("Name I will cancel");
    api.state.configs[specialistId].description = "Changed elsewhere";
    await goSection(page, "Instructions");await instructionsBox(page).fill("Saved while a name was unsaved");
    // P09: the save reads the prompt before it writes, so wait for the write itself, not only for the disabled button.
    const beforeSave = mark(api);
    await sectionSave(page).click();await expectCalls(api, instructionsPut, 1, beforeSave);await expect(page.locator('button[aria-busy="true"]')).toHaveCount(0);await expect(sectionSave(page)).toBeDisabled();
    const since = mark(api);
    await cancelEditing(page);
    await goSection(page, "Agent Settings");await expectSavedConfig(page, "SDK Specialist", "Changed elsewhere");
    expectNoWrites(api, since);
    // And the next edit starts from it: nothing reads as unsaved, and a name-only save sends only the name.
    await enterAgentEdit(page);await expect(status(page, "No unsaved changes")).toBeVisible();
    await nameBox(page).fill("Renamed after cancel");await sectionSave(page).click();await expect(status(page, "No unsaved changes")).toBeVisible();
    expect(writeSequence(api, since)).toEqual([displayName(specialistId)]);
    expect(api.state.configs[specialistId].description).toBe("Changed elsewhere");
    await context.unrouteAll({ behavior: "ignoreErrors" });await context.clearCookies();
  }
  // With Config dirty, that read is left out: Save changes sends only what the user changed (review B1),
  // and a model changed elsewhere does not block the Config save (review B2).
  for (const configDirty of [false, true]) {
    const { api } = await connect(context, page);await openSpecialist(page);
    await enterAgentEdit(page);
    if (configDirty) await descriptionBox(page).fill("My description");
    api.state.configs[specialistId].description = configDirty ? "Changed elsewhere" : api.state.configs[specialistId].description;
    api.state.configs[specialistId].llm_config = { ...api.state.configs[specialistId].llm_config, model: "model-changed-elsewhere" };
    await goSection(page, "Instructions");await instructionsBox(page).fill("Instructions with a model change elsewhere");
    if (!configDirty) { await sectionSave(page).click();await expect(status(page, "No unsaved changes")).toBeVisible();await goSection(page, "Agent Settings");await descriptionBox(page).fill("My description"); }
    const since = mark(api);
    if (configDirty) await page.getByRole("button", { name: "Save changes", exact: true }).click();else await sectionSave(page).click();
    if (configDirty) await expectSavedAndRead(page);else await expect(status(page, "No unsaved changes")).toBeVisible();
    await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
    const patches = callsTo(api, specialistPatch, since).map(call => call.body);
    expect(patches).toEqual([{ description: "My description" }]);
    expect(api.state.configs[specialistId].llm_config.model).toBe("model-changed-elsewhere");
    await context.unrouteAll({ behavior: "ignoreErrors" });await context.clearCookies();
  }
});

test("sdk/config.agents.edit.cancel", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, withCalendarTool);await openSpecialist(page);
  await enterAgentEdit(page);await assignCalendarTool(page);
  await goSection(page, "Agent Settings");await nameBox(page).fill("Cancelled name");
  await goSection(page, "Instructions");await instructionsBox(page).fill("Cancelled text");const since = mark(api);
  await cancelEditing(page);
  await expect(leaveDialog(page)).toHaveCount(0);await expectAgentReadState(page);
  await expect(await savedInstructions(page)).toContainText("Authoritative saved instructions.");
  await goSection(page, "Agent Settings");await expectSavedConfig(page, "SDK Specialist");
  await goSection(page, "Tools");await expect(assignedTool(page, "Calendar lookup")).toBeVisible();
  expectNoWrites(api, since);
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(assignedTool(reloaded, "Calendar lookup")).toBeVisible();
    await goSection(reloaded, "Instructions");await expect(await savedInstructions(reloaded)).toContainText("Authoritative saved instructions.");
  });
  // Cancel after a save that got no answer and was not applied: it reads back first and warns what it found.
  await goSection(page, "Agent Settings");await enterAgentEdit(page);await descriptionBox(page).fill("Never applied");
  api.setBeforeRequest(async call => { if (call.method === "PATCH") { api.setWritesEnabled(false);api.failures.set(specialistPatch, 503); } });
  await sectionSave(page).click();await expect(page.getByRole("main").getByRole("alert")).toBeVisible();
  api.setBeforeRequest(null);api.failures.clear();api.setWritesEnabled(true);
  const reading = mark(api);
  await cancelEditing(page);
  await expect(page.getByRole("main").locator("acorn-inline-alert")).toContainText("Your earlier save wasn’t applied.");
  await expect(descriptionBox(page)).toHaveValue("Authoritative saved description");
  expect(callsTo(api, call => call.method === "GET", reading).length).toBeGreaterThan(0);expectNoWrites(api, reading);
  await expectAgentReadState(page,true);
  // Cancel when even that read-back fails: it still leaves, re-reads the agent and says so on the page.
  await enterAgentEdit(page);await descriptionBox(page).fill("Unchecked");
  api.failAfter({ write: specialistPatch, read: `GET ${wirePaths.specialist}` });
  await sectionSave(page).click();await expect(page.getByRole("main").getByRole("alert")).toBeVisible();
  api.failNth(`GET ${specialistConfig}`, 1, 503);
  await cancelEditing(page);
  await expect(page.getByRole("main").locator("acorn-inline-alert")).toContainText("Changes discarded. Your earlier save couldn’t be checked, so this agent was reloaded to show what is saved.");
  await expect(descriptionBox(page)).toHaveValue("Unchecked");await expect(nameBox(page)).toBeEditable();
});

test("sdk/config.agents.edit.source-close", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);const since = mark(api);
  for (const close of ["Back to agents", "history back"] as const) {
    await nameBox(page).focus();await expect(nameBox(page)).toBeEditable();
    if (close === "history back") await page.goBack();else await backToAgents(page);
    // A clean edit session is closed without a whole-agent dialog, and the selected edit key clears.
    await expect(leaveDialog(page)).toHaveCount(0);await agentsReady(page);
    if (close === "history back") await page.goForward();else await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
    await expectAgentReadState(page);await expect(nameBox(page)).toBeEditable();
  }
  // Selecting another agent replaces the old session: the new one starts clean with its own values.
  await enterAgentEdit(page);await backToAgents(page);await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");await expectAgentReadState(page);
  await enterAgentEdit(page);await expect(nameBox(page)).toHaveValue("SDK Coordinator");await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
});
