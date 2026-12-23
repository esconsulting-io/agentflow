import { availabilityButton, changeAvailability, expectAvailability } from '../availability-actions';
import type { Browser, BrowserContext, Page } from "@playwright/test";
import { acornWarnings, agentsReady, callsTo, connect, expect, expectBody, expectCalls, expectNoWrites, mark, productId, rootId, specialistId, test, writeSequence } from "./helpers";
import type { SdkApiFixture, WireCall } from "./helpers";
import { creationIds, modelInfo, seedCreationCatalogs, setCreationModels } from "../../fixtures/sdk/create";
import { config as savedConfig, subRow } from "../../fixtures/sdk/state";
import { hierarchy } from "../../fixtures/sdk-scope-directory";

// P07 · Create, scope setup and recovery — 9 behaviors, listed in docs/workflows/scenes/p07.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// Local, not connected verification.
//
// The create sequence under test, in order:
//   1. POST /agent/{parent}/subagents          the one create; its ID is kept
//   2. PUT  /admin/scopes/resource-bindings    at a scope below a product: stop the product passing the agent down
//   3. PUT  /admin/scopes/resource-bindings    at any scope: make the agent available at the selected scope, and owned by it
// Tenant scope has no step 2 or 3. A retry after step 1 never sends step 1 again.

type Api = SdkApiFixture;
const specialists = () => `/api/v1/agents`;
const createCall = `POST ${specialists()}`;
const bindingPut = "PUT /api/v1/admin/scopes/resource-bindings";
const effectiveRead = /effective-config/;
/** The first agent a synthetic create returns (state.nextId). */
const createdId = "90000000-0000-4000-8000-000000000101";
const validName = "Weekly planner", validDescription = "Plans the week from open requests.";
const tenantQuery = "provider=standalone&scopeType=tenant";
const productQuery = `provider=standalone&scopeType=product&scopeId=${productId}`;
const divisionQuery = "provider=standalone&scopeType=division&scopeId=division-support";
const division = { scope_type: "division", scope_id: "division-support" }, product = { scope_type: "product", scope_id: productId };

// ---- Landmarks ---------------------------------------------------------------------------------
const creationDialog = (page: Page) => page.getByRole("dialog", { name: "New agent", exact: true });
const newAgent = (page: Page) => page.getByRole("button", { name: "New agent", exact: true });
const createAgent = (page: Page) => creationDialog(page).getByRole("button", { name: "Create agent", exact: true });
const closeCreation = (page: Page) => creationDialog(page).getByRole("button", { name: "Close dialog", exact: true });
const heading = (page: Page) => page.locator("#agents-page-heading");
const nameField = (page: Page) => creationDialog(page).getByRole("textbox", { name: "Name", exact: true });
const descriptionField = (page: Page) => creationDialog(page).getByRole("textbox", { name: "Description", exact: true });
const main = (page: Page) => page.getByRole("main");
const alertWith = (page: Page, text: string) => creationDialog(page).getByRole("alert").filter({ hasText: text });
const backToAgents = (page: Page) => page.getByRole("link", { name: "Back to agents", exact: true });
const agentLink = (page: Page, name = validName) => page.getByRole("link", { name, exact: true });
const available = (page: Page, name = validName) => availabilityButton(page,name);
const listRow = (page: Page, name = validName) => page.getByRole("table", { name: "Agents", exact: true }).getByRole("row").filter({ has: agentLink(page, name) });
/** P07's notices. */
const setupFailed = (page: Page) => alertWith(page, `${validName} was created, but its scope setup isn’t finished.`);
/** Why the last step stopped. A status, so a retry changes it without the alert being read again. */
const setupStatus = (page: Page) => creationDialog(page).locator("#p07-setup-status");
const setupSteps = (page: Page) => creationDialog(page).getByRole("list", { name: "Scope setup steps", exact: true });
const stepItem = (page: Page, label: string) => setupSteps(page).getByRole("listitem").filter({ hasText: label });
const retrySetup = (page: Page) => creationDialog(page).getByRole("button", { name: "Retry scope setup", exact: true });
const progress = (page: Page, text: string) => creationDialog(page).getByRole("status").filter({ hasText: text });
const creating = (page: Page) => progress(page, "Creating the agent…");
const finishing = (page: Page) => progress(page, "Agent created. Finishing scope setup…");
/** Leaving with setup unfinished: the setup is kept, and the dialog says where it can still be finished and what ends that. */
const leaveDialog = (page: Page) => page.getByRole("dialog", { name: "Leave before scope setup is finished?", exact: true });
/** Giving up is named differently from leaving, and is confirmed with its consequence. */
const abandonSetup = (page: Page) => creationDialog(page).getByRole("button", { name: "Abandon scope setup", exact: true });
const abandonDialog = (page: Page) => page.getByRole("alertdialog", { name: "Abandon scope setup?", exact: true });
const listNotice = (page: Page) => main(page).locator("acorn-inline-alert").filter({ hasText: `${validName} was created, but its scope setup isn’t finished.` });
const finishSetup = (page: Page) => main(page).getByRole("button", { name: "Finish scope setup", exact: true });
/** P07 adds nothing to the agents list: no notice, no sentence. */
async function expectListQuiet(page: Page) {
  await onList(page);await agentsReady(page);
  await expect(main(page).locator("acorn-inline-alert")).toHaveCount(0);
  await expect(main(page).getByText(/scope setup/i)).toHaveCount(0);
  await expect(finishSetup(page)).toHaveCount(0);
}
const announced = (page: Page, text: string) => page.getByRole("status").filter({ hasText: text });
/** Three sentences: the fact, what holds while the step is missing, the choice. */
const leaveText = (summary: string) => `${validName} was created, but its scope setup isn’t finished. ${summary} Stay to retry, or leave and finish it from the Agents list before you change workspace or reload.`;
const unavailableForNow = `Until it is, ${validName} is unavailable at Support.`;
/** The Acorn button around a native button, for its variant. */
const variantOf = (page: Page, name: string) => page.locator("acorn-button").filter({ has: page.getByRole("button", { name, exact: true }) });
/** Core no longer has the agent (deleted from elsewhere while its setup was pending). */
function removeAgent(api: Api, id = createdId) {
  api.state.subs.splice(api.state.subs.findIndex(agent => agent.id === id), 1);
  delete api.state.configs[id];api.state.parents.delete(id);
}
const gone = `${validName} no longer exists, so its scope setup was dropped.`;
/** What an agent is left as when a step is missing (lib/agents/create.ts unfinishedSetupEffect). */
const leftOpen = (here: string) => `${validName} stays available to the whole tenant, not only ${here}. It isn’t recorded as created at ${here}, so it can’t be edited from ${here}. Nothing else in this app can finish that later.`;
const leftUnavailable = `${validName} is recorded as created at Support and can be edited there, but it stays unavailable across Connected product, including Support. Its Available switch on the Agents list can make it available at Support.`;
const refusedStep = "AgentFlow refused the step. Synthetic failure. Retrying sends it again unchanged.";
const notPermitted = "You don’t have permission to change scope settings here. Retrying won’t work until your access changes.";
const noAnswer = "AgentFlow didn’t answer, so it isn’t known whether the step was saved. Retrying checks first.";
const onCreatePage = (page: Page) => expect(creationDialog(page)).toBeVisible();
const onList = (page: Page) => expect(page).toHaveURL(/\/configuration\/agents(\?|$)/);
const onDetail = (page: Page, id = createdId) => expect(page).toHaveURL(new RegExp(`/configuration/agents/${id}/config(\\?|$)`));

