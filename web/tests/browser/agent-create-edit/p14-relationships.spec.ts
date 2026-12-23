import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import type { Browser, BrowserContext, Page } from "@playwright/test";
import { acornWarnings, agentsPath, agentsReady, callsTo, comboboxListSettled, connect, expect, expectBody, expectCalls, expectNoWrites, expectSavedAndEditAgain, expectSavedAndRead, mark, openSpecialist, productId, reloadAndReadBack, rootId, specialistId, test, wirePaths, writeSequence, writes } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { hierarchy } from "../../fixtures/sdk-scope-directory";
import { savedBindings, savedParents, seedAvailability, seedOwnership, seedSpecialist, subAgentBinding } from "../../fixtures/sdk/relationships";

// P14 · Parents and scoped availability — 20 behaviors, listed in docs/workflows/scenes/p14.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// Local, not connected verification.
//

type Api = SdkApiFixture;
const billingId = "90000000-0000-4000-8000-000000000021", researchId = "90000000-0000-4000-8000-000000000022", systemId = "90000000-0000-4000-8000-000000000023";
const specialistPatch = new RegExp(`^(PUT|DELETE) /api/v1/agents/[^/]+/sub-agents/${specialistId}$`);
const specialistConfig = `GET ${wirePaths.specialist}`;
const bindingPut = "PUT /api/v1/admin/scopes/resource-bindings";
const effectiveRead = /effective-config/;
const productQuery = `provider=standalone&scopeType=product&scopeId=${productId}`;
const divisionQuery = "provider=standalone&scopeType=division&scopeId=division-support";
const productRef = { scope_type: "product", scope_id: productId };

/** Two more specialists, so a parent set can hold several agents. */
const twoMore = (api: Api) => { seedSpecialist(api.state, { id: billingId, name: "Billing Specialist" });seedSpecialist(api.state, { id: researchId, name: "Research Specialist" }); };
const parents = (ids: string[]) => (api: Api) => { twoMore(api);(api.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [...ids]; };
const sameSet = (value: unknown, ids: string[]) => { expect([...(value as string[])].sort()).toEqual([...ids].sort()); };

// ---- Landmarks: Config page ------------------------------------------------------------------
const main = (page: Page) => page.getByRole("main");
test.use({ viewport: { width: 1600, height: 1000 } });

/** The "Agent relationships" section of the Config page: the innermost section holding that heading. */
const relationships = (page: Page) => main(page).locator("section").filter({ has: page.getByRole("heading", { name: "Agent relationships", exact: true }) }).last();
const parentField = (page: Page) => relationships(page).getByRole("group", { name: "Parent relationships", exact: true });
const parentGroup = (page: Page) => parentField(page).and(page.locator("[data-p14-parent-edit]"));
const parentChips = (page: Page) => parentField(page).getByRole("list", { name: "Selected Parent agents", exact: true }).getByRole("listitem");
const parentSearch = (page: Page) => parentField(page).getByRole("combobox", { name: "Parent agents", exact: true });
const parentEmpty = (page: Page) => parentField(page).getByRole("textbox", { name: "Parent agents", exact: true });
const childSearch = (page: Page) => relationships(page).getByRole("combobox", { name: "Child agents", exact: true });
const childChips = (page: Page) => relationships(page).getByRole("list", { name: "Selected Child agents", exact: true }).getByRole("listitem");
const childOptions = (page: Page) => page.getByRole("listbox", { name: "Child agents", exact: true }).getByRole("option");
const startsWith = (names: string[]) => names.map(name => new RegExp(`^\\s*${name}`));
async function expectParents(page: Page, names: string[]) {
  await expect(parentField(page)).toBeVisible();
  if (names.length) {
    await expect(parentChips(page)).toHaveText(names);
  } else {
    await expect(parentChips(page)).toHaveCount(0);
    if (!await parentGroup(page).count()) await expect(parentEmpty(page)).toHaveValue("None");
  }
}
const addParent = (page: Page) => parentGroup(page).getByRole("combobox", { name: "Parent agents", exact: true });
const picker = (page: Page) => parentField(page).locator("[data-acorn-combobox-popup]:visible");
const choices = (page: Page) => picker(page).getByRole("option");
const choice = (page: Page, name: string) => picker(page).getByRole("option", { name: new RegExp(`^${name}`) });
const removeParent = (page: Page, name: string) => parentField(page).getByRole("button", { name: `Remove ${name}`, exact: true });
const removeChip = (page: Page, name: string) => removeParent(page, name).click();
const removeByKeyboard = (page: Page, name: string) => removeParent(page, name).press("Enter");
const parentAlert = (page: Page) => relationships(page).getByRole("alert");
/** P14's own line about a change: "Saving parent agents…" or the saved confirmation. (The assignment has status regions of its own.) */
const parentNote = (page: Page) => relationships(page).locator("[data-p14-notice]");
const parentStatus = (page: Page, text: string) => parentNote(page).getByRole("status").filter({ hasText: text });
const undo = (page: Page) => relationships(page).getByRole("button", { name: "Undo", exact: true });
/** The alert's action sits beside its message, inside the same Acorn InlineAlert. */
const parentAlertAction = (page: Page, name: string) => relationships(page).locator("acorn-inline-alert").getByRole("button", { name, exact: true });
const tryAgain = (page: Page) => parentAlertAction(page, "Try again");
const checkSaved = (page: Page) => relationships(page).getByRole("button", { name: "Check saved parent agents", exact: true });
const editAgent = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const cancelEdit = (page: Page) => page.getByRole("group", { name: "Edit actions", exact: true }).getByRole("button", { name: "Cancel", exact: true });
const saveChanges = (page: Page) => page.getByRole("button", { name: "Save changes", exact: true });
const status = (page: Page, text: "Unsaved changes" | "No unsaved changes") => main(page).getByText(text, { exact: true });
const sections = (page: Page) => page.getByRole("navigation", { name: "Agent sections", exact: true });
const descriptionBox = (page: Page) => page.getByRole("textbox", { name: "Description", exact: true });
const instructionsBox = (page: Page) => page.getByRole("textbox", { name: "Agent instructions", exact: true });
const keptNote = "Parent agents were already saved.";
async function openPicker(page: Page) { if (!await picker(page).isVisible()) await addParent(page).press("ArrowDown");await expect(picker(page)).toBeVisible(); }
async function closePicker(page: Page) { if (await picker(page).isVisible()) await page.keyboard.press("Escape");await expect(picker(page)).toBeHidden(); }
/** The choices on offer, in order, with which are chosen. */
async function expectChoices(page: Page, items: { name: string; chosen: boolean }[]) {
  await openPicker(page);
  await expect(choices(page)).toHaveText(startsWith(items.map(item => item.name)));
  for (const item of items) await expect(choice(page, item.name)).toHaveAttribute("aria-selected", String(item.chosen));
  await closePicker(page);
}
const editing = async (page: Page) => { await enterAgentEdit(page);await expect(status(page, "No unsaved changes")).toBeVisible();await expect(addParent(page)).toBeEnabled(); };
/** Opens the seeded specialist's Config in Edit, with the parents read and ready to change. */
async function openEditing(page: Page, context: BrowserContext, prepare: (api: Api) => void = twoMore) {
  const { api } = await connect(context, page, undefined, prepare);await openSpecialist(page);
  await expect(relationships(page)).toBeVisible();
  await editing(page);
  return api;
}
const propose = (page: Page, ids: string[]) => parentGroup(page).locator("acorn-combobox").evaluate((element, values) => {
  element.dispatchEvent(new CustomEvent("combobox-change-request", {
    detail: { reason: "select", changed: ["value"], state: { value: values.map(value => ({ value, label: value })) } },
    bubbles: true, cancelable: true,
  }));
}, ids);
/** Presses a choice in the picker. The outcome is asserted by the caller. */
async function pick(page: Page, name: string) {
  await openPicker(page);
  await expect(choice(page, name)).toBeVisible();
  await comboboxListSettled(addParent(page));
  await choice(page, name).click();
}
/** One confirmed parent change: the section says what was saved, where the change was made. */
async function addOne(page: Page, name: string) {
  await pick(page, name);
  await expect(parentStatus(page, `Added ${name} as a parent. Saved.`)).toBeVisible();await closePicker(page);
}
async function removeOne(page: Page, name: string) {
  await removeChip(page, name);
  await expect(parentStatus(page, `Removed ${name} as a parent. Saved.`)).toBeVisible();
}
/** Reloads and reads the saved parents back from the wire, in read mode. */
const readBack = (page: Page, api: Api, names: string[]) => reloadAndReadBack(page, api, async reloaded => {
  await expect(relationships(reloaded)).toBeVisible({ timeout: 15_000 });
  await expectParents(reloaded, names);
});

// ---- Landmarks: Agents table -------------------------------------------------------------------
const table = (page: Page) => page.getByRole("table", { name: "Agents", exact: true });
const row = (page: Page, name: string) => table(page).getByRole("row").filter({ has: page.getByRole("rowheader").getByRole("link", { name, exact: true }) });
const availableCell = (page: Page, name: string) => row(page, name).getByRole("cell").nth(1);
const sourceCell = (page: Page, name: string) => row(page, name).getByRole("cell").nth(2);
const toggle = (page: Page, name: string) => row(page,name).getByRole('button',{name:name+' availability'});
async function saveOpposite(page:Page,name:string,keyboard=false){
  if(keyboard){
    await expect(toggle(page,name)).toHaveAttribute('aria-expanded','false');
    await toggle(page,name).focus();
    await page.keyboard.press('Enter');
  }
  else await toggle(page,name).click();
  const input=page.getByRole('switch',{name:'Available: '+name,exact:true});
  if(keyboard)await input.press('Space');
  else await input.click();
  await page.getByRole('button',{name:'Save',exact:true}).click();
}
const catalog = (page: Page) => page.getByRole("region", { name: "Agent catalog", exact: true });
/** A failed change is told in the table row directly under the agent's own row. */
const availabilityAlert = (page: Page, name: string) => catalog(page).locator("[data-p14-problem]").filter({ hasText: name }).getByRole("alert");
/** The action offered with that message (Try again, Check availability), in the same row. */
const availabilityAction = (page: Page, name: string, action: "Try again" | "Check availability") => catalog(page).locator("[data-p14-problem]").filter({ hasText: name }).getByRole("button", { name: action, exact: true });
const anyDialog = (page: Page) => page.getByRole("dialog");
async function expectShown(page: Page, name: string, shown: { on: boolean; setAt: string; source: "Set here" | "Inherited" }) {
  const button = toggle(page, name);
  await expect(button).toHaveAccessibleName(name + ' availability, ' + (shown.on ? 'On' : 'Off'));
  if (shown.source==='Inherited' && !(await sourceCell(page,name).innerText()).startsWith('This ')) {
    await expect(button).toHaveAttribute('aria-description', new RegExp('from ' + shown.setAt));
  } else if (shown.source==='Set here' && !(await sourceCell(page,name).innerText()).startsWith('This ')) {
    await expect(button).toHaveAttribute('aria-description', new RegExp('Overridden for ' + shown.setAt));
  }
}
/** The Agents list at a product, where availability can be saved. */
async function openProduct(page: Page, context: BrowserContext, prepare?: (api: Api) => void, query = productQuery) {
  const { api } = await connect(context, page, query, prepare);await agentsReady(page);
  return api;
}
const listUrl = (query: string) => new RegExp(`${agentsPath}\\?${query.replace(/[?&=]/g, match => `\\${match}`)}$`);
/** Runs one case in its own signed-in context. */
async function inContext(browser: Browser, run: (page: Page, context: BrowserContext) => Promise<void>) {
  const context = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
  try { await run(await context.newPage(), context); } finally { await context.close(); }
}

// ================================ P14.A · inspect ================================================

test("a child-agent lookup failure leaves Config usable and retries only the relationship read", async ({ page, context }) => {
  const { api } = await connect(context, page);
  const held = api.hold(specialistConfig, { when: "before" });
  api.failures.set(specialistConfig, 503);
  await agentsReady(page);
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await held.held;
  try {
    await expect(descriptionBox(page)).toBeEditable();
    await expect(relationships(page).getByRole("status")).toContainText("Loading child agents");
  } finally {
    held.release();
  }

  const alert = relationships(page).getByRole("alert");
  await expect(alert).toHaveCount(1);
  await expect(alert).toContainText("Couldn’t load child agents.");
  await expect(childSearch(page)).toHaveCount(0);
  await expectCalls(api, specialistConfig, 2);

  const beforeSave = mark(api);
  await descriptionBox(page).fill("Coordinates the workspace.");
  const save = page.getByRole("button", { name: "Save config", exact: true });
  await save.click();
  await expect(save).toHaveCount(0);
  expect(api.state.configs[rootId].description).toBe("Coordinates the workspace.");
  await expect(alert).toBeVisible();
  await expectCalls(api, specialistConfig, 0, beforeSave);

  await descriptionBox(page).fill("Coordinates specialist work.");
  const since = mark(api);
  api.failures.delete(specialistConfig);
  const retry = relationships(page).getByRole("button", { name: "Retry child agents", exact: true });
  await retry.focus();
  await page.keyboard.press("Enter");
  await expect(childChips(page)).toHaveText(["SDK Specialist"]);
  await expect(childChips(page).getByRole("button")).toHaveCount(0);
  await expect(childSearch(page)).toBeFocused();
  await expect(alert).toHaveCount(0);
  await expect(descriptionBox(page)).toHaveValue("Coordinates specialist work.");
  await expectCalls(api, specialistConfig, 1, since);
  await expectCalls(api, `GET ${wirePaths.root}`, 0, since);
  expectNoWrites(api, since);
});

test("a transient child-agent lookup retries before showing a relationship error", async ({ page, context }) => {
  const { api } = await connect(context, page);
  api.failNth(specialistConfig, 1, 503);
  const retry = api.hold(specialistConfig, { nth: 2, when: "before" });
  await agentsReady(page);
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await retry.held;
  try {
    await expect(descriptionBox(page)).toBeEditable();
    await expect(relationships(page).getByRole("status")).toContainText("Loading child agents");
    await expect(relationships(page).getByRole("alert")).toHaveCount(0);
  } finally {
    retry.release();
  }
  await expect(childChips(page)).toHaveText(["SDK Specialist"]);
  expectNoWrites(api);
});

test("sdk/config.agents.parents.view", async ({ page, browser, context }) => {
  const warnings = acornWarnings(page);
  // A specialist with two parents: one row each, main agent first whatever order they were saved in.
  const { api } = await connect(context, page, productQuery, parents([billingId, rootId]));await openSpecialist(page);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  await expect(relationships(page).getByRole("textbox", { name: "Child agents", exact: true })).toHaveValue("None");
  await expect(parentGroup(page)).toHaveCount(0);
  await expect(parentField(page).getByRole("button", { name: /^Remove / })).toHaveCount(0);
  await parentSearch(page).fill("Billing");
  await expect(choice(page, "Billing Specialist")).toBeDisabled();
  await expect(choice(page, "Billing Specialist")).toHaveAttribute("aria-selected", "true");
  await closePicker(page);expectNoWrites(api);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();await agentsReady(page);
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await expect(childChips(page)).toHaveText(["SDK Specialist", "Billing Specialist", "Research Specialist"]);
  await expect(childChips(page).getByRole("button")).toHaveCount(0);
  await childSearch(page).press("ArrowDown");
  await expect(childOptions(page)).toHaveCount(3);
  await childSearch(page).fill("billing");
  await expect(childOptions(page)).toHaveCount(1);
  await expect(childOptions(page).first()).toContainText("Billing Specialist");
  await expect(childOptions(page).first()).toHaveAttribute("aria-selected", "true");
  await expect(childOptions(page).first()).toBeDisabled();
  await childSearch(page).press("Escape");
  await expect(childSearch(page)).toBeFocused();
  expectNoWrites(api);
  await expect(parentGroup(page)).toHaveCount(0);await expect(parentField(page)).toHaveCount(0);
  expect(warnings).toEqual([]);

  // No parents at all is said in words.
  await inContext(browser, async (other, otherContext) => {
    await connect(otherContext, other, undefined, parents([]));await openSpecialist(other);
    await expectParents(other, []);
  });
  // A saved parent this workspace cannot name has a row of its own, never an ID.
  await inContext(browser, async (other, otherContext) => {
    const unknown = "90000000-0000-4000-8000-0000000000ff";
    await connect(otherContext, other, undefined, parents([rootId, unknown]));await openSpecialist(other);
    await expectParents(other, ["SDK Coordinator"]);
    await expect(relationships(other)).not.toContainText(unknown);
  });
});

test("the Child agents combobox adds and removes relationships only in Edit mode", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, api => {
    seedSpecialist(api.state, { id: billingId, name: "Billing Specialist", parentIds: [rootId, specialistId] });
    seedSpecialist(api.state, { id: researchId, name: "Research Specialist" });
  });
  await openSpecialist(page);
  const research = childOptions(page).filter({ hasText: /^Research Specialist$/ });
  const billing = childOptions(page).filter({ hasText: /^Billing Specialist/ });
  const removeBilling = childChips(page).getByRole("button", { name: "Remove Billing Specialist", exact: true });
  const removeResearch = childChips(page).getByRole("button", { name: "Remove Research Specialist", exact: true });
  await expect(childChips(page)).toHaveText(["Billing Specialist"]);
  await expect(removeBilling).toHaveCount(0);
  await childSearch(page).press("Backspace");
  await expect(childChips(page)).toHaveText(["Billing Specialist"]);
  await childSearch(page).scrollIntoViewIfNeeded();
  await childSearch(page).fill("Billing");
  await expect(billing).toBeDisabled();
  await expect(removeBilling).toHaveCount(0);
  await childSearch(page).press("Escape");
  expectNoWrites(api);

  await editing(page);
  await expect(removeBilling).toBeEnabled();
  await childSearch(page).scrollIntoViewIfNeeded();
  await childSearch(page).press("ArrowDown");
  await expect(childSearch(page)).toBeFocused();
  await expect(childOptions(page)).toHaveText(["Billing Specialist", "Research Specialist"]);
  await childSearch(page).fill("research");
  await expect(childOptions(page)).toHaveText(["Research Specialist"]);
  await childSearch(page).press("ArrowDown");
  await childSearch(page).press("Enter");
  await expect(research).toHaveAttribute("aria-selected", "true");
  await expect(childChips(page)).toHaveText(["Billing Specialist", "Research Specialist"]);
  await childSearch(page).press("Escape");
  await removeBilling.press("Enter");
  await expect(childChips(page)).toHaveText(["Research Specialist"]);
  await expect(childSearch(page)).toBeFocused();
  sameSet(savedParents(api.state, billingId), [rootId]);
  sameSet(savedParents(api.state, researchId), [rootId, specialistId]);
  expect(writeSequence(api)).toEqual([
    `PUT /api/v1/agents/${specialistId}/sub-agents/${researchId}`,
    `DELETE /api/v1/agents/${specialistId}/sub-agents/${billingId}`,
  ]);
  await cancelEdit(page).click();
  await expectAgentReadState(page);
  await expect(childChips(page)).toHaveText(["Research Specialist"]);
  await expect(removeResearch).toHaveCount(0);
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(reloaded.locator("#agents-page-heading")).toContainText("SDK Specialist", { timeout: 15_000 });
    await expect(childChips(reloaded)).toHaveText(["Research Specialist"]);
  });
});