/** A second, independent browser session for another case of the same row. */
async function another(browser: Browser, viewport?: { width: number; height: number }) { const context = await browser.newContext({ baseURL: test.info().project.use.baseURL, ...(viewport ? { viewport } : {}) });return { context, page: await context.newPage() }; }
async function openCreation(page: Page, context: BrowserContext, query = divisionQuery, prepare?: (api: Api) => void) {
  const { api } = await connect(context, page, query, fixture => { hierarchy(fixture);seedCreationCatalogs(fixture.state);prepare?.(fixture); });
  await agentsReady(page);
  await expect(newAgent(page)).toBeEnabled();
  // No creation session: the list has nothing of P07's.
  await expectListQuiet(page);
  await newAgent(page).click();
  await onCreatePage(page);

  return api;
}
async function fillIdentity(page: Page, name = validName, description = validDescription) { await nameField(page).fill(name);await descriptionField(page).fill(description); }
const creates = (api: Api, since = 0) => api.calls.slice(since).filter(call => call.method === "POST" && /^\/api\/v1\/agents$/.test(call.path));
const bindings = (api: Api, since = 0) => callsTo(api, bindingPut, since);
const scopeOf = (call: WireCall) => ({ type: call.headers.get("x-agentflow-scope-type"), id: call.headers.get("x-agentflow-scope-id") });
/** The two scope-setup requests for an agent created at the Support division, as Core must receive them. */
const suppressProduct = (id = createdId) => ({ provider_id: "standalone", ...product, resource_type: "sub_agent", resource_id: id, binding_action: "remove", binding_document: { enabled: false, scoped_creation_scope_type: "division", scoped_creation_scope_id: "division-support" } });
const enableScope = (scope: { scope_type: string; scope_id: string }, id = createdId) => ({ provider_id: "standalone", ...scope, resource_type: "sub_agent", resource_id: id, binding_action: "add", binding_document: { enabled: true, scoped_creation: true, scoped_creation_scope_type: scope.scope_type, scoped_creation_scope_id: scope.scope_id } });
const savedBindings = (api: Api, id = createdId) => (api.state.effective.resource_bindings as { resource_id: string; scope_id: string; binding_action: string; binding_document: Record<string, unknown> }[]).filter(item => item.resource_id === id).map(item => ({ scope: item.scope_id, action: item.binding_action, enabled: item.binding_document.enabled }));
/** Core applied the request, then its answer was lost. */
function applyThenLose(api: Api, match: (call: WireCall) => boolean, apply: (call: WireCall) => void, status = 503) {
  let done = false;
  api.setBeforeRequest(async call => { if (done || !match(call)) return;done = true;apply(call);api.failNth(candidate => candidate === call, 1, status); });
}
const isCreate = (call: WireCall) => call.method === "POST" && call.path === specialists();
const isBinding = (action: "add" | "remove") => (call: WireCall) => call.method === "PUT" && call.path.endsWith("/resource-bindings") && call.body.binding_action === action;
function saveBinding(api: Api, call: WireCall) {
  const body = call.body;
  api.state.effective.resource_bindings.push({ id: `binding-${String(body.scope_id)}-${String(body.resource_id)}`, provider: body.provider_id, scope_type: body.scope_type, scope_id: body.scope_id, resource_type: body.resource_type, resource_id: body.resource_id, binding_action: body.binding_action, binding_document: body.binding_document ?? {}, inheritance_policy: "inherit", included_external_scope_ids: [], excluded_external_scope_ids: [], created_at: null, updated_at: null });
}
function saveAgent(api: Api, id = createdId, name = validName) {
  api.state.subs.push({ ...subRow(), id, name, label: null as never, display_name: name, description: validDescription, created_at: new Date().toISOString() });
  api.state.parents.set(id, rootId);api.state.configs[id] = { ...savedConfig(name, true), description: validDescription } as never;
}
/** Reload (the page may ask before unloading unfinished work) and wait for the agents list. */
async function reloadList(page: Page, query: string) {
  page.once("dialog", dialog => { void dialog.accept().catch(() => {}); });
  await page.goto(`/configuration/agents?${query}`);
  await agentsReady(page);
}
/** The failed-setup notice is where the user is looking, with its action focused, and says what exists. */
async function expectSetupFailed(page: Page, remaining: string[], done: string[] = []) {
  await expect(setupFailed(page)).toBeVisible();
  await expect(retrySetup(page)).toBeFocused();await expect(retrySetup(page)).toBeInViewport();
  // One sentence in the alert; the steps and the reason are beside it and described by the focused action.
  await expect(setupFailed(page)).toHaveText(`${validName} was created, but its scope setup isn’t finished.`);
  await expect(retrySetup(page)).toHaveAttribute("aria-describedby", "p07-setup-status p07-setup-steps");
  await expect(setupSteps(page).getByRole("listitem")).toHaveCount(remaining.length + done.length);
  for (const step of remaining) await expect(stepItem(page, step)).toHaveText(`Not done: ${step}`);
  for (const step of done) await expect(stepItem(page, step)).toHaveText(`Done: ${step}`);
  await expect(creationDialog(page)).not.toContainText(createdId);
  await expect(abandonSetup(page)).toBeEnabled();
  await expect(variantOf(page, "Abandon scope setup")).toHaveAttribute("data-acorn-button-variant", "ghost");
  // The agent exists, so its draft can no longer change and Create is not offered again.
  await onCreatePage(page);
  await expect(createAgent(page)).toHaveCount(0);
}
const stopInheriting = "Make it unavailable across Connected product", makeAvailable = "Make it available at Support";

// ---- P07.A · Create once, pending controls, rejection and retry ----------------------------------