test("an unconfirmed child assignment is checked without sending it again", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, twoMore);
  await openSpecialist(page);
  await editing(page);
  const assign = `PUT /api/v1/agents/${specialistId}/sub-agents/${billingId}`;
  const billing = childOptions(page).filter({ hasText: /^Billing Specialist$/ });
  const childGroup = relationships(page).getByRole("group", { name: "Child agents", exact: true });
  api.failAfter({ write: assign, read: `GET /api/v1/agents/${billingId}`, status: 503 });
  await childSearch(page).fill("billing");
  await billing.click();
  const checkSavedChildren = childGroup.getByRole("button", { name: "Check saved child agents" });
  await expect(childGroup.getByRole("alert")).toContainText("may have been saved");
  await expect(checkSavedChildren).toBeFocused();
  await expect(childChips(page)).toHaveCount(0);
  await checkSavedChildren.press("Enter");
  await expect(childChips(page)).toHaveText(["Billing Specialist"]);
  await expect(childSearch(page)).toBeFocused();
  await expect(checkSavedChildren).toHaveCount(0);
  expect(writeSequence(api)).toEqual([assign]);
  sameSet(savedParents(api.state, billingId), [rootId, specialistId]);
});

test("sdk/config.agents.parents.options.open", async ({ page, browser, context }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(context, page, undefined, api => { parents([rootId, billingId])(api);seedSpecialist(api.state, { id: systemId, name: "System Helper", system: true }); });
  await openSpecialist(page);
  await expect(addParent(page)).toBeHidden();
  const since = mark(api);
  await editing(page);
  // Entering Edit reads the saved parents afresh, because every change sends the complete set.
  await expectCalls(api, specialistConfig, { atLeast: 1 }, since);
  // The choices: every other agent, main agent first, with the saved parents chosen. Not this specialist.
  await expectChoices(page, [{ name: "SDK Coordinator", chosen: true }, { name: "Billing Specialist", chosen: true }, { name: "Research Specialist", chosen: false }, { name: "System Helper", chosen: false }]);
  await openPicker(page);
  await expect(choices(page).filter({ hasText: "SDK Specialist" })).toHaveCount(0);
  // A system agent is listed with why it cannot be chosen, and choosing it sends nothing.
  await expect(choice(page, "System Helper")).toHaveAttribute("aria-disabled", "true");await expect(choice(page, "System Helper")).toContainText("System agents can’t be chosen as parents here");
  await choice(page, "System Helper").click({ force: true });await closePicker(page);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  // Opening the choices writes nothing and is not an unsaved change.
  expectNoWrites(api, since);await expect(status(page, "No unsaved changes")).toBeVisible();await expect(saveChanges(page)).toBeDisabled();
  await cancelEdit(page).click();await expect(addParent(page)).toBeHidden();
  await expect(parentField(page).getByRole("button", { name: /^Remove / })).toHaveCount(0);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  expectNoWrites(api, since);expect(warnings).toEqual([]);

  // An empty parent set opens with nothing chosen.
  await inContext(browser, async (other, otherContext) => {
    const empty = await openEditing(other, otherContext, parents([]));
    await expectChoices(other, [{ name: "SDK Coordinator", chosen: false }, { name: "Billing Specialist", chosen: false }, { name: "Research Specialist", chosen: false }]);
    await expectParents(other, []);expectNoWrites(empty);
  });
  // The main agent is nobody's child: it has no parent choices, even in Edit.
  await inContext(browser, async (other, otherContext) => {
    const { api: mainApi } = await connect(otherContext, other, undefined, twoMore);await agentsReady(other);
    await other.getByRole("link", { name: "SDK Coordinator", exact: true }).click();await expect(relationships(other)).toBeVisible();
    await expect(childChips(other)).toHaveText(["SDK Specialist", "Billing Specialist", "Research Specialist"]);
    await expect(childChips(other).getByRole("button")).toHaveCount(0);
    await enterAgentEdit(other);await expect(status(other, "No unsaved changes")).toBeVisible();
    await expect(childChips(other).getByRole("button", { name: "Remove SDK Specialist", exact: true })).toBeEnabled();
    await expect(parentGroup(other)).toHaveCount(0);await expect(parentField(other)).toHaveCount(0);expectNoWrites(mainApi);
  });
});

// ================================ P14.B · change the parent set ===================================

test("sdk/config.delegation.toggle", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEditing(page, context);
  let since = mark(api);
  await addOne(page, "Billing Specialist");
  // One request, carrying the complete set and nothing else.
  await expectCalls(api, specialistPatch, 1, since);
  let body = await expectBody(api, specialistPatch, since);
  expect(Object.keys(body)).toEqual([]);sameSet(savedParents(api.state,specialistId), [rootId, billingId]);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(specialistPatch)]);
  await expectCalls(api, specialistConfig, { atLeast: 1 }, since);
  sameSet(savedParents(api.state, specialistId), [rootId, billingId]);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  // It is saved already, so the page has nothing left to save.
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(saveChanges(page)).toBeDisabled();

  // Adding another parent keeps the ones already there.
  since = mark(api);
  await addOne(page, "Research Specialist");
  await expectCalls(api, specialistPatch, 1, since);
  body = await expectBody(api, specialistPatch, since);sameSet(savedParents(api.state,specialistId), [rootId, billingId, researchId]);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist", "Research Specialist"]);
  sameSet(savedParents(api.state, specialistId), [rootId, billingId, researchId]);

  await readBack(page, api, ["SDK Coordinator", "Billing Specialist", "Research Specialist"]);
  // The main agent cannot be made a child: its page offers no parent choice and sends no parent write.
  since = mark(api);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();await agentsReady(page);
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();await expect(relationships(page)).toBeVisible();
  await enterAgentEdit(page);await expect(status(page, "No unsaved changes")).toBeVisible();
  await expect(parentGroup(page)).toHaveCount(0);expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.parents.remove", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEditing(page, context, parents([rootId, billingId]));
  let since = mark(api);
  await removeOne(page, "Billing Specialist");
  await expectCalls(api, specialistPatch, 1, since);
  expect(savedParents(api.state,specialistId)).toEqual([rootId]);
  await expectParents(page, ["SDK Coordinator"]);

  // The final parent is removed with an explicit empty list; the specialist stays available to admins.
  since = mark(api);
  await removeChip(page, "SDK Coordinator");
  await expect(parentStatus(page, "Removed SDK Coordinator as a parent. Saved.")).toBeVisible();
  await expectCalls(api, specialistPatch, 1, since);
  const body = await expectBody(api, specialistPatch, since);
  expect(Object.keys(body)).toEqual([]);expect(savedParents(api.state,specialistId)).toEqual([]);
  expect(savedParents(api.state, specialistId)).toEqual([]);
  await expectParents(page, []);
  await expect(status(page, "No unsaved changes")).toBeVisible();

  // Instructions still belong to this specialist: same text, still editable, nothing re-saved.
  since = mark(api);
  await sections(page).getByRole("link", { name: /Instructions/ }).click();
  await expect(instructionsBox(page)).toHaveValue("Authoritative saved instructions.");await expect(instructionsBox(page)).toBeEditable();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
  expectNoWrites(api, since);
  await sections(page).getByRole("link", { name: /Agent Settings/ }).click();

  await readBack(page, api, []);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.parents.self", async ({ page, browser, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEditing(page, context);
  // The specialist is not one of its own choices.
  await expectChoices(page, [{ name: "SDK Coordinator", chosen: true }, { name: "Billing Specialist", chosen: false }, { name: "Research Specialist", chosen: false }]);
  await openPicker(page);await expect(choices(page).filter({ hasText: "SDK Specialist" })).toHaveCount(0);await closePicker(page);
  expectNoWrites(api);
  // A change request that names the specialist itself, however it got there, is never sent that way.
  const proposed = mark(api);
  await propose(page, [rootId, specialistId, billingId]);
  await expect(parentStatus(page, "Added Billing Specialist as a parent. Saved.")).toBeVisible();
  sameSet(savedParents(api.state,specialistId), [rootId, billingId]);
  await propose(page, [rootId, billingId, specialistId]);await page.waitForTimeout(200);await expectCalls(api, specialistPatch, 1, proposed);
  expect(warnings).toEqual([]);

  // Saved state that already names the specialist as its own parent (written by another client):
  // it is not shown as a parent or offered, and the next full set leaves it out, so the app never
  // sends a set that makes the specialist its own parent.
  await inContext(browser, async (other, otherContext) => {
    const corrupt = await connect(otherContext, other, undefined, parents([rootId, specialistId]));await openSpecialist(other);
    await expectParents(other, ["SDK Coordinator"]);
    await editing(other);
    await expectChoices(other, [{ name: "SDK Coordinator", chosen: true }, { name: "Billing Specialist", chosen: false }, { name: "Research Specialist", chosen: false }]);
    const since = mark(corrupt.api);
    await addOne(other, "Billing Specialist");
    await expectCalls(corrupt.api,specialistPatch,2,since);expect(callsTo(corrupt.api,specialistPatch,since).filter(call=>call.path.includes(`/${specialistId}/sub-agents/`)).map(call=>call.method)).toEqual(["DELETE"]);
    const sent = savedParents(corrupt.api.state,specialistId) as string[];
    expect(sent).not.toContain(specialistId);sameSet(sent, [rootId, billingId]);
    sameSet(savedParents(corrupt.api.state, specialistId), [rootId, billingId]);
  });
});

test("sdk/config.agents.parents.error", async ({ browser }) => {
  // Refused outright (4xx): nothing was saved, and the saved set is what stays on show.
  await inContext(browser, async (page, context) => {
    const warnings = acornWarnings(page);
    const api = await openEditing(page, context);const since = mark(api);
    api.failNth(specialistPatch, 1, 422);
    await pick(page, "Billing Specialist");
    // The message names the one change, says nothing was changed and points at the list; it is tied to the control.
    await expect(parentAlert(page)).toHaveText(/Couldn’t add Billing Specialist as a parent\. Nothing was changed\. The list above shows the saved parent agents\./);
    await expect(parentGroup(page)).toHaveAttribute("aria-describedby", /.+/);
    expect(await parentGroup(page).evaluate(group => document.getElementById(group.getAttribute("aria-describedby")!)?.textContent ?? "")).toContain("Couldn’t add Billing Specialist as a parent.");
    await closePicker(page);
    await expectParents(page, ["SDK Coordinator"]);
    await expectCalls(api, specialistPatch, 1, since);expect(savedParents(api.state, specialistId)).toEqual([rootId]);
    // One owner: no "saved" line beside the alert.
    await expect(parentNote(page)).toHaveCount(0);
    await expect(status(page, "No unsaved changes")).toBeVisible();
    // Try again sends the same change; the alert goes once it is saved.
    await tryAgain(page).click();
    await expect(parentStatus(page, "Added Billing Specialist as a parent. Saved.")).toBeVisible();await expect(parentAlert(page)).toHaveCount(0);
    await expectCalls(api, specialistPatch, 2, since);
    sameSet(savedParents(api.state,specialistId), [rootId, billingId]);

    // A failure after that success does not read as if the success was lost.
    api.failNth(specialistPatch, 1, 422);
    await pick(page, "Research Specialist");
    await expect(parentAlert(page)).toHaveText(/Couldn’t add Research Specialist as a parent\. Nothing was changed\. The list above shows the saved parent agents\./);
    await closePicker(page);await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
    // The same change failing again is not silently the same message.
    api.failNth(specialistPatch, 1, 422);
    await tryAgain(page).click();
    await expect(parentAlert(page)).toContainText("Couldn’t add Research Specialist as a parent.");await expect(parentAlert(page)).toContainText("(attempt 2)");
    // A different change that fails replaces it with its own name.
    api.failNth(specialistPatch, 1, 422);
    await removeChip(page, "Billing Specialist");
    await expect(parentAlert(page)).toHaveText(/Couldn’t remove Billing Specialist as a parent\. Nothing was changed\. The list above shows the saved parent agents\./);
    await expect(parentAlert(page)).toHaveCount(1);await expect(parentAlert(page)).not.toContainText("attempt");
    await readBack(page, api, ["SDK Coordinator", "Billing Specialist"]);
    expect(warnings).toEqual([]);
  });

  // Saved, but the read that confirms it failed: the save may have succeeded. The page keeps the
  // last confirmed set, does not repeat the write, and a read settles it.
  await inContext(browser, async (page, context) => {
    const api = await openEditing(page, context);const since = mark(api);
    api.failAfter({ write: specialistPatch, read: specialistConfig, times: 2 });
    await pick(page, "Billing Specialist");
    await expect(parentAlert(page)).toHaveText(/The request to add Billing Specialist as a parent was sent but couldn’t be confirmed\. It may have been saved\./);
    await closePicker(page);
    // The unconfirmed choice does not replace the saved one, and cannot be changed blind.
    await expectParents(page, ["SDK Coordinator"]);await expect(removeParent(page, "SDK Coordinator")).toBeHidden();await expect(addParent(page)).toBeHidden();
    await expect(parentNote(page)).toHaveCount(0);
    // One owner: the alert, with its one action. Membership controls are hidden; table sorting remains available.
    await expect(parentGroup(page).getByRole("button", { name: /^Remove / })).toHaveCount(0);await expect(parentGroup(page)).not.toContainText("Check what was saved");
    sameSet(savedParents(api.state, specialistId), [rootId, billingId]);
    // Even a change request that reaches the handler is not sent while the outcome is unknown.
    await propose(page, [rootId, researchId]);await page.waitForTimeout(200);await expectCalls(api, specialistPatch, 1, since);
    // The check can fail too; the state stays unconfirmed.
    await checkSaved(page).click();
    await expect(parentAlert(page)).toContainText("still couldn’t be checked");
    await expect(removeParent(page, "SDK Coordinator")).toBeHidden();
    // A read that works shows the change did land.
    await checkSaved(page).click();
    await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);await expect(removeParent(page, "SDK Coordinator")).toBeEnabled();
    await expect(parentAlert(page)).toHaveCount(0);await expect(parentStatus(page, "The request to add Billing Specialist as a parent was saved.")).toBeVisible();
    await expectCalls(api, specialistPatch, 1, since);
    await readBack(page, api, ["SDK Coordinator", "Billing Specialist"]);
  });

  // No definite answer to the write (5xx), and the read shows it did not land.
  await inContext(browser, async (page, context) => {
    const api = await openEditing(page, context);const since = mark(api);
    api.failNth(specialistPatch, 1, 503);
    await pick(page, "Billing Specialist");
    await expect(parentAlert(page)).toContainText("It may have been saved.");await closePicker(page);
    await expectParents(page, ["SDK Coordinator"]);await expect(removeParent(page, "SDK Coordinator")).toBeHidden();
    await checkSaved(page).click();
    await expect(parentAlert(page)).toHaveText(/The request to add Billing Specialist as a parent wasn’t saved\. The list above shows the saved parent agents\./);
    // Nothing to retry from here: the user decides afresh, so no dead Try again is offered.
    await expect(tryAgain(page)).toHaveCount(0);
    await expectParents(page, ["SDK Coordinator"]);await expect(removeParent(page, "SDK Coordinator")).toBeEnabled();
    await expectCalls(api, specialistPatch, 1, since);expect(savedParents(api.state, specialistId)).toEqual([rootId]);
  });

  // Answered as saved, but the read shows the old set: nothing is left unknown, and it says so.
  await inContext(browser, async (page, context) => {
    const api = await openEditing(page, context);const since = mark(api);
    api.setWritesEnabled(false);
    await pick(page, "Research Specialist");
    await expect(parentAlert(page)).toHaveText(/The request to add Research Specialist as a parent was answered, but it wasn’t saved\. The list above shows the saved parent agents\./);
    await closePicker(page);
    await expectParents(page, ["SDK Coordinator"]);await expect(removeParent(page, "SDK Coordinator")).toBeEnabled();
    await expectCalls(api, specialistPatch, 1, since);
  });
});

test("sdk/config.agents.parents.busy", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEditing(page, context);const since = mark(api);
  // The write is parked before Core processes it: saved state is still the old set.
  const held = api.hold(specialistPatch, { when: "before" });
  await pick(page, "Billing Specialist");
  await expectCalls(api, specialistPatch, 1, since);await held.held;
  await expectParents(page, ["SDK Coordinator"]);
  expect(savedParents(api.state, specialistId)).toEqual([rootId]);
  // Saving is said once, where the choice was made: in the open picker, not also under the list.
  await expect(picker(page).getByText("Saving parent agents…", { exact: true })).toBeVisible();await expect(choices(page)).toHaveCount(0);
  await expect(parentNote(page)).toHaveCount(0);
  // An overlapping change is refused: the picker offers nothing, Remove is disabled, and a second
  // activation that reaches the handler all the same (the component's own event) sends nothing.
  await expect(removeParent(page, "SDK Coordinator")).toBeHidden();
  await propose(page, [rootId, billingId, researchId]);await propose(page, []);
  await page.waitForTimeout(200);await expectCalls(api, specialistPatch, 1, since);
  held.release();
  await expect(parentStatus(page, "Added Billing Specialist as a parent. Saved.")).toBeVisible();await closePicker(page);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  sameSet(savedParents(api.state, specialistId), [rootId, billingId]);
  // The next change starts from the confirmed set, so the two writes are in order and complete.
  await addOne(page, "Research Specialist");
  await expectCalls(api, specialistPatch, 2, since);
  sameSet(savedParents(api.state,specialistId), [rootId, billingId, researchId]);

  // While a write is parked the page cannot be left and Edit cannot be cancelled, as during any
  // save, so its answer arrives where it can be seen, even when it is a refusal.
  const late = api.hold(specialistPatch, { when: "before" });api.failNth(specialistPatch, 1, 409);
  await removeChip(page, "Research Specialist");
  await expectCalls(api, specialistPatch, 3, since);await late.held;
  const here = page.url();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await cancelEdit(page).click();
  await sections(page).getByRole("link", { name: /Instructions/ }).click();
  expect(page.url()).toBe(here);await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(parentStatus(page, "Saving parent agents…")).toBeVisible();await expect(cancelEdit(page)).toBeVisible();
  late.release();
  await expect(parentAlert(page)).toContainText("Couldn’t remove Research Specialist as a parent.");
  await expectParents(page, ["SDK Coordinator", "Billing Specialist", "Research Specialist"]);
  // Once it has settled, leaving works, and another agent's page shows only its own parents.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();await agentsReady(page);
  await page.getByRole("link", { name: "Billing Specialist", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("Billing Specialist");
  await expectParents(page, ["SDK Coordinator"]);await expect(parentAlert(page)).toHaveCount(0);await expect(parentNote(page)).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.parents.cycle-rejected", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // Billing Specialist already takes work from SDK Specialist, so it cannot also be its parent.
  const api = await openEditing(page, context, fixture => { twoMore(fixture);(fixture.configs[billingId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, specialistId]; });
  const since = mark(api);
  await pick(page, "Billing Specialist");
  // Core's refusal is shown in the app's words, with the agent's name and never its ID.
  await expect(parentAlert(page)).toHaveText(/Couldn’t add Billing Specialist as a parent\. Adding Billing Specialist would create a loop of agents handing work to each other\. Nothing was changed\. The list above shows the saved parent agents\./);
  await expect(relationships(page)).not.toContainText(billingId);
  // The picker does not stay open over the refusal. Opened again, it shows no ID either.
  await expect(picker(page)).toBeHidden();await openPicker(page);await expect(picker(page)).not.toContainText(billingId);
  // Having been refused for a loop, it can no longer be chosen, and says why.
  await expect(choice(page, "Billing Specialist")).toHaveAttribute("aria-disabled", "true");await expect(choice(page, "Billing Specialist")).toContainText("Would create a loop with this agent");
  await closePicker(page);
  // The last confirmed set stays, on the page and in Core.
  await expectParents(page, ["SDK Coordinator"]);
  await expectCalls(api, specialistPatch, 1, since);
  expect(callsTo(api,specialistPatch,since)[0]).toMatchObject({method:"PUT",path:`/api/v1/agents/${billingId}/sub-agents/${specialistId}`});
  expect(savedParents(api.state, specialistId)).toEqual([rootId]);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  // A parent that makes no loop still saves, from the confirmed set, and the refusal is cleared.
  await addOne(page, "Research Specialist");
  sameSet(savedParents(api.state,specialistId), [rootId, researchId]);
  await expect(parentAlert(page)).toHaveCount(0);
  await readBack(page, api, ["SDK Coordinator", "Research Specialist"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.parents.cancel-config", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEditing(page, context);const since = mark(api);
  // Drafts in Config and Instructions, then a parent change in between.
  await descriptionBox(page).fill("Draft description");
  await sections(page).getByRole("link", { name: /Instructions/ }).click();await instructionsBox(page).fill("Draft instructions");
  await sections(page).getByRole("link", { name: /Agent Settings/ }).click();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await addOne(page, "Billing Specialist");
  // The parent write carries only the parent set; the drafts are still drafts.
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(specialistPatch)]);
  expect(await expectBody(api,specialistPatch,since)).toEqual({});
  await expect(status(page, "Unsaved changes")).toBeVisible();await expect(descriptionBox(page)).toHaveValue("Draft description");

  // Cancel is pressed with the relationships section in view, far below the top of the page.
  await relationships(page).scrollIntoViewIfNeeded();
  await cancelEdit(page).click();
  await expectAgentReadState(page);
  // Cancel says what it dropped and what it did not: the parent change was already saved. The page goes to that message.
  await expect(main(page).getByText(`Draft changes discarded. ${keptNote}`, { exact: true })).toBeInViewport();
  // The saved line is still there as a fact, with no action: parents are changed only in Edit.
  await expect(parentStatus(page, "Added Billing Specialist as a parent. Saved.")).toBeVisible();await expect(undo(page)).toHaveCount(0);
  // The drafts are gone; the parent relationship is not.
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  await expect(main(page).getByText("Draft description", { exact: true })).toHaveCount(0);
  await sections(page).getByRole("link", { name: /Instructions/ }).click();
  await expect(page.getByRole("tabpanel", { name: "Block Preview", exact: true }).getByText("Authoritative saved instructions.", { exact: true })).toBeVisible();
  // The note is on the Cancel message wherever Cancel left the user, not only on Config.
  await expect(main(page).getByText(`Draft changes discarded. ${keptNote}`, { exact: true })).toBeVisible();
  await sections(page).getByRole("link", { name: /Agent Settings/ }).click();
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(specialistPatch)]);
  sameSet(savedParents(api.state, specialistId), [rootId, billingId]);
  expect(api.configs[specialistId].description).toBe("Authoritative saved description");
  await readBack(page, api, ["SDK Coordinator", "Billing Specialist"]);
  // Editing again starts from the saved parents.
  await editing(page);await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  await expect(descriptionBox(page)).toHaveValue("Authoritative saved description");

  // With no draft to discard, Cancel still says the parent change was kept.
  await removeOne(page, "Billing Specialist");
  await cancelEdit(page).click();await expectAgentReadState(page);
  await expect(main(page).getByText(keptNote, { exact: true })).toBeVisible();await expect(main(page).getByText(/discarded/)).toHaveCount(0);
  await expectParents(page, ["SDK Coordinator"]);
  // The note belongs to one Edit: the next Edit starts without it, and an Edit that changes no parent says nothing of parents.
  await editing(page);await expect(main(page).getByText(keptNote, { exact: false })).toHaveCount(0);
  await descriptionBox(page).fill("Another draft");await cancelEdit(page).click();await expectAgentReadState(page);
  await expect(main(page).getByText("Changes discarded.", { exact: true })).toBeVisible();
  expect(savedParents(api.state, specialistId)).toEqual([rootId]);
  expect(warnings).toEqual([]);
});