test("New agent dialog resumes scope setup and opens the saved agent settings", async ({ page, context }) => {
  const { api } = await connect(context, page, divisionQuery, fixture => {
    hierarchy(fixture);
    seedCreationCatalogs(fixture.state);
    fixture.failNth(bindingPut, 1, 400);
  });
  await agentsReady(page);
  await newAgent(page).click();
  const dialog = page.getByRole("dialog", { name: "New agent", exact: true });
  await fillIdentity(page);
  await createAgent(page).click();
  await expect(dialog.getByText(`${validName} was created, but its scope setup isn’t finished.`)).toBeVisible();
  await expect(creates(api)).toHaveLength(1);
  await dialog.getByRole("button", { name: "Abandon scope setup", exact: true }).click();
  const confirmation = abandonDialog(page);
  await expect(confirmation).toBeVisible();
  await confirmation.getByRole("button", { name: "Keep setup", exact: true }).click();
  await expect(confirmation).toBeHidden();
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(dialog).toBeHidden();
  await onList(page);
  await expect(agentLink(page)).toBeVisible();
  await finishSetup(page).click();
  await expect(dialog).toBeVisible();
  await expect(nameField(page)).toHaveValue(validName);
  await dialog.getByRole("button", { name: "Retry scope setup", exact: true }).click();
  await onDetail(page);
  await expect(heading(page)).toHaveText(validName);
  await expect(dialog).toBeHidden();
  expect(creates(api)).toHaveLength(1);
});

test("sdk/config.subagent.create", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  const api = await openCreation(page, context, divisionQuery, fixture => setCreationModels(fixture.state, [modelInfo("model-ready", { name: "Ready model" }), modelInfo("model-second", { name: "Second model" })]));
  // A fresh, untouched draft: the list is as it was.
  await closeCreation(page).click();
  await expectListQuiet(page);
  await newAgent(page).click();
  await onCreatePage(page);
  await fillIdentity(page, `  ${validName}  `, `  ${validDescription} `);
  expectNoWrites(api);
  const since = mark(api);
  await createAgent(page).click();
  await onDetail(page);
  // One create, then the two scope writes, in that order and nothing else.
  expect(writeSequence(api, since)).toEqual([createCall, bindingPut, bindingPut]);
  const body = creates(api)[0].body;
  for (const key of ["artifact_type_ids", "skill_ids", "tool_ids", "prompt_block_ids"]) expect(body).not.toHaveProperty(key);
  expect(body).toMatchObject({ name: validName, description: validDescription, llm_config: { model: "model-ready" }, knowledge_base_ids: [], guardrail_ids: [creationIds.piiGuardrail] });
  expect([...(body.parent_ids as string[])].sort()).toEqual([rootId]);
  expect(bindings(api).map(call => call.body)).toMatchObject([suppressProduct(), enableScope(division)]);
  // The ID the create returned is the one both scope writes carry, and the one the detail opens.
  await expect(heading(page)).toHaveText(validName);
  // One sentence says it worked, on the page and once to assistive technology.
  await expect(main(page).getByText("Agent created. It’s available at Support.", { exact: true })).toBeVisible();
  await expect(announced(page, "Agent created. It’s available at Support.")).toHaveCount(1);
  // After a completed create the list shows the new agent's row and nothing else of P07's.
  await backToAgents(page).click();
  await expectListQuiet(page);
  await expectAvailability(available(page), true);await expect(listRow(page)).toContainText(/^.*This (product|division|team|account)/);
  expect(savedBindings(api)).toEqual([{ scope: productId, action: "remove", enabled: false }, { scope: "division-support", action: "add", enabled: true }]);
  // After a reload the agent is available at, and belongs to, the scope it was created at.
  await reloadList(page, divisionQuery);
  await expectAvailability(available(page), true);
  await expect(listRow(page)).toContainText(/^.*This (product|division|team|account)/);
  expect(creates(api)).toHaveLength(1);

  const { context: second, page: atProduct } = await another(browser);
  const productApi = await openCreation(atProduct, second, productQuery);
  await fillIdentity(atProduct);
  const productSince = mark(productApi);
  await createAgent(atProduct).click();
  await onDetail(atProduct);
  expect(writeSequence(productApi, productSince)).toEqual([createCall, bindingPut]);
  expect(creates(productApi)[0].body).toMatchObject({ name: validName, parent_ids: [rootId], llm_config: { model: "model-ready" }, guardrail_ids: [creationIds.piiGuardrail] });
  expect(bindings(productApi).map(call => call.body)).toMatchObject([enableScope(product)]);
  await reloadList(atProduct, productQuery);
  await expectAvailability(available(atProduct), true);await expect(listRow(atProduct)).toContainText(/^.*This (product|division|team|account)/);

  const { context: third, page: atTenant } = await another(browser);
  const tenantApi = await openCreation(atTenant, third, tenantQuery, fixture => { fixture.state.roots.push({ id: specialistId, name: "specialist-internal", display_name: "SDK Specialist", description: "Specialist description", capabilities: { reflection: false }, metadata: {}, is_system: false } as typeof fixture.state.roots[number]); });
  await fillIdentity(atTenant);
  const tenantSince = mark(tenantApi);
  await createAgent(atTenant).click();
  await onDetail(atTenant);
  expect(writeSequence(tenantApi, tenantSince)).toEqual([`POST ${specialists()}`]);
  expect(creates(tenantApi)[0].body).toMatchObject({ name: validName, parent_ids: [rootId], guardrail_ids: [creationIds.piiGuardrail] });
  await expect(main(atTenant).getByText("Agent created.", { exact: true })).toBeVisible();
  expect(tenantApi.state.configs[createdId].parent_ids).toEqual([rootId]);
  await reloadList(atTenant, tenantQuery);
  await expect(agentLink(atTenant)).toBeVisible();
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.create.busy", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  let heldCreate!: ReturnType<Api["hold"]>, heldBinding!: ReturnType<Api["hold"]>;
  const api = await openCreation(page, context, divisionQuery, fixture => { heldCreate = fixture.hold(createCall);heldBinding = fixture.hold(bindingPut); });
  await closeCreation(page).click();
  await agentLink(page, "SDK Specialist").click();
  await onDetail(page, specialistId);
  await backToAgents(page).click();
  await newAgent(page).click();
  await fillIdentity(page);
  const since = mark(api);
  // Pressed twice, then Enter held: one create.
  await createAgent(page).dblclick();
  await heldCreate.held;
  await page.keyboard.press("Enter");await page.keyboard.press("Enter");
  await expect(creating(page)).toBeVisible();await expect(creating(page)).toBeInViewport();
  await expect(createAgent(page)).toBeDisabled();await expect(closeCreation(page)).toBeDisabled();
  await expect(nameField(page)).toBeDisabled();await expect(descriptionField(page)).toBeDisabled();
  await page.goBack();
  await onCreatePage(page);
  await expect(nameField(page)).toHaveValue(validName);
  expect(creates(api, since)).toHaveLength(1);expect(bindings(api, since)).toHaveLength(0);
  heldCreate.release();
  // The agent now exists and scope setup is running: still busy, still guarded, and it says so.
  await heldBinding.held;
  await expect(finishing(page)).toBeVisible();await expect(finishing(page)).toBeInViewport();await expect(creating(page)).toHaveCount(0);
  await expect(createAgent(page)).toHaveCount(0);await expect(closeCreation(page)).toBeDisabled();await expect(nameField(page)).toBeDisabled();
  await page.keyboard.press("Escape");
  await onCreatePage(page);
  heldBinding.release();
  await onDetail(page);
  expect(writeSequence(api, since)).toEqual([createCall, bindingPut, bindingPut]);
  await reloadList(page, divisionQuery);
  await expectAvailability(available(page), true);
  expect(creates(api)).toHaveLength(1);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.create.retry", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  // Refused at a scope: nothing exists, no scope write is sent, and the same draft goes again.
  const api = await openCreation(page, context, divisionQuery, fixture => fixture.failures.set(createCall, 409));
  await fillIdentity(page);
  const since = mark(api);
  await createAgent(page).click();
  const refused = alertWith(page, "The agent wasn’t created.");
  await expect(refused).toHaveText("The agent wasn’t created. Synthetic failure. Your entries are still available.");
  await expect(refused).toBeInViewport();
  await onCreatePage(page);
  await expect(refused).toBeVisible();
  expect(writeSequence(api, since)).toEqual([createCall]);
  await expect(nameField(page)).toHaveValue(validName);await expect(descriptionField(page)).toHaveValue(validDescription);
  await expect(nameField(page)).toBeEnabled();await expect(createAgent(page)).toBeEnabled();
  await expect(setupFailed(page)).toHaveCount(0);
  api.failures.delete(createCall);
  await createAgent(page).click();
  await onDetail(page);
  expect(writeSequence(api, since)).toEqual([createCall, createCall, bindingPut, bindingPut]);
  const [first, second] = creates(api, since);
  expect(second.body).toEqual(first.body);expect(second.body).toMatchObject({ name: validName, description: validDescription });
  await expect(heading(page)).toHaveText(validName);
  await expect(refused).toHaveCount(0);
  await reloadList(page, divisionQuery);
  await expectAvailability(available(page), true);await expect(listRow(page)).toContainText(/^.*This (product|division|team|account)/);

  // Core's refusal of a parent set is a rejection like any other (422, with a list as its detail).
  const { context: other, page: tenant } = await another(browser);
  const tenantApi = await openCreation(tenant, other, tenantQuery);
  let refusedOnce = false;
  await tenant.route("**/api/v1/agents", route => {
    if (refusedOnce || route.request().method() !== "POST") return route.fallback();
    refusedOnce = true;
    return route.fulfill({ status: 422, json: { detail: [{ type: "value_error", loc: ["body", "parent_ids"], msg: "Value error, parent_ids must contain at least one agent", input: [], ctx: { error: {} } }, { type: "missing", loc: ["body", "name"], msg: "Field required", input: null }] } });
  });
  await fillIdentity(tenant);
  await createAgent(tenant).click();
  // Each entry of the list is a sentence; no JSON reaches the page.
  await expect(alertWith(tenant, "The agent wasn’t created.")).toHaveText("The agent wasn’t created. Parent_ids must contain at least one agent. Field required. Your entries are still available.");
  // The refusal was about the draft as sent: changing the draft takes the notice away.
  await descriptionField(tenant).fill(`${validDescription} Updated.`);
  await expect(alertWith(tenant, "The agent wasn’t created.")).toHaveCount(0);
  await createAgent(tenant).click();
  await onDetail(tenant);
  expect(creates(tenantApi)).toHaveLength(1);

  // At phone width, scrolled to the end of Config: the refusal is brought into view with focus, twice running.
  const { context: narrow, page: phone } = await another(browser, { width: 390, height: 844 });
  await openCreation(phone, narrow, divisionQuery, fixture => fixture.failures.set(createCall, 409));
  await fillIdentity(phone);
  for (const round of [1, 2]) {
    await createAgent(phone).click();
    await expect(alertWith(phone, "The agent wasn’t created."), `round ${round}`).toBeInViewport();
  }
  expect(warnings).toEqual([]);
});