// ================================ P14.C · availability from the table ============================

test("sdk/config.agents.availability.change", async ({ browser }) => {
  interface Case { name: string; query: string; prepare?: (api: Api) => void; scope: { scope_type: string; scope_id: string; label: string }; before: { on: boolean; setAt: string; source: "Set here" | "Inherited" }; document?: Record<string, unknown> }
  const support = { scope_type: "division", scope_id: "division-support", label: "Support" }, product = { ...productRef, label: "Connected product" };
  const cases: Case[] = [
    { name: "inherited and on, turned off at a product", query: productQuery, scope: product, before: { on: true, setAt: "Tenant", source: "Inherited" } },
    { name: "set here and off, turned on at a product", query: productQuery, prepare: api => seedAvailability(api.state, specialistId, productRef, false), scope: product, before: { on: false, setAt: "Connected product", source: "Set here" } },
    { name: "created at the product, turned off there", query: productQuery, prepare: api => seedOwnership(api.state, specialistId, productRef), scope: product, before: { on: true, setAt: "Tenant", source: "Inherited" }, document: { scoped_creation: true, scoped_creation_scope_type: "product", scoped_creation_scope_id: productId } },
    { name: "inherited off from the product, turned on at a child scope", query: divisionQuery, prepare: api => { hierarchy(api);seedAvailability(api.state, specialistId, productRef, false); }, scope: support, before: { on: false, setAt: "Connected product", source: "Inherited" } },
  ];
  for (const item of cases) await test.step(item.name, () => inContext(browser, async (page, context) => {
    const warnings = acornWarnings(page);
    const api = await openProduct(page, context, item.prepare, item.query);
    await expectShown(page, "SDK Specialist", item.before);
    const since = mark(api), next = !item.before.on;
    await saveOpposite(page, "SDK Specialist");
    await expectShown(page, "SDK Specialist", { on: next, setAt: item.scope.label, source: "Set here" });
    // One write: an add binding for on, a remove binding for off, at the selected scope.
    await expectCalls(api, bindingPut, 1, since);expect(writeSequence(api, since)).toEqual([bindingPut]);
    const body = await expectBody(api, bindingPut, since);
    expect(body).toMatchObject({ provider_id: "standalone", scope_type: item.scope.scope_type, scope_id: item.scope.scope_id, resource_type: "sub_agent", resource_id: specialistId, binding_action: next ? "add" : "remove" });
    expect(body.binding_document).toEqual({ ...item.document, enabled: next });
    expect(savedBindings(api.state, specialistId, item.scope.scope_id)).toHaveLength(1);
    await expect(anyDialog(page)).toHaveCount(0);
    // The other agents are untouched.
    await expect(row(page, "SDK Coordinator")).toContainText("On");
    await reloadAndReadBack(page, api, async reloaded => { await agentsReady(reloaded);await expectShown(reloaded, "SDK Specialist", { on: next, setAt: item.scope.label, source: "Set here" }); });
    expect(warnings).toEqual([]);
  }));

  // Targets that are not allowed: neither the main agent nor a system agent has a switch.
  await test.step("denied targets", () => inContext(browser, async (page, context) => {
    const api = await openProduct(page, context, fixture => seedSpecialist(fixture.state, { id: systemId, name: "System Helper", system: true }));
    await expect(row(page, "SDK Coordinator").getByRole("switch")).toHaveCount(0);await expect(row(page, "SDK Coordinator")).toContainText("On");
    // System availability remains a read-only value without a repeated management note.
    await expect(toggle(page, "System Helper")).toHaveCount(0);
    await expect(availableCell(page, "System Helper").getByText("On",{exact:true})).toBeVisible();
    await expect(toggle(page, "SDK Specialist")).toBeEnabled();
    expectNoWrites(api);
  }));
});

test("sdk/config.agents.availability.source", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // At a division: one agent switched off at the parent product, one set at this division, one never set.
  const support = { scope_type: "division", scope_id: "division-support" };
  const api = await openProduct(page, context, fixture => {
    hierarchy(fixture);twoMore(fixture);
    seedAvailability(fixture.state, specialistId, productRef, false);
    seedAvailability(fixture.state, billingId, productRef, false);seedAvailability(fixture.state, billingId, support, true);
    seedSpecialist(fixture.state, { id: systemId, name: "Explicit Specialist" });seedAvailability(fixture.state, systemId, productRef, true);
  }, divisionQuery);
  await expect(table(page).getByRole("columnheader", { name: "Availability", exact: true })).toBeVisible();
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Inherited" });
  await expectShown(page, "Billing Specialist", { on: true, setAt: "Support", source: "Set here" });
  await expectShown(page, "Research Specialist", { on: true, setAt: "Tenant", source: "Inherited" });
  // Switched on explicitly at the parent product: inherited as on, from that product, not from the tenant default.
  await expectShown(page, "Explicit Specialist", { on: true, setAt: "Connected product", source: "Inherited" });
  // Each row says both where and whether it was inherited, and never mixes the two up.
  await expect(sourceCell(page, "SDK Specialist")).not.toContainText("Set here");await expect(sourceCell(page, "Billing Specialist")).not.toContainText("Inherited");
  // The main agent is always on and has no source.
  await expect(row(page, "SDK Coordinator")).toContainText("On");await expect(sourceCell(page, "SDK Coordinator")).toHaveText("Tenant");
  // The same facts on the agent's own page.
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  const metadata = page.locator('dl[aria-label="Agent metadata"]').first();
  await expect(metadata).toContainText("Off");await expect(metadata).toContainText("Inherited from Connected product");
  expectNoWrites(api);expect(warnings).toEqual([]);
});

test("sdk/config.agents.availability.confirm", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openProduct(page, context);const since = mark(api);
  const held = api.hold(bindingPut, { when: "before" });
  await saveOpposite(page, "SDK Specialist");
  // Sent at once: the request is already on the wire and no dialog asked first.
  await expectCalls(api, bindingPut, 1, since);await held.held;
  await expect(anyDialog(page)).toHaveCount(0);await expect(page.getByText("Change availability?", { exact: true })).toHaveCount(0);
  await expect(toggle(page, "SDK Specialist")).toHaveAccessibleName(/availability, Off$/);await expect(toggle(page, "SDK Specialist")).toBeDisabled();
  await expect(availableCell(page, "SDK Specialist")).toContainText("Saving…");
  await expect(sourceCell(page, "SDK Specialist")).toContainText("Tenant");
  // Activating it again while pending sends nothing more.
  await toggle(page, "SDK Specialist").click({ force: true });
  // A real second activation that gets past the disabled attribute: the handler itself must refuse it.
  await toggle(page, "SDK Specialist").evaluate((input: HTMLInputElement) => { input.disabled = false;input.checked = !input.checked;input.dispatchEvent(new Event("change", { bubbles: true })); });
  await page.waitForTimeout(200);await expectCalls(api, bindingPut, 1, since);
  await expect(toggle(page, "SDK Specialist")).toHaveAccessibleName(/availability, Off$/);
  held.release();
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" });
  await expect(toggle(page, "SDK Specialist")).toBeEnabled();
  await expectCalls(api, bindingPut, 1, since);
  expect((await expectBody(api, bindingPut, since)).binding_action).toBe("remove");
  await expect(anyDialog(page)).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.availability.busy", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openProduct(page, context, twoMore);const since = mark(api);
  const held = api.hold(call => call.method === "PUT" && call.body.resource_id === specialistId, { when: "after" });
  await saveOpposite(page, "SDK Specialist");
  await expectCalls(api, bindingPut, 1, since);await held.held;
  await expect(toggle(page, "SDK Specialist")).toBeDisabled();await expect(availableCell(page, "SDK Specialist")).toContainText("Saving…");
  // A second activation, by pointer or keyboard, cannot send a second change.
  await toggle(page, "SDK Specialist").click({ force: true });
  await toggle(page, "SDK Specialist").focus().catch(() => {});await page.keyboard.press("Space");
  await expectCalls(api, call => call.method === "PUT" && call.body.resource_id === specialistId, 1, since);
  // Pending is per agent: another agent's switch still works meanwhile.
  await expect(toggle(page, "Billing Specialist")).toBeEnabled();
  await saveOpposite(page, "Billing Specialist");
  await expectShown(page, "Billing Specialist", { on: false, setAt: "Connected product", source: "Set here" });
  await expect(toggle(page, "SDK Specialist")).toBeDisabled();
  held.release();
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" });await expect(toggle(page, "SDK Specialist")).toBeEnabled();
  // Billing's result was not lost when the specialist's older answer arrived.
  await expectShown(page, "Billing Specialist", { on: false, setAt: "Connected product", source: "Set here" });
  await expectCalls(api, bindingPut, 2, since);
  expect(callsTo(api, bindingPut, since).map(call => call.body.resource_id).sort()).toEqual([specialistId, billingId].sort());
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.availability.enable-new", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // A custom agent created at this product and switched off there: one binding holds both facts.
  const owned = { scoped_creation: true, scoped_creation_scope_type: "product", scoped_creation_scope_id: productId };
  const api = await openProduct(page, context, fixture => { fixture.state.effective.resource_bindings.push(subAgentBinding(productRef, specialistId, "remove", { ...owned, enabled: false })); });
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" });
  const since = mark(api);
  await saveOpposite(page, "SDK Specialist");
  await expectShown(page, "SDK Specialist", { on: true, setAt: "Connected product", source: "Set here" });
  // An enabled binding at the active scope that keeps the record of where the agent was created.
  const body = await expectBody(api, bindingPut, since);
  expect(body).toMatchObject({ scope_type: "product", scope_id: productId, resource_type: "sub_agent", resource_id: specialistId, binding_action: "add" });
  expect(body.binding_document).toEqual({ ...owned, enabled: true });
  // Only that: the specialist's separate delegation flag is not written or changed.
  expect(writeSequence(api, since)).toEqual([bindingPut]);
  expect(writes(api, since).some(call => call.path.endsWith("/enabled") || call.method === "PATCH")).toBe(false);
  expect(api.sub.enabled).toBe(false);
  await reloadAndReadBack(page, api, async reloaded => { await agentsReady(reloaded);await expectShown(reloaded, "SDK Specialist", { on: true, setAt: "Connected product", source: "Set here" }); });
  // Still created here, so still editable here.
  await expect(row(page, "SDK Specialist")).toContainText("This product");
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.availability.event-isolation", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openProduct(page, context);const since = mark(api);
  const onList = async () => { await expect(page).toHaveURL(listUrl(productQuery));await expect(table(page)).toBeVisible();await expect(page.locator("#agents-page-heading")).not.toContainText("SDK Specialist"); };
  // Pointer: on the switch itself.
  await saveOpposite(page, "SDK Specialist");
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" });await onList();
  // Pointer: clicking the switch again turns it back on, still without opening the row.
  await saveOpposite(page, "SDK Specialist");
  await expectShown(page, "SDK Specialist", { on: true, setAt: "Connected product", source: "Set here" });await onList();
  // Keyboard: Space toggles; Enter on a switch does nothing, and neither opens the row.
  await saveOpposite(page,"SDK Specialist",true);
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" });await onList();
  await page.keyboard.press("Enter");await onList();
  await expectCalls(api, bindingPut, 3, since);
  // No agent was opened: no detail was read.
  expect(callsTo(api, specialistConfig, since)).toHaveLength(0);
  // The rest of the row still opens the agent.
  await row(page, "SDK Specialist").getByRole("cell").first().click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
  expect(warnings).toEqual([]);
});

// ================================ P14.D · failure, retry, no target ==============================

test("sdk/config.agents.availability.error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openProduct(page, context);const since = mark(api);
  api.failNth(bindingPut, 1, 403);
  const held = api.hold(bindingPut, { when: "before" });
  const control = toggle(page, "SDK Specialist");
  await saveOpposite(page,"SDK Specialist");
  try {
    await held.held;
    await expect(control).toHaveAccessibleName(/availability, Off$/);
    await expect(control).toBeDisabled();
  } finally {
    held.release();
  }
  const alert = availabilityAlert(page, "SDK Specialist");
  await expect(alert).toContainText("Couldn’t change availability for SDK Specialist.");
  await expect(alert).toContainText("It is still on for Connected product.");
  // Told once, in the agent's row: not also above the table.
  await expect(catalog(page).getByRole("alert")).toHaveCount(1);
  // With the agent filtered off this page of the list, the same message is shown above the table instead, once.
  await page.getByRole("searchbox", { name: "Search agents", exact: true }).fill("Coordinator");
  await expect(row(page, "SDK Specialist")).toHaveCount(0);
  await expect(catalog(page).getByRole("alert")).toHaveCount(1);await expect(catalog(page).getByRole("alert")).toContainText("Couldn’t change availability for SDK Specialist.");
  await page.getByRole("searchbox", { name: "Search agents", exact: true }).fill("");
  await expect(alert).toBeVisible();await expect(catalog(page).getByRole("alert")).toHaveCount(1);
  // The last saved availability stays on show and can be changed again.
  await expectShown(page, "SDK Specialist", { on: true, setAt: "Tenant", source: "Inherited" });await expect(toggle(page, "SDK Specialist")).toBeEnabled();
  await expectCalls(api, bindingPut, 1, since);expect(savedBindings(api.state, specialistId, productId)).toHaveLength(0);
  await expect(anyDialog(page)).toHaveCount(0);
  await reloadAndReadBack(page, api, async reloaded => { await agentsReady(reloaded);await expectShown(reloaded, "SDK Specialist", { on: true, setAt: "Tenant", source: "Inherited" }); });
  // A reload is a fresh read, so the old error is not carried over.
  await expect(catalog(page).getByRole("alert")).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.availability.retry", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openProduct(page, context, twoMore);const since = mark(api);
  const target = { provider_id: "standalone", scope_type: "product", scope_id: productId, resource_type: "sub_agent" };
  // The specialist's change is refused; then another agent is changed successfully.
  api.failNth(bindingPut, 1, 409);
  await saveOpposite(page, "SDK Specialist");
  await expect(availabilityAlert(page, "SDK Specialist")).toContainText("Couldn’t change availability for SDK Specialist.");
  await saveOpposite(page, "Billing Specialist");
  await expectShown(page, "Billing Specialist", { on: false, setAt: "Connected product", source: "Set here" });
  // Try again repeats the refused change: the same agent, the same value, the same scope.
  await availabilityAction(page, "SDK Specialist", "Try again").click();
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" });
  await expect(availabilityAlert(page, "SDK Specialist")).toHaveCount(0);
  const sent = callsTo(api, bindingPut, since).map(call => call.body);
  expect(sent).toHaveLength(3);
  expect(sent[0]).toMatchObject({ ...target, resource_id: specialistId, binding_action: "remove" });
  expect(sent[1]).toMatchObject({ ...target, resource_id: billingId, binding_action: "remove" });
  expect(sent[2]).toMatchObject({ ...target, resource_id: specialistId, binding_action: "remove" });
  expect(sent[2].binding_document).toEqual({ enabled: false });
  // Billing was not touched by the retry.
  await expectShown(page, "Billing Specialist", { on: false, setAt: "Connected product", source: "Set here" });

  // Retrying with the switch itself also goes to the same agent and scope.
  api.failNth(bindingPut, 1, 409);
  await saveOpposite(page, "Research Specialist");
  await expect(availabilityAlert(page, "Research Specialist")).toBeVisible();await expect(toggle(page, "Research Specialist")).toHaveAccessibleName(/availability, On$/);
  const again = mark(api);
  await saveOpposite(page, "Research Specialist");
  await expectShown(page, "Research Specialist", { on: false, setAt: "Connected product", source: "Set here" });
  await expect(availabilityAlert(page, "Research Specialist")).toHaveCount(0);
  expect(await expectBody(api, bindingPut, again)).toMatchObject({ ...target, resource_id: researchId, binding_action: "remove" });
  await expectCalls(api, bindingPut, 1, again);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.availability.no-target", async ({ browser }) => {
  // Tenant: there is no product or scope to save availability to, whichever way the switch points.
  await inContext(browser, async (page, context) => {
    const warnings = acornWarnings(page);
    const { api } = await connect(context, page, undefined, fixture => { twoMore(fixture);seedAvailability(fixture.state, billingId, { scope_type: "tenant", scope_id: "tenant" }, false); });await agentsReady(page);
    await expect(toggle(page, "SDK Specialist")).toHaveAccessibleName(/availability, On$/);await expect(toggle(page, "Billing Specialist")).toHaveAccessibleName(/availability, Off$/);
    for (const name of ["SDK Specialist", "Billing Specialist", "Research Specialist"]) await expect(toggle(page, name)).toBeDisabled();
    // The page says why, and what to do.
    await expect(catalog(page)).toContainText("Select a scope.");
    await toggle(page, "SDK Specialist").click({ force: true });await toggle(page, "Billing Specialist").click({ force: true });
    // Even an activation that gets past the disabled attribute sends nothing and changes nothing.
    await toggle(page, "SDK Specialist").evaluate((input: HTMLInputElement) => { input.disabled = false;input.checked = !input.checked;input.dispatchEvent(new Event("change", { bubbles: true })); });
    await page.waitForTimeout(200);
    await expect(toggle(page, "SDK Specialist")).toHaveAccessibleName(/availability, On$/);await expect(toggle(page, "Billing Specialist")).toHaveAccessibleName(/availability, Off$/);
    expectNoWrites(api);await expect(catalog(page).getByRole("alert")).toHaveCount(0);
    expect(warnings).toEqual([]);
  });
  // A product: until its availability has been read there is no switch to press; then it is enabled.
  await inContext(browser, async (page, context) => {
    let api!: Api;
    const read = { hold: null as ReturnType<Api["hold"]> | null };
    const connected = connect(context, page, productQuery, fixture => { api = fixture;read.hold = fixture.hold(effectiveRead, { when: "before" }); });
    await read.hold!.held;
    await expect(page.getByRole("switch")).toHaveCount(0);
    read.hold!.release();await connected;await agentsReady(page);
    await expect(toggle(page, "SDK Specialist")).toBeEnabled();
    await expect(catalog(page)).not.toContainText("Select a scope.");
    expectNoWrites(api);
  });
});

test("sdk/config.agents.availability.confirmation-error", async ({ browser }) => {
  // The binding was saved but the read that confirms it failed: a distinct unconfirmed state.
  await inContext(browser, async (page, context) => {
    const warnings = acornWarnings(page);
    const api = await openProduct(page, context);const since = mark(api);
    api.failAfter({ write: bindingPut, read: effectiveRead, times: 2 });
    await saveOpposite(page, "SDK Specialist");
    const alert = availabilityAlert(page, "SDK Specialist");
    await expect(alert).toContainText("couldn’t be confirmed");await expect(alert).toContainText("It may have been applied.");
    await expect(toggle(page, "SDK Specialist")).toHaveAccessibleName(/availability, Off$/);await expect(toggle(page, "SDK Specialist")).toBeDisabled();
    await expect(sourceCell(page, "SDK Specialist")).toContainText("Tenant");
    expect(savedBindings(api.state, specialistId, productId)).toHaveLength(1);
    // Checking can fail as well; nothing is assumed.
    await availabilityAction(page, "SDK Specialist", "Check availability").click();
    await expect(alert).toContainText("still couldn’t be checked");await expect(toggle(page, "SDK Specialist")).toBeDisabled();
    // A read that works reconciles it: the change had been applied.
    await availabilityAction(page, "SDK Specialist", "Check availability").click();
    await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" });
    await expect(toggle(page, "SDK Specialist")).toBeEnabled();await expect(alert).toHaveCount(0);
    // Reconciling read; it never wrote again.
    await expectCalls(api, bindingPut, 1, since);
    await reloadAndReadBack(page, api, async reloaded => { await agentsReady(reloaded);await expectShown(reloaded, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" }); });
    expect(warnings).toEqual([]);
  });
  // No definite answer to the write itself (5xx), and the read shows it was not applied.
  await inContext(browser, async (page, context) => {
    const api = await openProduct(page, context);const since = mark(api);
    api.failNth(bindingPut, 1, 502);
    await saveOpposite(page, "SDK Specialist");
    const alert = availabilityAlert(page, "SDK Specialist");
    await expect(alert).toContainText("It may have been applied.");await expect(toggle(page, "SDK Specialist")).toBeDisabled();
    await expect(toggle(page, "SDK Specialist")).toHaveAccessibleName(/availability, Off$/);
    await availabilityAction(page, "SDK Specialist", "Check availability").click();
    await expect(alert).toContainText("The change wasn’t applied.");
    await expectShown(page, "SDK Specialist", { on: true, setAt: "Tenant", source: "Inherited" });await expect(toggle(page, "SDK Specialist")).toBeEnabled();
    await expectCalls(api, bindingPut, 1, since);
  });
  // Answered as saved, but the confirming read shows the old setting: known, not unconfirmed.
  await inContext(browser, async (page, context) => {
    const api = await openProduct(page, context);const since = mark(api);
    api.setWritesEnabled(false);
    await saveOpposite(page, "SDK Specialist");
    const alert = availabilityAlert(page, "SDK Specialist");
    await expect(alert).toContainText("The change wasn’t applied.");await expect(alert).not.toContainText("may have been");
    await expectShown(page, "SDK Specialist", { on: true, setAt: "Tenant", source: "Inherited" });await expect(toggle(page, "SDK Specialist")).toBeEnabled();
    await expectCalls(api, bindingPut, 1, since);
  });
});

test("sdk/config.agents.availability.cancel-config", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // Created at this product, so its settings can be edited here as well.
  const api = await openProduct(page, context, fixture => seedOwnership(fixture.state, specialistId, productRef));
  const since = mark(api);
  await saveOpposite(page, "SDK Specialist");
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" });
  // Then edit Config and cancel.
  await openSpecialist(page);
  const metadata = page.locator('dl[aria-label="Agent metadata"]').first();
  await expect(metadata).toContainText("Off");
  await enterAgentEdit(page);await descriptionBox(page).fill("Draft description");await expect(status(page, "Unsaved changes")).toBeVisible();
  await cancelEdit(page).click();
  await expectAgentReadState(page);await expect(main(page).getByText("Changes discarded.", { exact: true })).toBeVisible();
  // Cancel dropped the draft and nothing else: availability is as it was saved.
  await expect(metadata).toContainText("Off");await expect(metadata).toContainText("This product");
  await expect(metadata).not.toContainText("Overridden for");
  expect(writeSequence(api, since)).toEqual([bindingPut]);
  expect(api.configs[specialistId].description).toBe("Authoritative saved description");
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();await agentsReady(page);
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" });
  await reloadAndReadBack(page, api, async reloaded => { await agentsReady(reloaded);await expectShown(reloaded, "SDK Specialist", { on: false, setAt: "Connected product", source: "Set here" }); });
  expect(writeSequence(api, since)).toEqual([bindingPut]);
  expect(warnings).toEqual([]);
});

// ================================ Beyond the manifest =============================================

test("p14/a refused Remove leaves the pressed control where it was, with the message in view", async ({ page, context }) => {
  // An explicit server refusal leaves the single row in place.
  const api = await openEditing(page, context);
  api.failNth(specialistPatch, 1, 422);
  const since = mark(api);
  // The message goes under the list: nothing is inserted above the control that was pressed, so
  // the only movement is the page scrolling as far as it must to show the message, and the control stays in view.
  const offset = () => removeParent(page, "SDK Coordinator").evaluate(button => button.getBoundingClientRect().top - button.closest("section")!.getBoundingClientRect().top);
  await removeParent(page, "SDK Coordinator").scrollIntoViewIfNeeded();
  const before = await offset();
  await removeChip(page, "SDK Coordinator");
  await expect(parentAlert(page)).toHaveText(/Couldn’t remove SDK Coordinator as a parent\. Nothing was changed\. The list above shows the saved parent agents\./);
  await expect(removeParent(page, "SDK Coordinator")).toBeEnabled();
  expect(Math.abs(await offset() - before), "nothing grew above the pressed Remove").toBeLessThanOrEqual(1);
  await expect(removeParent(page, "SDK Coordinator")).toBeInViewport({ ratio: 1 });await expect(parentAlert(page)).toBeInViewport({ ratio: 1 });
  expect(await parentAlert(page).evaluate(alert => Boolean(document.querySelector("[data-p14-parent-edit] acorn-combobox")!.compareDocumentPosition(alert) & Node.DOCUMENT_POSITION_FOLLOWING)), "the message is after the list").toBe(true);
  await expectParents(page, ["SDK Coordinator"]);
  await expectCalls(api,specialistPatch,1,since);expect(callsTo(api,specialistPatch,since)[0].method).toBe("DELETE");
  expect(savedParents(api.state, specialistId)).toEqual([rootId]);
});

test("p14/a parent change can be undone where it was made, while editing", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEditing(page, context);const since = mark(api);
  await addOne(page, "Billing Specialist");
  // Undo sits with the confirmation and sends the set from before.
  await undo(page).click();
  await expect(parentStatus(page, "Removed Billing Specialist as a parent. Saved.")).toBeVisible();await expectParents(page, ["SDK Coordinator"]);
  await expectCalls(api, specialistPatch, 2, since);expect(savedParents(api.state,specialistId)).toEqual([rootId]);
  // Undo of an Undo puts it back.
  await undo(page).click();
  await expect(parentStatus(page, "Added Billing Specialist as a parent. Saved.")).toBeVisible();await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  // Undo is the change in reverse against what is saved now, not a remembered set: after another
  // admin adds a parent, Undo of "added Billing" must not also remove theirs.
  (api.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, billingId, researchId];
  const elsewhere = mark(api);
  await undo(page).click();
  await expect(parentAlert(page)).toContainText("Parent agents were changed elsewhere since this page read them");
  expect(callsTo(api, specialistPatch, elsewhere)).toHaveLength(0);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist", "Research Specialist"]);
  // Outside Edit there is no Undo: parents are changed only in Edit.
  await removeOne(page, "Research Specialist");await expect(undo(page)).toBeVisible();
  await cancelEdit(page).click();await expectAgentReadState(page);
  await expect(main(page).getByText(keptNote, { exact: true })).toBeVisible();
  await expect(parentStatus(page, "Removed Research Specialist as a parent. Saved.")).toBeVisible();await expect(undo(page)).toHaveCount(0);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  // The saved line is about the last change on this visit: leaving the agent and coming back drops it.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();await agentsReady(page);await openSpecialist(page);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);await expect(parentNote(page)).toHaveCount(0);
  await expectCalls(api, specialistPatch, 4, since);sameSet(savedParents(api.state, specialistId), [rootId, billingId]);
  await readBack(page, api, ["SDK Coordinator", "Billing Specialist"]);
  expect(warnings).toEqual([]);
});

test("p14/the parents read at Edit has its own loading, error and Retry", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, twoMore);await openSpecialist(page);
  await expectParents(page, ["SDK Coordinator"]);
  // Loading: the saved parents stay on show, and nothing can be changed yet.
  const held = api.hold(specialistConfig, { when: "before" });
  await enterAgentEdit(page);await held.held;
  await expectParents(page, ["SDK Coordinator"]);
  // Said in the section itself, and until it is done there is no picker and no Remove.
  await expect(parentStatus(page, "Loading parent agents…")).toBeVisible();
  await expect(addParent(page)).toBeHidden();await expect(removeParent(page, "SDK Coordinator")).toBeHidden();
  // Meanwhile another client adds a parent: the fresh read shows it, so the next full set keeps it.
  (api.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, researchId];
  held.release();
  await expect(addParent(page)).toBeEnabled();await expect(parentNote(page)).toHaveCount(0);
  await expectParents(page, ["SDK Coordinator", "Research Specialist"]);
  const since = mark(api);
  await addOne(page, "Billing Specialist");
  sameSet(savedParents(api.state,specialistId), [rootId, researchId, billingId]);
  await cancelEdit(page).click();await expectAgentReadState(page);

  // Error: said in Edit, with Retry. Not a silent read-only list.
  api.failNth(specialistConfig, 1, 503);
  await enterAgentEdit(page);
  await expect(parentAlert(page)).toHaveText(/Couldn’t read this agent’s parent agents, so they can’t be changed yet\./);
  await expect(removeParent(page, "SDK Coordinator")).toBeHidden();await expect(addParent(page)).toBeHidden();
  const before = mark(api);
  await parentAlertAction(page, "Retry reading parent agents").click();
  await expect(parentAlert(page)).toHaveCount(0);await expect(removeParent(page, "SDK Coordinator")).toBeEnabled();await expect(addParent(page)).toBeEnabled();
  await expectCalls(api, specialistConfig, { atLeast: 1 }, before);expectNoWrites(api, before);
});