// ---- P07.B · The ID is kept and scope setup runs in order ----------------------------------------

test("sdk/config.agents.create.scope-setup", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  let first!: ReturnType<Api["hold"]>, second!: ReturnType<Api["hold"]>;
  const api = await openCreation(page, context, divisionQuery, fixture => { first = fixture.hold(bindingPut);second = fixture.hold(bindingPut); });
  await fillIdentity(page);
  const since = mark(api);
  await createAgent(page).click();
  // The create has answered. The editor stays open while the first scope write is out.
  await first.held;
  await onCreatePage(page);
  await expect(finishing(page)).toBeVisible();
  await expect(nameField(page)).toHaveValue(validName);
  expect(writeSequence(api, since)).toEqual([createCall, bindingPut]);
  expect(bindings(api)[0].body).toMatchObject(suppressProduct());
  expect(scopeOf(bindings(api)[0])).toEqual({ type: "division", id: "division-support" });
  first.release();
  // Only then is the agent made available at, and owned by, the selected scope.
  await second.held;
  await onCreatePage(page);await expect(finishing(page)).toBeVisible();
  expect(writeSequence(api, since)).toEqual([createCall, bindingPut, bindingPut]);
  expect(bindings(api)[1].body).toMatchObject(enableScope(division));
  expect((bindings(api)[0].body.path as unknown[]).length).toBe(1);expect((bindings(api)[1].body.path as unknown[]).length).toBe(2);
  second.release();
  await onDetail(page);
  await expect(heading(page)).toHaveText(validName);
  expect(creates(api)).toHaveLength(1);
  // The creating request carried no scope binding: those writes are separate.
  expect(JSON.stringify(creates(api)[0].body)).not.toContain("scoped_creation");
  // Read back: on at the division it was created at; the product's other scopes do not get it.
  await reloadList(page, divisionQuery);
  await expectAvailability(available(page), true);await expect(listRow(page)).toContainText(/^.*This (product|division|team|account)/);
  await reloadList(page, productQuery);
  await expect(agentLink(page)).toHaveCount(0);

  // At the product itself there is nothing to suppress: one write.
  const { context: other, page: atProduct } = await another(browser);
  const productApi = await openCreation(atProduct, other, productQuery);
  await fillIdentity(atProduct);
  await createAgent(atProduct).click();
  await onDetail(atProduct);
  expect(bindings(productApi).map(call => call.body)).toMatchObject([enableScope(product)]);
  expect(warnings).toEqual([]);
});