test("p14/a failed parent change is told in view, however long the list", async ({ page, context }) => {
  const many = Array.from({ length: 15 }, (_, index) => ({ id: `90000000-0000-4000-8000-0000000002${String(index).padStart(2, "0")}`, name: `Unit ${String(index + 1).padStart(2, "0")}` }));
  const api = await openEditing(page, context, fixture => { for (const item of many) seedSpecialist(fixture.state, item);(fixture.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, ...many.map(item => item.id)]; });
  await expect(parentChips(page)).toHaveCount(16);
  // The last row is far below the top of the list.
  api.failNth(specialistPatch, 1, 422);
  await removeChip(page, "Unit 15");
  await expect(parentAlert(page)).toContainText("Couldn’t remove Unit 15 as a parent.");
  await expect(parentAlert(page)).toBeInViewport();
  // So is the confirmation of one that works.
  await removeChip(page, "Unit 15");
  await expect(parentStatus(page, "Removed Unit 15 as a parent. Saved.")).toBeInViewport();await expect(undo(page)).toBeInViewport();
  // The picker searches the choices.
  await undo(page).click();await expect(parentStatus(page, "Added Unit 15 as a parent. Saved.")).toBeVisible();
  await removeOne(page, "Unit 07");
  await openPicker(page);
  await parentSearch(page).fill("Unit 07");
  await expect(choices(page)).toHaveText(startsWith(["Unit 07"]));
  await parentSearch(page).fill("no such agent");
  await expect(choices(page)).toHaveCount(0);await expect(picker(page)).toContainText("No matching options.");
});

test("p14/an unconfirmed parent change is still shown after leaving Edit, and a read settles it", async ({ page, context }) => {
  const api = await openEditing(page, context);const since = mark(api);
  api.failAfter({ write: specialistPatch, read: specialistConfig });
  await pick(page, "Billing Specialist");
  await expect(parentAlert(page)).toContainText("It may have been saved.");await closePicker(page);
  await cancelEdit(page).click();await expectAgentReadState(page);
  // Read mode: the last confirmed parents, and the open question with its way out.
  await expectParents(page, ["SDK Coordinator"]);
  await expect(parentAlert(page)).toContainText("It may have been saved.");
  await checkSaved(page).click();
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);await expect(parentAlert(page)).toHaveCount(0);
  await expectCalls(api, specialistPatch, 1, since);
  // A refusal, by contrast, is over when Edit is cancelled: it is not left in read mode with nothing to press.
  await editing(page);
  api.failNth(specialistPatch, 1, 422);
  await pick(page, "Research Specialist");await expect(parentAlert(page)).toContainText("Couldn’t add Research Specialist as a parent.");await closePicker(page);
  await cancelEdit(page).click();await expectAgentReadState(page);
  await expect(parentAlert(page)).toHaveCount(0);
  await expect(relationships(page).getByRole("textbox", { name: "Child agents", exact: true })).toHaveValue("None");
  await expect(checkSaved(page)).toHaveCount(0);
  await editing(page);await expect(parentAlert(page)).toHaveCount(0);
});

test("p14/a parent can be removed from the keyboard without losing focus to the page", async ({ page, context }) => {
  const api = await openEditing(page, context, parents([rootId, billingId]));const since = mark(api);
  await removeByKeyboard(page, "Billing Specialist");
  await expect(parentStatus(page, "Removed Billing Specialist as a parent. Saved.")).toBeVisible();
  await expectCalls(api, specialistPatch, 1, since);
  expect(await page.evaluate(() => document.activeElement !== document.body && document.activeElement !== null)).toBe(true);
});

test("p14/an availability answer from the previous scope is dropped", async ({ page, context }) => {
  const api = await openProduct(page, context, hierarchy);const since = mark(api);
  const held = api.hold(bindingPut, { when: "before" });
  await saveOpposite(page, "SDK Specialist");
  await expectCalls(api, bindingPut, 1, since);await held.held;
  // Change scope while the write is in flight.
  await page.getByRole("button", { name: /^Switch scope\. Current:/ }).filter({ visible: true }).click();
  const picker = page.locator("[data-acorn-popover-content]:visible").filter({ has: page.getByRole("heading", { name: "Switch scope", exact: true }) });
  await picker.getByRole("combobox", { name: "Division", exact: true }).click();await page.getByRole("option", { name: "Support", exact: true }).click();
  await picker.getByRole("button", { name: "Apply context", exact: true }).click();
  await expect(page).toHaveURL(/scopeId=division-support/);await agentsReady(page);
  await expectShown(page, "SDK Specialist", { on: true, setAt: "Tenant", source: "Inherited" });await expect(toggle(page, "SDK Specialist")).toBeEnabled();
  // The old scope's write now completes. Its answer is not applied here, but what it saved is
  // inherited by this scope, so this scope's list is read again and shows it.
  held.release();
  await expectShown(page, "SDK Specialist", { on: false, setAt: "Connected product", source: "Inherited" });await expect(toggle(page, "SDK Specialist")).toBeEnabled();
  await expect(catalog(page).getByRole("alert")).toHaveCount(0);
  await expectCalls(api, bindingPut, 1, since);
  await reloadAndReadBack(page, api, async reloaded => { await agentsReady(reloaded);await expectShown(reloaded, "SDK Specialist", { on: false, setAt: "Connected product", source: "Inherited" }); });
});