// ---- P07.C · A failed scope write, its retry, and a failed list refresh ---------------------------

test("sdk/config.agents.create.scope-error", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  // The first scope write is refused.
  const api = await openCreation(page, context, divisionQuery, fixture => fixture.failNth(bindingPut, 1, 400));
  await fillIdentity(page);
  const since = mark(api);
  await createAgent(page).click();
  await expectSetupFailed(page, [stopInheriting, makeAvailable]);
  // Why it stopped, by class: an invalid request may be accepted on a retry.
  await expect(setupStatus(page)).toHaveText(refusedStep);
  // A retry can help here, so it is the suggested action.
  await expect(variantOf(page, "Retry scope setup")).toHaveAttribute("data-acorn-button-variant", "primary");
  expect(writeSequence(api, since)).toEqual([createCall, bindingPut]);
  await expect(closeCreation(page)).toBeEnabled();
  // The draft is kept as it was sent, and locked.
  await expect(nameField(page)).toHaveValue(validName);await expect(nameField(page)).toBeDisabled();
  await expect(setupFailed(page)).toBeVisible();
  expect(creates(api)).toHaveLength(1);
  // Leaving the page keeps the setup. The list then shows the agent as it is, says its setup is
  // unfinished and leads back to it.
  await closeCreation(page).click();
  await onList(page);
  await expect(agentLink(page)).toBeVisible();
  await expect(listRow(page)).toContainText("Tenant");await expect(listRow(page)).not.toContainText(/^.*This (product|division|team|account)/);
  await expectAvailability(available(page), true);
  await expect(listNotice(page)).toHaveText(`${validName} was created, but its scope setup isn’t finished. Finish it before you change workspace or reload.Finish scope setup`, { useInnerText: false });
  await expect(listNotice(page)).not.toContainText(createdId);
  // Said on arrival as a status, without taking focus from the page heading.
  await expect(listNotice(page).getByRole("status")).toHaveText(`${validName} was created, but its scope setup isn’t finished. Finish it before you change workspace or reload.`);
  await expect(finishSetup(page)).not.toBeFocused();
  await expect(main(page).locator("acorn-inline-alert")).toHaveCount(1);
  // Created at Tenant, so not editable from this division: its detail is read only.
  await agentLink(page).click();
  await onDetail(page);
  await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toHaveCount(0);
  await backToAgents(page).click();
  await finishSetup(page).click();
  await onCreatePage(page);
  await expect(retrySetup(page)).toBeFocused();
  // Abandoning is confirmed with what it leaves: nothing was saved, so the agent is open to the whole tenant.
  await abandonSetup(page).click();
  await expect(abandonDialog(page).getByText(leftOpen("Support"), { exact: true })).toBeVisible();
  await expect(abandonDialog(page).locator("acorn-button").filter({ has: page.getByRole("button", { name: "Abandon scope setup", exact: true }) })).toHaveAttribute("data-acorn-button-variant", "destructive");
  await expect(variantOf(page, "Keep setup")).toHaveAttribute("data-acorn-button-variant", "secondary");
  await abandonDialog(page).getByRole("button", { name: "Keep setup", exact: true }).click();
  await expect(abandonDialog(page)).toBeHidden();
  await onCreatePage(page);await expect(setupFailed(page)).toBeVisible();await expect(retrySetup(page)).toBeFocused();
  expect(writeSequence(api, since)).toEqual([createCall, bindingPut]);
  // A reload shows the same: the agent exists, with no scope of its own yet.
  await reloadList(page, divisionQuery);
  await expect(agentLink(page)).toBeVisible();
  await expect(listRow(page)).not.toContainText(/^.*This (product|division|team|account)/);
  await expect(listNotice(page)).toHaveCount(0);
  expect(savedBindings(api)).toEqual([]);

  // The second scope write is refused: the first stays done.
  const { context: second, page: later } = await another(browser);
  const laterApi = await openCreation(later, second, divisionQuery, fixture => fixture.failNth(bindingPut, 2, 403));
  await fillIdentity(later);
  await createAgent(later).click();
  await expectSetupFailed(later, [makeAvailable], [stopInheriting]);
  // Not permitted: Retry stays, and the notice says it cannot work as things are.
  await expect(setupStatus(later)).toHaveText(notPermitted);
  // Retry is still there (access can change) but is no longer the suggested action.
  await expect(variantOf(later, "Retry scope setup")).toHaveAttribute("data-acorn-button-variant", "secondary");
  await expect(retrySetup(later)).toBeEnabled();await expect(abandonSetup(later)).toBeEnabled();
  expect(writeSequence(laterApi)).toEqual([createCall, bindingPut, bindingPut]);
  // Leaving the workspace from the list drops the setup, and the notice with it.
  await closeCreation(later).click();
  await expect(listNotice(later)).toBeVisible();
  await later.getByRole("button", { name: "Expand navigation", exact: true }).click();
  await later.getByRole("button", { name: "Change workspace", exact: true }).click();
  await leaveDialog(later).getByRole("button", { name: "Leave", exact: true }).click();
  await expect(listNotice(later)).toHaveCount(0);await expect(finishSetup(later)).toHaveCount(0);
  await reloadList(later, divisionQuery);
  await expectListQuiet(later);
  await expectAvailability(available(later), false);
  expect(savedBindings(laterApi)).toEqual([{ scope: productId, action: "remove", enabled: false }]);

  // A scope write with no definite answer: it is not known whether it was applied, and the notice says so.
  const { context: third, page: lost } = await another(browser);
  const lostApi = await openCreation(lost, third, productQuery, fixture => fixture.failNth(bindingPut, 1, 503));
  await fillIdentity(lost);
  await createAgent(lost).click();
  await expect(setupFailed(lost)).toBeVisible();await expect(retrySetup(lost)).toBeFocused();
  await expect(stepItem(lost, "Make it available at Connected product")).toHaveText("Not confirmed: Make it available at Connected product");
  await expect(setupStatus(lost)).toHaveText(noAnswer);
  expect(writeSequence(lostApi)).toEqual([createCall, bindingPut]);expect(creates(lostApi)).toHaveLength(1);
  // Abandoning with a step unconfirmed says that it is not known, sends nothing and closes creation.
  const lostSince = mark(lostApi);
  await abandonSetup(lost).click();
  await expect(abandonDialog(lost).getByText(`It isn’t known whether the last step was saved. If it wasn’t: ${leftOpen("Connected product")}`, { exact: true })).toBeVisible();
  await abandonDialog(lost).getByRole("button", { name: "Abandon scope setup", exact: true }).click();
  await expectListQuiet(lost);
  await expect(announced(lost, `Scope setup for ${validName} was abandoned.`)).toHaveCount(1);
  await expect(agentLink(lost)).toBeVisible();await expect(listRow(lost)).not.toContainText(/^.*This (product|division|team|account)/);
  expect(writeSequence(lostApi, lostSince)).toEqual([]);
  await newAgent(lost).click();
  await expect(nameField(lost)).toHaveValue("");await expect(setupFailed(lost)).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.create.scope-retry", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  // First write refused, then the retry is refused at the second, then it finishes.
  const api = await openCreation(page, context, divisionQuery, fixture => fixture.failNth(bindingPut, 1, 400));
  await fillIdentity(page);
  await createAgent(page).click();
  await expectSetupFailed(page, [stopInheriting, makeAvailable]);
  api.failNth(bindingPut, 2, 400);
  let since = mark(api);
  await retrySetup(page).dblclick();
  await expectSetupFailed(page, [makeAvailable], [stopInheriting]);
  expect(writeSequence(api, since)).toEqual([bindingPut, bindingPut]);
  expect(bindings(api, since)[0].body).toMatchObject(suppressProduct());
  since = mark(api);
  await retrySetup(page).click();
  await onDetail(page);
  expect(writeSequence(api, since)).toEqual([bindingPut]);
  expect(bindings(api, since)[0].body).toMatchObject(enableScope(division));
  expect(creates(api)).toHaveLength(1);
  await expect(heading(page)).toHaveText(validName);
  await expect(main(page).getByText("Agent created. It’s available at Support.", { exact: true })).toBeVisible();
  await backToAgents(page).click();
  await expectAvailability(available(page), true);
  // Creation is closed: New agent starts a fresh draft.
  await newAgent(page).click();
  await expect(nameField(page)).toHaveValue("");await expect(setupFailed(page)).toHaveCount(0);
  await reloadList(page, divisionQuery);
  await expectAvailability(available(page), true);
  expect(savedBindings(api)).toEqual([{ scope: productId, action: "remove", enabled: false }, { scope: "division-support", action: "add", enabled: true }]);

  // A write that was applied though its answer was lost is read first and not sent again.
  const { context: second, page: applied } = await another(browser);
  const appliedApi = await openCreation(applied, second, divisionQuery, fixture => applyThenLose(fixture, isBinding("add"), call => saveBinding(fixture, call)));
  await fillIdentity(applied);
  await createAgent(applied).click();
  await expect(setupFailed(applied)).toBeVisible();
  await expect(stepItem(applied, makeAvailable)).toHaveText(`Not confirmed: ${makeAvailable}`);
  // Until the read that settles it has answered, nothing can leave and setup cannot be abandoned.
  const heldRead = appliedApi.hold("GET /api/v1/admin/scopes/effective-config");
  const appliedSince = mark(appliedApi);
  await retrySetup(applied).click();
  await heldRead.held;
  await expect(setupStatus(applied)).toHaveText("Retrying scope setup…");
  await expect(setupFailed(applied)).toBeVisible();
  await expect(abandonSetup(applied)).toBeDisabled();
  await expect(closeCreation(applied)).toBeDisabled();
  await applied.keyboard.press("Escape");
  await onCreatePage(applied);
  heldRead.release();
  await onDetail(applied);
  await expectCalls(appliedApi, effectiveRead, { atLeast: 1 }, appliedSince);
  expect(writeSequence(appliedApi, appliedSince)).toEqual([]);
  await backToAgents(applied).click();
  await expectAvailability(available(applied), true);
  expect(creates(appliedApi)).toHaveLength(1);

  // A write that was not applied is read first, then sent once.
  const { context: third, page: dropped } = await another(browser);
  const droppedApi = await openCreation(dropped, third, productQuery, fixture => fixture.failNth(bindingPut, 1, 503));
  await fillIdentity(dropped);
  await createAgent(dropped).click();
  await expect(setupFailed(dropped)).toBeVisible();
  // The check itself fails: nothing is sent, and the notice stays with its action.
  droppedApi.failures.set("GET /api/v1/admin/scopes/effective-config", 503);
  let droppedSince = mark(droppedApi);
  await retrySetup(dropped).click();
  await expect(setupStatus(dropped)).toHaveText("Couldn’t check what was set up. Nothing was sent. Try again.");
  await expect(retrySetup(dropped)).toBeFocused();await expect(retrySetup(dropped)).toBeInViewport();await expect(abandonSetup(dropped)).toBeInViewport();
  expect(writeSequence(droppedApi, droppedSince)).toEqual([]);
  droppedApi.failures.delete("GET /api/v1/admin/scopes/effective-config");
  // The recovery works but the list cannot be read again: the earlier list is kept with the new agent's row.
  droppedApi.failures.set("GET /api/v1/agents", 503);
  droppedSince = mark(droppedApi);
  await retrySetup(dropped).click();
  await onDetail(dropped);
  const listError = dropped.getByRole("dialog", { name: "Agents list not refreshed", exact: true });
  await expect(listError).toBeVisible();
  droppedApi.failures.delete("GET /api/v1/agents");
  await listError.getByRole("button", { name: "Retry loading agents" }).click();
  await expect(listError).toBeHidden();
  await backToAgents(dropped).click();
  await expect(listRow(dropped)).toContainText(/^.*This (product|division|team|account)/);

  // The agent was deleted while its setup was pending: Retry sends no scope write and says what is true.
  const { context: fourth, page: deleted } = await another(browser);
  const deletedApi = await openCreation(deleted, fourth, divisionQuery, fixture => fixture.failNth(bindingPut, 1, 400));
  await fillIdentity(deleted);
  await createAgent(deleted).click();
  await expect(setupFailed(deleted)).toBeVisible();
  removeAgent(deletedApi);
  let deletedSince = mark(deletedApi);
  await retrySetup(deleted).click();
  await onList(deleted);
  expect(writeSequence(deletedApi, deletedSince)).toEqual([]);
  await expect(main(deleted).getByText(gone, { exact: true })).toBeVisible();
  await expect(announced(deleted, gone)).toHaveCount(1);
  await expect(main(deleted).getByText(/Scope setup finished|couldn’t be refreshed/)).toHaveCount(0);
  await expect(agentLink(deleted)).toHaveCount(0);await expect(listNotice(deleted)).toHaveCount(0);
  // The recovery is over: New agent starts a fresh draft.
  await newAgent(deleted).click();
 await expect(nameField(deleted)).toHaveValue("");await expect(setupFailed(deleted)).toHaveCount(0);
  expect(savedBindings(deletedApi)).toEqual([]);

  // The same from the list: deleted after the notice is showing, then Finish scope setup and Retry.
  const { context: fifth, page: listed } = await another(browser);
  const listedApi = await openCreation(listed, fifth, divisionQuery, fixture => fixture.failNth(bindingPut, 2, 400));
  await fillIdentity(listed);
  await createAgent(listed).click();
  await expect(setupFailed(listed)).toBeVisible();
  await closeCreation(listed).click();
  await expect(listNotice(listed)).toBeVisible();await expect(agentLink(listed)).toBeVisible();
  removeAgent(listedApi);
  await finishSetup(listed).click();
  await expect(retrySetup(listed)).toBeFocused();
  deletedSince = mark(listedApi);
  await retrySetup(listed).click();
  await onList(listed);
  expect(writeSequence(listedApi, deletedSince)).toEqual([]);
  await expect(main(listed).getByText(gone, { exact: true })).toBeVisible();
  await expect(agentLink(listed)).toHaveCount(0);await expect(listNotice(listed)).toHaveCount(0);
  // And when the list itself is the first to find out: arriving there ends the recovery.
  const { context: sixth, page: arriving } = await another(browser);
  const arrivingApi = await openCreation(arriving, sixth, divisionQuery, fixture => fixture.failNth(bindingPut, 2, 400));
  await fillIdentity(arriving);
  await createAgent(arriving).click();
  await expect(setupFailed(arriving)).toBeVisible();
  removeAgent(arrivingApi);
  await closeCreation(arriving).click();
  await expect(main(arriving).getByText(gone, { exact: true })).toBeVisible();
  await expect(listNotice(arriving)).toHaveCount(0);await expect(agentLink(arriving)).toHaveCount(0);
  const sequence = droppedApi.calls.slice(droppedSince).map(call => `${call.method} ${call.path}`);
  expect(sequence.findIndex(call => effectiveRead.test(call))).toBeLessThan(sequence.indexOf(bindingPut));
  expect(writeSequence(droppedApi, droppedSince)).toEqual([bindingPut]);
  expect(creates(droppedApi)).toHaveLength(1);
  await expectAvailability(available(dropped), true);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.create.confirmation-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openCreation(page, context, divisionQuery);
  await fillIdentity(page);
  api.failAfter({ write: createCall, read: "GET /api/v1/agents" });
  const since = mark(api);
  await createAgent(page).click();
  // Created and set up; only the list refresh failed. The detail opens and says so.
  await onDetail(page);
  await expect(heading(page)).toHaveText(validName);
  const notice = page.getByRole("dialog", { name: "Agents list not refreshed", exact: true });
  await expect(notice.getByText("Agent created. The agents list couldn’t be refreshed.", { exact: true })).toBeVisible();
  expect(writeSequence(api, since)).toEqual([createCall, bindingPut, bindingPut]);
  await notice.getByRole("button", { name: "Close", exact: true }).click();
  // The kept row is in the list, as the agent now is: available at, and created at, this scope.
  await backToAgents(page).click();
  await expect(agentLink(page)).toBeVisible();
  await expectAvailability(available(page), true);await expect(listRow(page)).toContainText(/^.*This (product|division|team|account)/);
  await expect(agentLink(page, "SDK Specialist")).toBeVisible();
  expect(writeSequence(api, since)).toEqual([createCall, bindingPut, bindingPut]);
  // The failed refresh never sends the create again, and a reload reads the same state.
  await reloadList(page, divisionQuery);
  await expectAvailability(available(page), true);await expect(listRow(page)).toContainText(/^.*This (product|division|team|account)/);
  expect(creates(api)).toHaveLength(1);
  expect(warnings).toEqual([]);
});

// ---- P07.D · An answer that never came, and a context that changes --------------------------------

test("sdk/config.agents.create.uncertain-result", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  // Core created the agent, then the answer was lost: no ID, so no scope write may be sent.
  const api = await openCreation(page, context, divisionQuery, fixture => applyThenLose(fixture, isCreate, () => saveAgent(fixture)));
  await fillIdentity(page);
  const since = mark(api);
  await createAgent(page).click();
  await expect(alertWith(page, "may have been created")).toBeVisible();
  await expect(createAgent(page)).toHaveCount(0);
  await expect(nameField(page)).toHaveValue(validName);
  expect(writeSequence(api, since)).toEqual([createCall]);
  // Checking finds it; the user confirms it; setup then runs for that ID with no second create.
  await page.getByRole("button", { name: "Check whether it was created", exact: true }).click();
  const candidate = page.getByRole("button", { name: /^Open the agent created / });
  await expect(candidate).toHaveCount(1);
  expect(writeSequence(api, since)).toEqual([createCall]);
  await candidate.click();
  await onDetail(page);
  expect(writeSequence(api, since)).toEqual([createCall, bindingPut, bindingPut]);
  expect(bindings(api).map(call => call.body)).toMatchObject([suppressProduct(), enableScope(division)]);
  await reloadList(page, divisionQuery);
  await expectAvailability(available(page), true);await expect(listRow(page)).toContainText(/^.*This (product|division|team|account)/);
  expect(creates(api)).toHaveLength(1);

  // Not created: the check proves it absent, and only then may the draft be sent again.
  const { context: second, page: absent } = await another(browser);
  const absentApi = await openCreation(absent, second, productQuery, fixture => fixture.failNth(createCall, 1, 503));
  await fillIdentity(absent);
  await createAgent(absent).click();
  await expect(alertWith(absent, "may have been created")).toBeVisible();
  await expect(createAgent(absent)).toHaveCount(0);
  expect(bindings(absentApi)).toHaveLength(0);
  await absent.getByRole("button", { name: "Check whether it was created", exact: true }).click();
  await expect(alertWith(absent, "The agent wasn’t created.")).toBeVisible();
  await expect(createAgent(absent)).toBeEnabled();
  await createAgent(absent).click();
  await onDetail(absent);
  expect(writeSequence(absentApi)).toEqual([createCall, createCall, bindingPut]);

  // Found, but its scope setup then fails: the same recovery as any created agent.
  const { context: third, page: partial } = await another(browser);
  const partialApi = await openCreation(partial, third, productQuery, fixture => { applyThenLose(fixture, isCreate, () => saveAgent(fixture));fixture.failNth(bindingPut, 1, 400); });
  await fillIdentity(partial);
  await createAgent(partial).click();
  await partial.getByRole("button", { name: "Check whether it was created", exact: true }).click();
  await partial.getByRole("button", { name: /^Open the agent created / }).click();
  await expect(setupFailed(partial)).toBeVisible();await expect(retrySetup(partial)).toBeFocused();
  await expect(alertWith(partial, "may have been created")).toHaveCount(0);
  await retrySetup(partial).click();
  await onDetail(partial);
  await backToAgents(partial).click();
  await expectAvailability(available(partial), true);
  expect(writeSequence(partialApi)).toEqual([createCall, bindingPut, bindingPut]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.create.context-change", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  // While scope setup is out, the workspace cannot be changed and the editor cannot be closed.
  let held!: ReturnType<Api["hold"]>;
  const api = await openCreation(page, context, divisionQuery, fixture => { held = fixture.hold(bindingPut, { nth: 2 }); });
  await fillIdentity(page);
  await createAgent(page).click();
  await held.held;
  await expect(finishing(page)).toBeVisible();
  await expect(closeCreation(page)).toBeDisabled();
  await page.keyboard.press("Escape");
  await onCreatePage(page);
  expect(page.url()).toContain("scopeId=division-support");
  held.release();
  // The result lands in the context it started in: both writes went to that scope, and its detail opens there.
  await onDetail(page);expect(page.url()).toContain("scopeId=division-support");
  expect(bindings(api).map(scopeOf)).toEqual([{ type: "division", id: "division-support" }, { type: "division", id: "division-support" }]);
  expect(creates(api)).toHaveLength(1);

  const { context: second, page: failed } = await another(browser);
  const failedApi = await openCreation(failed, second, divisionQuery, fixture => fixture.failNth(bindingPut, 2, 400));
  await fillIdentity(failed);
  await createAgent(failed).click();
  await expect(setupFailed(failed)).toBeVisible();
  const since = mark(failedApi);
  await closeCreation(failed).click();
  await expect(creationDialog(failed)).toBeHidden();
  await expect(listNotice(failed)).toBeVisible();
  await failed.getByRole("button", { name: "Expand navigation", exact: true }).click();
  await failed.getByRole("button", { name: "Change workspace", exact: true }).click();
  // Changing workspace ends Retry: the same dialog, which says what the agent is then left as.
  await expect(leaveDialog(failed).getByText(leaveText(unavailableForNow), { exact: true })).toBeVisible();
  await leaveDialog(failed).getByRole("button", { name: "Keep editing", exact: true }).click();
  expect(failed.url()).toContain("scopeId=division-support");
  await onList(failed);
  expect(writeSequence(failedApi, since)).toEqual([]);
  await expect(agentLink(failed)).toBeVisible();
  await expect(listRow(failed)).toContainText(/^.*This (product|division|team|account)/);await expectAvailability(available(failed), false);
  await expect(listNotice(failed)).toBeVisible();await expect(finishSetup(failed)).toBeVisible();
  // From the list, leaving the workspace is still asked about.
  await failed.getByRole("button", { name: "Change workspace", exact: true }).click();
  await expect(leaveDialog(failed)).toBeVisible();
  await leaveDialog(failed).getByRole("button", { name: "Keep editing", exact: true }).click();
  // Moving on from the list is not asked about again, and New agent returns to the unfinished setup.
  await agentLink(failed, "SDK Specialist").click();
  await onDetail(failed, specialistId);await expect(leaveDialog(failed)).toBeHidden();
  await backToAgents(failed).click();
  await newAgent(failed).click();
  await expect(nameField(failed)).toHaveValue(validName);
  await expect(setupFailed(failed)).toBeVisible();await expect(retrySetup(failed)).toBeFocused();
  // Giving up is its own action, confirmed with what it leaves: the agent is kept, nothing is sent, creation closes.
  await abandonSetup(failed).click();
  await expect(abandonDialog(failed).getByText(leftUnavailable, { exact: true })).toBeVisible();
  expect(writeSequence(failedApi, since)).toEqual([]);
  await abandonDialog(failed).getByRole("button", { name: "Abandon scope setup", exact: true }).click();
  await onList(failed);
  expect(writeSequence(failedApi, since)).toEqual([]);
  await expectListQuiet(failed);
  await expect(announced(failed, `Scope setup for ${validName} was abandoned.`)).toHaveCount(1);
  await expect(agentLink(failed)).toBeVisible();await expectAvailability(available(failed), false);
  // What the confirmation said is true: the Available switch finishes it here, and the agent is this scope's own.
  await changeAvailability(available(failed));
  await expectAvailability(available(failed), true);await expect(listRow(failed)).toContainText(/^.*This (product|division|team|account)/);
  await expect.poll(() => writeSequence(failedApi, since), { message: "Available saves one scope binding before New agent opens" }).toEqual([bindingPut]);
  const afterSwitch = mark(failedApi);
  await newAgent(failed).click();
  await expect(nameField(failed)).toHaveValue("");await expect(setupFailed(failed)).toHaveCount(0);
  expect(creates(failedApi)).toHaveLength(1);expect(writeSequence(failedApi, afterSwitch)).toEqual([]);
  // A reload reads the same: suppressed at the product, switched on here.
  await reloadList(failed, divisionQuery);
  await expectAvailability(available(failed), true);await expect(listRow(failed)).toContainText(/^.*This (product|division|team|account)/);
  expect(savedBindings(failedApi).map(item => item.scope)).toEqual([productId, "division-support"]);

  // With the setup still held, the Available switch on the list finishes the last step: the notice
  // goes, the list says so, and New agent starts a fresh draft.
  const { context: third, page: switched } = await another(browser);
  const switchedApi = await openCreation(switched, third, divisionQuery, fixture => fixture.failNth(bindingPut, 2, 400));
  await fillIdentity(switched);
  await createAgent(switched).click();
  await expect(setupFailed(switched)).toBeVisible();
  await closeCreation(switched).click();
  await expect(listNotice(switched)).toBeVisible();
  await changeAvailability(available(switched));
  await expectAvailability(available(switched), true);
  await expect(listNotice(switched)).toHaveCount(0);await expect(finishSetup(switched)).toHaveCount(0);
  await expect(main(switched).getByText(`Scope setup finished. ${validName} is available at Support.`, { exact: true })).toBeVisible();
  await newAgent(switched).click();
 await expect(nameField(switched)).toHaveValue("");await expect(setupFailed(switched)).toHaveCount(0);
  expect(creates(switchedApi)).toHaveLength(1);
  expect(warnings).toEqual([]);
});