test("p14/at phone width an availability failure and its way out stay in view", async ({ page, context }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const api = await openProduct(page, context, twoMore);const since = mark(api);
  api.failNth(bindingPut, 1, 403);
  // The table scrolls sideways at this width (a host limit: its 780px minimum is in agents.css), so the switch is reached by scrolling.
  await toggle(page, "SDK Specialist").scrollIntoViewIfNeeded();await saveOpposite(page, "SDK Specialist");
  const alert = availabilityAlert(page, "SDK Specialist");
  await expect(alert).toContainText("Couldn’t change availability for SDK Specialist.");
  // The message stays at the visible start of the table, whole, with Try again reachable without scrolling back.
  await expect(alert).toBeInViewport({ ratio: 1 });
  const retry = availabilityAction(page, "SDK Specialist", "Try again");
  await expect(retry).toBeInViewport({ ratio: 1 });
  await retry.click();
  await expect(alert).toHaveCount(0);await expect(toggle(page, "SDK Specialist")).toHaveAccessibleName(/availability, Off$/);
  await expectCalls(api, bindingPut, 2, since);
  // Nothing made the page itself scroll sideways.
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("p14/an unconfirmed parent change does not block saving an unrelated Config draft", async ({ page, context }) => {
  const api = await openEditing(page, context);const since = mark(api);
  api.failAfter({ write: specialistPatch, read: specialistConfig, times: 1 });
  await pick(page, "Billing Specialist");
  await expect(parentAlert(page)).toContainText("It may have been saved.");await closePicker(page);
  await descriptionBox(page).fill("Changed description");await expect(status(page, "Unsaved changes")).toBeVisible();
  await saveChanges(page).click();
  await expectSavedAndEditAgain(page);
  // The draft was sent on its own, and the parent write was not repeated.
  expect(callsTo(api,specialistPatch,since)).toHaveLength(1);expect(callsTo(api,`PATCH ${wirePaths.specialist}`,since).map(call=>call.body)).toEqual([{description:"Changed description"}]);
  expect(api.configs[specialistId].description).toBe("Changed description");
  await expect(main(page).getByText(/Couldn’t save changes|Reload this agent/)).toHaveCount(0);
  // That save's confirming read also settled the parent question.
  await expect(parentAlert(page)).toHaveCount(0);await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
});

test("p14/removing the parent a specialist is addressed under, while another stays, is confirmed under the remaining parent", async ({ page, context }) => {
  // Billing Specialist is listed by Core as an agent too, so the specialist can be found under it.
  const prepare = (fixture: Api) => { seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", listed: true });seedSpecialist(fixture.state, { id: researchId, name: "Research Specialist" });(fixture.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, billingId]; };
  const api = await openEditing(page, context, prepare);const since = mark(api);
  const underBilling = `/api/v1/agents/${specialistId}`;
  // Core commits this change and then answers 404, because the path's parent is no longer one.
  await removeOne(page, "SDK Coordinator");
  await expectParents(page, ["Billing Specialist"]);await expect(parentAlert(page)).toHaveCount(0);
  expect(savedParents(api.state, specialistId)).toEqual([billingId]);
  await expectCalls(api, specialistPatch, 1, since);
  // It was confirmed by a read under the remaining parent, and every later request goes there.
  await expectCalls(api, `GET ${underBilling}`, { atLeast: 1 }, since);
  const later = mark(api);
  await addOne(page, "Research Specialist");
  expect(writeSequence(api,later)).toEqual([`PUT /api/v1/agents/${researchId}/sub-agents/${specialistId}`]);sameSet(savedParents(api.state,specialistId),[billingId,researchId]);
  // An unrelated Config save works from the same page.
  await descriptionBox(page).fill("After the move");await saveChanges(page).click();await expectSavedAndRead(page);
  expect(api.configs[specialistId].description).toBe("After the move");
  await readBack(page, api, ["Billing Specialist", "Research Specialist"]);
});

test("p14/a parent set changed elsewhere is shown, not overwritten", async ({ page, context }) => {
  const api = await openEditing(page, context);const since = mark(api);
  // Another admin adds Research Specialist after this page read the parents.
  (api.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, researchId];
  await pick(page, "Billing Specialist");
  await expect(parentAlert(page)).toHaveText(/Parent agents were changed elsewhere since this page read them, so the request to add Billing Specialist as a parent wasn’t sent\. The list above now shows the saved parent agents\. Make your change again if it still applies\./);
  await closePicker(page);
  await expectParents(page, ["SDK Coordinator", "Research Specialist"]);
  expect(callsTo(api, specialistPatch, since)).toHaveLength(0);
  // There is nothing to retry (the set it was composed from is gone), so no Try again is shown.
  await expect(tryAgain(page)).toHaveCount(0);await expect(relationships(page).locator("acorn-inline-alert").getByRole("button")).toHaveCount(0);
  // Made again, the change keeps the other admin's parent.
  await addOne(page, "Billing Specialist");
  sameSet(savedParents(api.state,specialistId), [rootId, researchId, billingId]);
  sameSet(savedParents(api.state, specialistId), [rootId, researchId, billingId]);
});

test("p14/a parent added during the save is preserved and shown before another attempt", async ({ page, context }) => {
  const api = await openEditing(page, context);
  const since = mark(api);
  const finalRead = api.hold(specialistConfig, { nth: 2, when: "before" });
  try {
    await pick(page, "Billing Specialist");
    await finalRead.held;
    api.configs[specialistId].parent_ids = [rootId, researchId];
  } finally {
    finalRead.release();
  }
  await expect(parentAlert(page)).toContainText("Parent agents were changed elsewhere");
  await expectParents(page, ["SDK Coordinator", "Research Specialist"]);
  expectNoWrites(api, since);
  await addOne(page, "Billing Specialist");
  sameSet(savedParents(api.state, specialistId), [rootId, researchId, billingId]);
});

test("p14/native parent references omit unknown identities while a valid assignment remains editable",async({page,context})=>{
 const unknown="90000000-0000-4000-8000-0000000000ff";
 const api=await openEditing(page,context,parents([rootId,unknown]));const since=mark(api);
 await expectParents(page,["SDK Coordinator"]);await expect(relationships(page)).not.toContainText(unknown);
 await addOne(page,"Billing Specialist");await expectParents(page,["SDK Coordinator","Billing Specialist"]);
 expect(writeSequence(api,since)).toEqual([`PUT /api/v1/agents/${billingId}/sub-agents/${specialistId}`]);
 expect(savedParents(api.state,specialistId)).toContain(unknown);
});

test("p14/when the parents cannot be read just before a change, nothing is sent and the page says so", async ({ page, context }) => {
  const api = await openEditing(page, context);const since = mark(api);
  api.failNth(specialistConfig, 1, 503);
  await pick(page, "Billing Specialist");
  await expect(parentAlert(page)).toHaveText(/Couldn’t read this agent’s parent agents, so the request to add Billing Specialist as a parent wasn’t sent\./);
  expect(callsTo(api, specialistPatch, since)).toHaveLength(0);expect(savedParents(api.state, specialistId)).toEqual([rootId]);
  // Until they are read there is nothing to choose; Retry reads them, and then the change can be made.
  await expect(addParent(page)).toBeHidden();await expectParents(page, ["SDK Coordinator"]);
  await parentAlertAction(page, "Retry reading parent agents").click();
  await expect(parentAlert(page)).toHaveCount(0);await expect(addParent(page)).toBeEnabled();
  await addOne(page, "Billing Specialist");
  await expectCalls(api, specialistPatch, 1, since);
});

// ---- Review round 3 --------------------------------------------------------------------------------
/** How far the page's own scroller is scrolled: the nearest scrolling ancestor of the Config page's content. */
const scrollTop = (page: Page) => relationships(page).evaluate(section => {
  const up = (node: HTMLElement): HTMLElement | null => node.assignedSlot ?? node.parentElement ?? ((node.getRootNode() as ShadowRoot).host as HTMLElement | undefined) ?? null;
  let scroller = up(section as HTMLElement);
  while (scroller && !(scroller.scrollHeight > scroller.clientHeight && /auto|scroll/.test(getComputedStyle(scroller).overflowY))) scroller = up(scroller);
  return scroller ? scroller.scrollTop : -1;
});

test("p14/entering Edit leaves the page where it is, also when the parents cannot be read", async ({ browser }) => {
  for (const [width, height] of [[1440, 900], [390, 844]] as const) for (const failing of [false, true]) await inContext(browser, async (page, context) => {
    await page.setViewportSize({ width, height });
    const { api } = await connect(context, page, undefined, twoMore);await openSpecialist(page);
    await expect(relationships(page)).toBeAttached();expect(await scrollTop(page)).toBe(0);
    if (failing) api.failNth(specialistConfig, 1, 503);
    await enterAgentEdit(page);
    // The read made for Edit has finished, one way or the other.
    if (failing) await expect(parentAlert(page)).toContainText("Couldn’t read this agent’s parent agents");else await expect(addParent(page)).toBeAttached();
    await page.waitForTimeout(300);
    // The page did not move: the field the host focused is still in view, and the relationships section did not pull the page down.
    expect(await scrollTop(page), `${width}px, read ${failing ? "failing" : "working"}`).toBe(0);
    await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeInViewport();
  });
});

test("p14/a saved line belongs to the Edit it was made in, and Undo with nothing to undo goes away", async ({ page, context }) => {
  const api = await openEditing(page, context, parents([rootId, billingId]));const since = mark(api);
  await removeOne(page, "Billing Specialist");await expect(undo(page)).toBeVisible();
  // Another admin puts the parent back while this page still shows the line about removing it.
  (api.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, billingId];
  await cancelEdit(page).click();await expectAgentReadState(page);
  await expect(parentStatus(page, "Removed Billing Specialist as a parent. Saved.")).toBeVisible();
  // Entering Edit again reads the parents: the earlier line, and an Undo that would be about another set, are not brought back.
  await editing(page);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
  await expect(parentNote(page)).toHaveCount(0);await expect(undo(page)).toHaveCount(0);
  await expectCalls(api, specialistPatch, 1, since);
  // Within one Edit: a change, and then the same change made back elsewhere. Undo sends nothing, and its stale line is replaced by that news.
  await removeOne(page, "Billing Specialist");
  (api.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, billingId];
  const before = mark(api);
  await undo(page).click();
  await expect(parentAlert(page)).toContainText("Parent agents were changed elsewhere");await expect(undo(page)).toHaveCount(0);
  expect(callsTo(api, specialistPatch, before)).toHaveLength(0);
  await expectParents(page, ["SDK Coordinator", "Billing Specialist"]);
});

test("p14/Undo that would re-add an agent that no longer exists says so and offers no Try again", async ({ page, context }) => {
  const api = await openEditing(page, context, parents([rootId, billingId]));
  await removeOne(page, "Billing Specialist");
  // Billing Specialist is deleted in Core while this page still lists it.
  delete (api.state.configs as Record<string, unknown>)[billingId];api.state.subs.splice(api.state.subs.findIndex(agent => agent.id === billingId), 1);
  const since = mark(api);
  await undo(page).click();
  await expect(parentAlert(page)).toHaveText(/Couldn’t add Billing Specialist as a parent\. Billing Specialist no longer exists\. Nothing was changed\. The list above shows the saved parent agents\./);
  await expect(tryAgain(page)).toHaveCount(0);await expect(relationships(page).locator("acorn-inline-alert").getByRole("button")).toHaveCount(0);
  await expectCalls(api, specialistPatch, 1, since);await expectParents(page, ["SDK Coordinator"]);
  await expect(relationships(page)).not.toContainText(billingId);
});

test("p14/when a failed Remove scrolls its chip away, focus goes to the message's action", async ({ page, context }) => {
  await page.setViewportSize({ width: 900, height: 340 });
  const many = Array.from({ length: 32 }, (_, index) => ({ id: `90000000-0000-4000-8000-0000000002${String(index).padStart(2, "0")}`, name: `Service Operations and Quality Assurance Unit ${String(index + 1).padStart(2, "0")}` }));
  const api = await openEditing(page, context, fixture => { for (const item of many) seedSpecialist(fixture.state, item);(fixture.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, ...many.map(item => item.id)]; });
  await expect(parentChips(page)).toHaveCount(33);
  await removeParent(page, "SDK Coordinator").scrollIntoViewIfNeeded();
  api.failNth(specialistPatch, 1, 422);
  await removeByKeyboard(page, "SDK Coordinator");
  await expect(parentAlert(page)).toContainText("Couldn’t remove SDK Coordinator as a parent.");
  await expect(parentAlert(page)).toBeInViewport();
  await expect(removeParent(page, "SDK Coordinator")).not.toBeInViewport();
  await expect(tryAgain(page)).toBeFocused();await expect(tryAgain(page)).toBeInViewport();
  await page.setViewportSize({ width: 1440, height: 2400 });
  api.failNth(specialistPatch, 1, 422);
  const name = many[1].name;
  await removeByKeyboard(page, name);
  await expect(parentAlert(page)).toContainText(`Couldn’t remove ${name} as a parent.`);
  await expect(removeParent(page, name)).toBeFocused();
});

test("p14/an unconfirmed change that moved the specialist's address does not block a Config save", async ({ page, context }) => {
  const prepare = (fixture: Api) => { seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", listed: true });seedSpecialist(fixture.state, { id: researchId, name: "Research Specialist" });(fixture.configs[specialistId] as unknown as { parent_ids: string[] }).parent_ids = [rootId, billingId]; };
  const api = await openEditing(page, context, prepare);const since = mark(api);
  const underBilling = `/api/v1/agents/${specialistId}`;
  // The change lands (Core commits, answers 404), but the read under the remaining parent fails: unconfirmed.
  api.failNth(`GET ${underBilling}`, 3, 503);
  await removeChip(page, "SDK Coordinator");
  await expect(parentAlert(page)).toContainText("It may have been saved.");
  expect(savedParents(api.state, specialistId)).toEqual([billingId]);
  // Without pressing Check: a Config save is answered 404 at the old address and is tried once at the new one.
  await descriptionBox(page).fill("Saved after the move");await saveChanges(page).click();
  await expectSavedAndEditAgain(page);
  expect(api.configs[specialistId].description).toBe("Saved after the move");
  expect(callsTo(api, call => call.method === "PATCH" && "description" in call.body, since).map(call => call.path)).toEqual([wirePaths.specialist]);
  await expect(main(page).getByText(/Couldn’t save changes/)).toHaveCount(0);
  // That save's read also settled the parent question.
  await expect(parentAlert(page)).toHaveCount(0);await expectParents(page, ["Billing Specialist"]);
});

test("p14/parents cannot be changed while a Config save is in flight, and a change Check finds saved is told to Cancel", async ({ page, context }) => {
  const api = await openEditing(page, context);
  // While Save changes is running the assignment offers nothing and says nothing of its own.
  const held = api.hold(call => call.method === "PATCH" && "description" in call.body, { when: "before" });
  await descriptionBox(page).fill("Held description");await saveChanges(page).click();await held.held;
  await expect(addParent(page)).toBeHidden();await expect(removeParent(page, "SDK Coordinator")).toBeHidden();await expect(parentNote(page)).toHaveCount(0);
  await propose(page, [rootId, billingId]);await page.waitForTimeout(200);
  expect(callsTo(api, call => call.method === "PATCH" && "parent_ids" in call.body)).toHaveLength(0);
  held.release();await expectSavedAndEditAgain(page);await expect(addParent(page)).toBeEnabled();
  // An unconfirmed change that Check then finds saved counts as saved during this Edit: Cancel says so.
  api.failAfter({ write: specialistPatch, read: specialistConfig });
  await pick(page, "Billing Specialist");await expect(parentAlert(page)).toContainText("It may have been saved.");await closePicker(page);
  await checkSaved(page).click();
  await expect(parentStatus(page, "The request to add Billing Specialist as a parent was saved.")).toBeVisible();
  await cancelEdit(page).click();await expectAgentReadState(page);
  await expect(main(page).getByText(keptNote, { exact: true })).toBeVisible();
});

test("p14/Cancel goes back to the top only when its message is about parent agents", async ({ page, context }) => {
  await openEditing(page, context);
  const lowerDown = (target: Page) => main(target).getByRole("heading", { name: "Delete agent", exact: true });
  // A draft only: Cancel from the relationships section leaves the page where it is.
  await descriptionBox(page).fill("Draft");
  await lowerDown(page).scrollIntoViewIfNeeded();expect(await scrollTop(page)).toBeGreaterThan(0);
  await cancelEdit(page).click();await expectAgentReadState(page);
  await expect(main(page).getByText("Changes discarded.", { exact: true })).toBeAttached();
  await page.waitForTimeout(300);expect(await scrollTop(page)).toBeGreaterThan(0);
  // A parent change in the Edit: Cancel's message names it, and the page goes to that message.
  await editing(page);await addOne(page, "Billing Specialist");
  await lowerDown(page).scrollIntoViewIfNeeded();expect(await scrollTop(page)).toBeGreaterThan(0);
  await cancelEdit(page).click();await expectAgentReadState(page);
  await expect(main(page).getByText(keptNote, { exact: true })).toBeInViewport();
  await expect.poll(() => scrollTop(page)).toBe(0);
});

test("p14/the section's own buttons keep keyboard focus in the section", async ({ page, context }) => {
  const api = await openEditing(page, context);
  const inSection = () => relationships(page).evaluate(section => section.contains(document.activeElement) && document.activeElement !== document.body);
  // Undo: its line is replaced by the line about the reversal, whose Undo takes the focus.
  await addOne(page, "Billing Specialist");
  await undo(page).focus();await page.keyboard.press("Enter");
  await expect(parentStatus(page, "Removed Billing Specialist as a parent. Saved.")).toBeVisible();
  await expect(undo(page)).toBeFocused();
  // Try again that fails again: the alert is replaced, and its Try again takes the focus.
  api.failNth(specialistPatch, 2, 422);api.failNth(specialistPatch, 1, 422);
  await pick(page, "Research Specialist");await expect(parentAlert(page)).toContainText("Couldn’t add Research Specialist as a parent.");await closePicker(page);
  await tryAgain(page).focus();await page.keyboard.press("Enter");
  await expect(parentAlert(page)).toContainText("(attempt 2)");
  await expect(tryAgain(page)).toBeFocused();
  // Try again that works: focus goes to the saved line's Undo.
  await page.keyboard.press("Enter");
  await expect(parentStatus(page, "Added Research Specialist as a parent. Saved.")).toBeVisible();
  await expect(undo(page)).toBeFocused();
  // Check saved parent agents: when it settles, focus is on a control of the section, not on the page.
  api.failAfter({ write: specialistPatch, read: specialistConfig });
  await removeChip(page, "Research Specialist");await expect(parentAlert(page)).toContainText("It may have been saved.");
  await checkSaved(page).focus();await page.keyboard.press("Enter");
  await expect(parentStatus(page, "The request to remove Research Specialist as a parent was saved.")).toBeVisible();
  await expect.poll(inSection).toBe(true);
  // Retry reading parent agents, after a read that failed just before a change.
  api.failNth(specialistConfig, 1, 503);
  await pick(page, "Billing Specialist");await expect(parentAlert(page)).toContainText("wasn’t sent");
  await parentAlertAction(page, "Retry reading parent agents").focus();await page.keyboard.press("Enter");
  await expect(parentAlert(page)).toHaveCount(0);await expect(addParent(page)).toBeEnabled();
  await expect.poll(inSection).toBe(true);
});

// ---- Fix C: follow-ups from the final walkthrough and the reviews of PR #32, #38 and #43 ----------

/** Console diagnostics that must stay empty: Acorn's and Vue's. */
function diagnostics(page: Page) {
  const found: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && (message.text().includes("acorn-") || message.text().includes("[Vue warn]"))) found.push(message.text()); });
  return found;
}
const looseId = "90000000-0000-4000-8000-000000000024";
/** A legacy root-only catalog entry, retained to exercise the app's fallback attachment path. */
const loose = (api: Api) => {
  api.roots.push({ id: looseId, name: "loose-agent", display_name: "Loose Agent", description: "No parent", metadata: {}, is_system: false });
  api.configs[looseId] = { ...api.configs[rootId], name: "loose-agent" };
  api.state.prompts.set(looseId, structuredClone(api.state.prompts.get(rootId)!));
};
async function openLoose(page: Page, context: BrowserContext, prepare: (api: Api) => void = () => {}) {
  const { api } = await connect(context, page, undefined, fixture => { loose(fixture);prepare(fixture); });
  await agentsReady(page);await page.getByRole("link", { name: "Loose Agent", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("Loose Agent");
  await expect(relationships(page)).toBeVisible();
  return api;
}

test("p14/an agent with no parent can be given one from its page, and is saved to at its new address from then on", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const attach = `PUT /api/v1/agents/${rootId}/sub-agents/${looseId}`;
  const api = await openLoose(page, context, twoMore);
  await expectParents(page, []);
  await editing(page);
  await expectParents(page, []);
  // A refusal says so, and Try again is a request that can succeed (it used to be refused before anything was sent).
  let since = mark(api);api.failNth(attach, 1, 403);
  await pick(page, "SDK Coordinator");
  await expect(parentAlert(page)).toContainText("Couldn’t add SDK Coordinator as a parent.");await expect(parentAlert(page)).toContainText("Nothing was changed.");
  await closePicker(page);
  expect(writeSequence(api, since)).toEqual([attach]);expect(savedParents(api.state, looseId)).toEqual([]);
  await tryAgain(page).click();
  await expect(parentStatus(page, "Added SDK Coordinator as a parent. Saved.")).toBeVisible();await expect(parentAlert(page)).toHaveCount(0);
  await expectParents(page, ["SDK Coordinator"]);
  // SDK 2.2.23 `agents.subagents.update(parent, id, { parent_ids })`: under the new parent, with only the parent set.
  expect(writeSequence(api, since)).toEqual([attach, attach]);
  expect(writes(api, since)[1].body).toEqual({});
  expect(savedParents(api.state, looseId)).toEqual([rootId]);
  // A second parent, and a Config save, go to the address it has now.
  since = mark(api);
  await addOne(page, "Billing Specialist");
  await descriptionBox(page).fill("Has parents now");
  await saveChanges(page).click();await expectSavedAndRead(page);
  expect(writeSequence(api, since)).toEqual([`PUT /api/v1/agents/${billingId}/sub-agents/${looseId}`,`PATCH /api/v1/agents/${looseId}`]);
  sameSet(savedParents(api.state,looseId), [rootId, billingId]);expect(writes(api, since)[1].body).toEqual({ description: "Has parents now" });
  // Cancel said nothing was lost; a reload reads both parents back, and the main agent lists it as a child.
  await readBack(page, api, ["SDK Coordinator", "Billing Specialist"]);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(childChips(page).filter({ hasText: /^Loose Agent$/ })).toBeVisible();
  expect(warnings).toEqual([]);
});

test("p14/a first parent whose confirming read fails is checked at the address it may have moved to, and nothing is sent twice", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const attach = `PUT /api/v1/agents/${rootId}/sub-agents/${looseId}`;
  const api = await openLoose(page, context);
  await editing(page);
  const since = mark(api);api.failAfter({ write: attach, read: `GET /api/v1/agents/${looseId}`, status: 503 });
  await pick(page, "SDK Coordinator");
  await expect(parentAlert(page)).toContainText("was sent but couldn’t be confirmed. It may have been saved.");
  await closePicker(page);
  await checkSaved(page).click();
  await expect(parentStatus(page, "The request to add SDK Coordinator as a parent was saved.")).toBeVisible();
  await expectParents(page, ["SDK Coordinator"]);
  expect(writeSequence(api, since)).toEqual([attach]);
  expect(warnings).toEqual([]);
});

test("p14/a system agent's availability is shown as a value without a management note on a manager's list", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const api = await openProduct(page, context, fixture => { seedSpecialist(fixture.state, { id: systemId, name: "System Helper", system: true });seedAvailability(fixture.state, systemId, productRef, false); });
  await expect(toggle(page, "System Helper")).toHaveCount(0);
  await expect(row(page, "System Helper").getByRole("switch")).toHaveCount(0);
  await expect(availableCell(page, "System Helper").getByText("Off",{exact:true})).toBeVisible();
  await expect(availableCell(page, "System Helper").locator("[data-availability-reason]")).toHaveCount(0);
  // An agent that can be switched has its switch and no such line.
  await expect(toggle(page, "SDK Specialist")).toBeEnabled();await expect(availableCell(page, "SDK Specialist").locator("[data-availability-reason]")).toHaveCount(0);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("p14/an agent found to no longer exist stays in the picker as unavailable, with the reason", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const api = await openEditing(page, context);
  // Billing Specialist is deleted in Core while this page still lists it.
  delete (api.state.configs as Record<string, unknown>)[billingId];api.state.subs.splice(api.state.subs.findIndex(agent => agent.id === billingId), 1);
  const since = mark(api);
  await pick(page, "Billing Specialist");
  await expect(parentAlert(page)).toContainText("Billing Specialist no longer exists.");
  // The picker does not stay open over the refusal.
  await expect(picker(page)).toBeHidden();
  // It cannot be chosen again: the option is unavailable and says why. Another agent can still be chosen.
  await openPicker(page);
  await expect(choice(page, "Billing Specialist")).toHaveAttribute("aria-disabled", "true");
  await expect(choice(page, "Billing Specialist")).toContainText("No longer exists");
  await expect(choice(page, "Research Specialist")).not.toHaveAttribute("aria-disabled", "true");
  await choice(page, "Billing Specialist").click({ force: true });await page.waitForTimeout(200);
  await closePicker(page);
  await expectCalls(api, specialistPatch, 1, since);
  expect(warnings).toEqual([]);
});

// ---- PR #45 review round 1 ---------------------------------------------------------------------

test("p14/a first parent Core applied but answered 503 is found by the check, with no second write", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const attach = `/api/v1/agents/${rootId}/sub-agents/${looseId}`;
  const { api } = await connect(context, page, undefined, loose);
  // The PATCH is applied by Core and its answer is lost.
  await context.route(`**/api/agentflow${attach}`, async route => {
    const request = route.request();
    if (request.method() !== "PUT") return route.fallback();
    await api.fetcher(request.url(), { method: "PUT", headers: request.headers(), body: request.postData() });
    await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "Service unavailable" }) });
  });
  await agentsReady(page);
  await page.getByRole("link", { name: "Loose Agent", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("Loose Agent");
  await editing(page);
  await pick(page, "SDK Coordinator");
  await expect(parentAlert(page)).toContainText("was sent but couldn’t be confirmed. It may have been saved.");
  await closePicker(page);
  await context.unroute(`**/api/agentflow${attach}`);
  // Nothing can be sent again before the check: the assignment is read-only meanwhile.
  await expect(addParent(page)).toHaveCount(0);await expect(tryAgain(page)).toHaveCount(0);
  await checkSaved(page).click();
  await expect(parentStatus(page, "The request to add SDK Coordinator as a parent was saved.")).toBeVisible();
  await expectParents(page, ["SDK Coordinator"]);
  expect(writeSequence(api).filter(write => write.includes(looseId))).toEqual([`PUT ${attach}`]);
  expect(warnings).toEqual([]);
});

test("p14/a first parent sent and not applied is told as not saved by the check, and can be added then", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const attach = `PUT /api/v1/agents/${rootId}/sub-agents/${looseId}`;
  const api = await openLoose(page, context);
  await editing(page);
  const since = mark(api);api.failNth(attach, 1, 503);
  await pick(page, "SDK Coordinator");
  await expect(parentAlert(page)).toContainText("was sent but couldn’t be confirmed. It may have been saved.");
  await closePicker(page);
  await checkSaved(page).click();
  await expect(parentAlert(page)).toContainText("The request to add SDK Coordinator as a parent wasn’t saved.");
  await expectParents(page, []);
  expect(writeSequence(api, since)).toEqual([attach]);
  await addOne(page, "SDK Coordinator");
  await expectParents(page, ["SDK Coordinator"]);
  expect(writeSequence(api, since)).toEqual([attach, attach]);
  expect(warnings).toEqual([]);
});

test("p14/a refusal that cannot succeed on a second try has no Try again, and says what to do instead", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const api = await openEditing(page, context);
  // A loop: the agent stays in the picker as unavailable, and the refusal has no Try again either.
  (api.configs[billingId] as unknown as { parent_ids: string[] }).parent_ids = [specialistId];
  await pick(page, "Billing Specialist");
  await expect(parentAlert(page)).toContainText("would create a loop");
  // The picker does not stay open over a refusal, whether or not the refusal has an action.
  await expect(picker(page)).toBeHidden();
  await expect(tryAgain(page)).toHaveCount(0);
  expect(await relationships(page).evaluate(section => section.contains(document.activeElement) && document.activeElement !== document.body), "focus stays in the section").toBe(true);
  // A refusal that might pass next time keeps its Try again.
  api.failNth(specialistPatch, 1, 409);
  await pick(page, "Research Specialist");
  await expect(parentAlert(page)).toContainText("Couldn’t add Research Specialist as a parent.");
  await expect(picker(page)).toBeHidden();
  await expect(tryAgain(page)).toBeFocused();
  expect(warnings).toEqual([]);
});

// ---- PR #45 review round 2 ---------------------------------------------------------------------

test("p14/reopening after a lost parent response confirms by stable ID without replay", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const attach = `/api/v1/agents/${rootId}/sub-agents/${looseId}`;
  const { api } = await connect(context, page, undefined, loose);
  // The PATCH is applied by Core and its answer is lost.
  await context.route(`**/api/agentflow${attach}`, async route => {
    const request = route.request();
    if (request.method() !== "PUT") return route.fallback();
    await api.fetcher(request.url(), { method: "PUT", headers: request.headers(), body: request.postData() });
    await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "Service unavailable" }) });
  });
  await agentsReady(page);
  await page.getByRole("link", { name: "Loose Agent", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("Loose Agent");
  await editing(page);
  await pick(page, "SDK Coordinator");
  await expect(parentAlert(page)).toContainText("was sent but couldn’t be confirmed. It may have been saved.");
  await closePicker(page);
  await context.unroute(`**/api/agentflow${attach}`);
  // The user leaves without checking, and comes back to the agent from the list.
  await cancelEdit(page).click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await agentsReady(page);
  await page.getByRole("link", { name: "Loose Agent", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("Loose Agent");
  // The page loads: Core answers an agent's prompt and tools by its own ID whether or not it has a parent now.
  await expect(relationships(page)).toBeVisible();
  await expect(main(page).getByText("Couldn’t load agent details.", { exact: false })).toHaveCount(0);
  await expectAgentReadState(page);
  await expect(parentAlert(page)).toHaveCount(0);
  await expectParents(page, ["SDK Coordinator"]);
  // It was sent once.
  expect(writeSequence(api).filter(write => write.includes(looseId))).toEqual([`PUT ${attach}`]);
  expect(warnings).toEqual([]);
});
