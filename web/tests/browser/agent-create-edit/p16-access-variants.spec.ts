import { removeAssignedResource } from "../agent-assignment-actions";
import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import type { BrowserContext, Locator, Page } from "@playwright/test";
import { agentsPath, agentsReady, callsTo, connect, detailPath, expect, expectCalls, expectNoWrites, isWrite, mark, productId, rootId, specialistId, test, wirePaths, writeSequence, writes } from "./helpers";
import type { DetailSection, SdkApiFixture } from "./helpers";
import { grantAccessToken, grantScope } from "../auth0-fixture";
import { seedCreationCatalogs } from "../../fixtures/sdk/create";
import { seedOwnership, seedSpecialist } from "../../fixtures/sdk/relationships";
import { resourceAuthor } from "../../fixtures/resource-author";

// P16 · Permission, scope and feature variants — 7 behaviors, listed in docs/workflows/scenes/p16.json.
// One test per Behavior ID. Auth0 and Core HTTP are synthetic; the app and the installed SDK are real.
//
// Where each variant comes from (docs/workflows/scenes/p16-report.md has the evidence):
//   manager / viewer   what the access token grants, read as Core reads it (`scope`, `permissions`, a
//                      namespaced permissions claim, a custom claim object). Core's one gate is the signed
//                      `agentflow:admin` permission; it has no roles and no endpoint that reports them.
//                      A token the app cannot read makes a manager: Core's 403 is then what a control reports.
//   owner / inherited / unrelated
//                      the agent's creation-scope binding against the selected scope (catalog read).
//   system / main      `is_system_agent` and the reserved MainAgent of the agent lists.
//   Knowledge Bases    this app's own runtime configuration (`agentflow.features.knowledgeBases`);
//                      neither Core nor the SDK has such a flag.

type Api = SdkApiFixture;
const tenant = "provider=standalone&scopeType=tenant";
const product = `provider=standalone&scopeType=product&scopeId=${productId}`;
const productRef = { provider: "standalone", scope_type: "product", scope_id: productId };
const systemId = "90000000-0000-4000-8000-0000000000a1", productAgentId = "90000000-0000-4000-8000-0000000000a2";
/** The claims of an access token that carries no admin permission in any place Core reads. */
const viewerClaims = { scope: "openid profile email", permissions: ["agentflow:conversations"] };
const bindingPut = "PUT /api/v1/admin/scopes/resource-bindings";
const tool = "Same tool name";

/** A system specialist, and a specialist created at the product, beside the two seeded agents (both created at the tenant). */
function variants(api: Api) {
  seedCreationCatalogs(api.state);
  seedSpecialist(api.state, { id: systemId, name: "System helper", system: true });
  seedSpecialist(api.state, { id: productAgentId, name: "Product agent" });
  seedOwnership(api.state, productAgentId, productRef);
}

// ---- Landmarks -------------------------------------------------------------------------------
const main = (page: Page) => page.getByRole("main");
// The list hides its lower-priority columns on a narrower page; these tests read every column.
test.use({ viewport: { width: 1600, height: 1000 } });

const heading = (page: Page) => page.locator("#agents-page-heading");
const agentsTable = (page: Page) => page.getByRole("table", { name: "Agents", exact: true });
const agentRow = (page: Page, name: string) => agentsTable(page).getByRole("row").filter({ has: page.getByRole("link", { name, exact: true }) });
const agentLink = (page: Page, name: string) => agentsTable(page).getByRole("link", { name, exact: true });
const availability = (page: Page, name: string) => agentsTable(page).getByRole("switch", { name: `Available: ${name}`, exact: true });
const newAgent = (page: Page) => page.getByRole("button", { name: "New agent", exact: true });
const editAgent = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const saveChanges = (page: Page) => page.getByRole("button", { name: "Save changes", exact: true });
const deleteAgent = (page: Page) => main(page).getByRole("button", { name: "Delete agent", exact: true });
const readOnlyBadge = (page: Page) => main(page).getByText("Read only", { exact: true });
const systemAccessReason = "AgentFlow manages this agent’s settings.";
const systemAccessStatus = "Read only · Managed by AgentFlow";
/** The one place a saved agent's page says why it cannot be changed here. */
const accessNote = (page: Page) => main(page).locator("[data-p16-access]");
const metadata = (page: Page) => page.getByLabel("Agent metadata", { exact: true });
const sections = (page: Page) => page.getByRole("navigation", { name: "Agent sections", exact: true });
const sectionLink = (nav: Locator, label: string) => nav.getByRole("link", { name: new RegExp(`^${label}( \\S+)?$`) });
const description = (page: Page) => page.getByRole("textbox", { name: "Description", exact: true });

/** Console diagnostics that must stay empty: Acorn's and Vue's. */
function diagnostics(page: Page) {
  const found: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && (message.text().includes("acorn-") || message.text().includes("[Vue warn]"))) found.push(message.text()); });
  return found;
}
async function openAgent(page: Page, query: string, id: string, name: string, section: DetailSection = "config") {
  await page.goto(`${detailPath(section, id)}?${query}`);
  await expect(heading(page)).toContainText(name);
  await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
}
async function goToSection(page: Page, label: string, section: DetailSection) {
  await sectionLink(sections(page), label).click();
  await expect(page).toHaveURL(new RegExp(`/${section}(\\?|$)`));
}
/** The page says why the agent cannot be changed exactly once: this reason, and no other sentence about access beside it. */
async function expectOneReason(page: Page, reason: string) {
  await expect(accessNote(page)).toHaveCount(1);
  await expect(accessNote(page)).toHaveText(reason);
  await expect(main(page).getByText(reason, { exact: true })).toHaveCount(1);
  await expect(main(page).getByText(/Its settings can be edited at that scope|managed centrally|A manager can change its settings/)).toHaveCount(0);
}
/** A message about a refused action: shown, inside the viewport, and focus is on a control (never left on the page). */
async function expectToldInView(page: Page, message: Locator) {
  await expect(message).toBeVisible();
  await expect(message).toBeInViewport();
  await expect.poll(() => page.evaluate(() => document.activeElement !== null && document.activeElement !== document.body), { message: "focus is on a control, not on the page" }).toBe(true);
}
/** Nothing on a saved agent's page can change it: no Edit, no Save, no Delete, and no assignment or parent control in any section. */
async function expectNothingToChange(page: Page) {
  await expect(page.getByRole("button", { name: "Edit agent", exact: true, disabled: false })).toHaveCount(0);
  await expect(saveChanges(page)).toHaveCount(0);
  await expect(deleteAgent(page)).toHaveCount(0);
  await expect(main(page).getByRole("heading", { name: "Delete agent", exact: true })).toHaveCount(0);
  await expect(main(page).getByRole("button", { name: /^Remove / })).toHaveCount(0);
  await expect(description(page)).toHaveAttribute("readonly", "");
  await expect(main(page).getByText("Description", { exact: true })).toBeVisible();
  await expect(main(page).getByRole("textbox").and(page.locator(":read-write"))).toHaveCount(0);
  await goToSection(page, "Instructions", "instructions");
  await expect(main(page).getByRole("textbox").and(page.locator(":read-write"))).toHaveCount(0);
  await goToSection(page, "Tools", "tools");
  // The saved assignment is still shown and its details still open.
  await expect(main(page).getByRole("button", { name: `View ${tool} details`, exact: true })).toBeVisible();
  for (const name of ["Select tools", "Bulk actions"]) await expect(main(page).getByRole("button", { name, exact: true })).toHaveCount(0);
  await expect(main(page).getByRole("button", { name: /^Remove / })).toHaveCount(0);
  for (const [label, section, select] of [["Skills", "skills", "Select skills"], ["Guardrails", "guardrails", "Select guardrails"]] as const) {
    await goToSection(page, label, section);
    await expect(main(page).getByRole("heading", { name: label, exact: true })).toBeVisible();
    await expect(main(page).getByRole("button", { name: select, exact: true })).toHaveCount(0);
  }
  await goToSection(page, "Agent Settings", "config");
}
/** Answer as the Core checkout answers a caller without `agentflow:admin`: scope administration, disabled specialists, prompts and every write are refused. */
function refuseNonAdmin(api: Api) {
  const answer = api.fetcher;
  api.fetcher = async (input, init) => {
    const url = new URL(String(input), "https://sdk.example.invalid"), path = url.pathname.slice(url.pathname.indexOf("/api/v1/")), method = init?.method ?? "GET";
    const adminOnly = path.startsWith("/api/v1/admin/scopes/") || /\/prompt-blocks(?:\/|$)/.test(path) || url.searchParams.get("include_unavailable") === "true" || isWrite({ method, path });
    if (!adminOnly) return answer(input, init);
    api.calls.push({ path, search: url.search, method, body: {}, headers: new Headers(init?.headers), signal: init?.signal });
    return Response.json({ detail: "Tenant admin permission required for scope administration." }, { status: 403 });
  };
}

test("Resource Author follows system agent access rules", async ({ page, context }) => {
  const { api } = await connect(context, page, tenant, wire => {
    seedSpecialist(wire.state, { id: resourceAuthor.id, name: resourceAuthor.display_name, system: true, parentIds: [] });
    Object.assign(wire.state.subs.find(row => row.id === resourceAuthor.id)!, resourceAuthor);
  });
  await openAgent(page, tenant, resourceAuthor.id, resourceAuthor.display_name);
  await expect(description(page)).not.toBeEditable();
  await expect(deleteAgent(page)).toHaveCount(0);
  expect(writes(api)).toHaveLength(0);
});

test("sdk/config.agents.access.viewer", async ({ page, context, browser }) => {
  test.setTimeout(180_000);
  const warnings = diagnostics(page);

  // ---- A user whose token was granted no `agentflow:admin`, where the agent reads answer. ----------
  grantAccessToken(context, viewerClaims);
  for (const query of [tenant, product]) {
    const { api } = await connect(context, page, query, variants);
    await agentsReady(page);
    // The list: every agent this scope may see, no way to create one, and availability as a value.
    await expect(agentLink(page, "SDK Coordinator")).toBeVisible();await expect(agentLink(page, "System helper")).toBeVisible();
    await expect(newAgent(page)).toHaveCount(0);
    await expect(main(page).getByText("You have view access. A tenant admin can create agents and change their settings or availability.", { exact: true })).toBeVisible();
    await expect(agentsTable(page).getByRole("switch")).toHaveCount(0);
    await expect(agentRow(page, "SDK Specialist").getByRole("cell").nth(1)).toHaveText("On");
    await expect(agentRow(page, "SDK Coordinator").getByRole("cell").nth(1)).toHaveText("Always on");
    // The create page cannot be opened by its address either.
    await page.goto(`${agentsPath}/new/config?${query}`);
    await expect(page.getByRole("dialog", { name: "New agent", exact: true })).toBeHidden();
    await expect(main(page).getByText("You have view access. A tenant admin can create agents and change their settings or availability.", { exact: true })).toBeVisible();
    await expect(main(page).getByText("You can’t create agents in this scope.", { exact: true })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Create agent", exact: true })).toHaveCount(0);
    await expect(page.getByRole("textbox", { name: "Name", exact: true })).toHaveCount(0);
    // A specialist, the main agent and a system agent: read, with the reason, and nothing to change.
    for (const [id, name] of [[specialistId, "SDK Specialist"], [rootId, "SDK Coordinator"], [systemId, "System helper"]] as const) {
      await openAgent(page, query, id, name);
      await expect(editAgent(page)).toHaveCount(0);
      await expectOneReason(page, id === systemId ? systemAccessStatus : "You have view access. A tenant admin can change this agent’s settings.");
      if (id === systemId) {
        const agentHeader = page.locator(".agents-detail-header .agents-header-identity");
        await expect(agentHeader.getByText(systemAccessStatus, { exact: true })).toBeVisible();
      } else {
        await expect(readOnlyBadge(page)).toBeVisible();
      }
      await expectNothingToChange(page);
    }
    expectNoWrites(api);
    await context.unroute("**/api/agentflow/api/v1/**");await context.unroute("https://login.example.invalid/**");
  }

  // ---- The same user against Core as its checkout answers: the workspace is refused, and says so. --
  const refusedContext = await browser.newContext({ viewport: { width: 1600, height: 1000 } }), refused = await refusedContext.newPage(), refusedWarnings = diagnostics(refused);
  grantAccessToken(refusedContext, viewerClaims);
  const { api: core } = await connect(refusedContext, refused, tenant, api => { variants(api);refuseNonAdmin(api); });
  await expect(refused.getByRole("alert")).toContainText("access");
  // Fix A: a refusal for access is not a failure to retry, so no Retry is offered; the message says what access is needed.
  await expect(refused.getByRole("alert")).toHaveText("You need tenant admin access to manage agents here. Ask a tenant admin for access, then sign in again.");
  await expect(refused.getByRole("button", { name: /^Retry/ })).toHaveCount(0);
  await expect(agentsTable(refused)).toHaveCount(0);
  expect(callsTo(core, call => call.path === wirePaths.agents || call.path.startsWith("/api/v1/agents/")).length, "no agent is read once the workspace is refused").toBe(0);
  expectNoWrites(core);
  expect(refusedWarnings).toEqual([]);
  await refusedContext.close();

  // ---- A manager whose access was withdrawn after the page loaded: Core refuses, and each control says why where it was pressed. ----
  const staleContext = await browser.newContext({ viewport: { width: 1600, height: 1000 } }), stale = await staleContext.newPage(), staleWarnings = diagnostics(stale);
  const { api } = await connect(staleContext, stale, product, variants);
  await agentsReady(stale);
  // Availability, from the list.
  api.failures.set(bindingPut, 403);
  let since = mark(api);
  await availability(stale, "SDK Specialist").click();
  const rowAlert = main(stale).getByRole("alert").filter({ hasText: "SDK Specialist" });
  await expectToldInView(stale, rowAlert);
  await expect(rowAlert).toHaveText("Couldn’t change availability for SDK Specialist. You don’t have permission to change it. It is still on for Connected product.");
  await expect(availability(stale, "SDK Specialist")).toBeChecked();
  expect(writeSequence(api, since)).toEqual([bindingPut]);
  api.failures.delete(bindingPut);
  // Edit the agent created here, then: a tool assignment, a parent, Save changes and Delete.
  await openAgent(stale, product, productAgentId, "Product agent");
  await enterAgentEdit(stale);
  const patch = `PATCH /api/v1/agents/${productAgentId}`;
  api.failures.set(patch, 403);
  await goToSection(stale, "Tools", "tools");
  since = mark(api);
  const toolRemoval=`DELETE /api/v1/agents/${productAgentId}/tools/90000000-0000-4000-8000-000000000011`;api.failures.set(toolRemoval,403);
  await removeAssignedResource(stale, tool);
  await expectToldInView(stale, main(stale).getByRole("alert").filter({ hasText: "permission" }));
  await expect(main(stale).getByRole("button", { name: `View ${tool} details`, exact: true })).toBeVisible();
  expect(writeSequence(api,since)).toEqual([toolRemoval]);api.failures.delete(toolRemoval);
  await goToSection(stale, "Agent Settings", "config");
  await description(stale).fill("A description nobody may save");
  since = mark(api);
  await saveChanges(stale).click();
  await expectToldInView(stale, main(stale).getByRole("alert").filter({ hasText: "You don’t have permission to change this agent" }));
  await expect(description(stale)).toHaveValue("A description nobody may save");
  expect(writeSequence(api, since)).toEqual([patch]);
  api.failures.delete(patch);
  const remove = `DELETE /api/v1/agents/${productAgentId}`;
  api.failures.set(remove, 403);
  since = mark(api);
  await deleteAgent(stale).click();
  await stale.getByRole("alertdialog").getByRole("button", { name: "Delete agent", exact: true }).click();
  await expectToldInView(stale, main(stale).getByRole("alert").filter({ hasText: "tenant admin" }));
  expect(writeSequence(api, since)).toEqual([remove]);
  await expect(heading(stale)).toContainText("Product agent");
  expect(staleWarnings).toEqual([]);
  await staleContext.close();
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.access.owner", async ({ page, context, browser }) => {
  test.setTimeout(150_000);
  const warnings = diagnostics(page);
  // At the tenant, the agents created there. Edit waits for the agent: while its saved settings load, it cannot be pressed.
  const { api } = await connect(context, page, tenant, variants);
  await agentsReady(page);
  const reading = api.hold(`GET ${wirePaths.specialist}`);
  await agentLink(page, "SDK Specialist").click();
  await reading.held;
  await expect(heading(page)).toContainText("SDK Specialist");
  await expect(editAgent(page)).toBeDisabled();
  reading.release();
  await expect(description(page)).toBeEditable();
  await expect(accessNote(page)).toHaveCount(0);await expect(readOnlyBadge(page)).toHaveCount(0);
  await enterAgentEdit(page);
  await expect(saveChanges(page)).toBeVisible();
  await expect(description(page)).toBeEditable();
  await expect(deleteAgent(page)).toBeVisible();
  await expect(main(page).getByRole("group", { name: "Parent relationships", exact: true }).getByRole("button", { name: "Remove SDK Coordinator", exact: true })).toBeVisible();
  expectNoWrites(api);

  // A manager by any place Core reads the permission from, and whenever the app cannot tell: Core would accept
  // these users' changes, so the page offers them. (The run above is one more case: an opaque token.)
  const managers: [string, (target: BrowserContext) => void][] = [
    ["the token's scope claim", target => grantAccessToken(target, { scope: "openid profile email agentflow:admin" })],
    ["the permissions claim only", target => grantAccessToken(target, { scope: "openid profile email", permissions: ["agentflow:admin"] })],
    ["a wildcard in a namespaced permissions claim", target => grantAccessToken(target, { scope: "openid", "https://tokens.example.invalid/permissions": ["agentflow:*"] })],
    ["a custom claim object", target => grantAccessToken(target, { agentflow: { permissions: ["agentflow:admin"] } })],
    ["an opaque token whose response names a scope without it", target => grantScope(target, "openid profile email")],
  ];
  for (const [how, grant] of managers) {
    const other = await browser.newContext({ viewport: { width: 1600, height: 1000 } }), admin = await other.newPage(), adminWarnings = diagnostics(admin);
    grant(other);
    const { api: core } = await connect(other, admin, product, variants);
    await agentsReady(admin);
    await expect(newAgent(admin), how).toBeEnabled();
    await expect(availability(admin, "SDK Specialist"), how).toBeEnabled();
    await agentLink(admin, "Product agent").click();
    await expect(heading(admin)).toContainText("Product agent");
    await expect(description(admin), how).toBeEditable();await expect(accessNote(admin)).toHaveCount(0);
    expectNoWrites(core);expect(adminWarnings, how).toEqual([]);
    await other.close();
  }

  // ...and for where it was created: until the scope's bindings have been read, the page offers no Edit at all.
  const bindings = api.hold(/^(GET|POST) \/api\/v1\/admin\/scopes\/effective-config/, { nth: 2 });
  await page.goto(`${detailPath("config", productAgentId)}?${product}`);
  await bindings.held;
  await expect(editAgent(page)).toHaveCount(0);
  bindings.release();
  // At the product, the agent created at the product is the one that can be edited; the tenant's are not.
  await expect(heading(page)).toContainText("Product agent");
  await expect(description(page)).toBeEditable();
  await expect(accessNote(page)).toHaveCount(0);
  await expect(metadata(page)).toContainText("Connected product");
  await enterAgentEdit(page);
  await description(page).fill("Edited where it was created");
  const since = mark(api);
  await saveChanges(page).click();
  await expectAgentReadState(page);
  expect(writeSequence(api, since)).toEqual([`PATCH /api/v1/agents/${productAgentId}`]);
  expect(callsTo(api, isWrite, since)[0].headers.get("x-agentflow-scope-id")).toBe(productId);
  await openAgent(page, product, specialistId, "SDK Specialist");
  await expect(editAgent(page)).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.access.inherited", async ({ page, context }) => {
  test.setTimeout(120_000);
  const warnings = diagnostics(page);
  const { api } = await connect(context, page, product, variants);
  await agentsReady(page);
  // The list says where it was created, and that it is inherited here.
  await expect(agentRow(page, "SDK Specialist").getByRole("cell").nth(3)).toHaveText(/Tenant\s*Inherited/);
  await expect(agentRow(page, "Product agent").getByRole("cell").nth(3)).toHaveText(/Connected product\s*Created here/);

  // The agent's page: read only, with where it can be edited, and nothing that would change it.
  await agentLink(page, "SDK Specialist").click();
  await expect(heading(page)).toContainText("SDK Specialist");
  await expect(readOnlyBadge(page)).toBeVisible();
  await expect(editAgent(page)).toHaveCount(0);
  await expectOneReason(page, "Created in Tenant. Its settings can be changed there. Availability for Connected product is set in the agents list.");
  await expect(metadata(page)).toContainText("Tenant");
  await expectNothingToChange(page);
  expectNoWrites(api);
  // A request that would change it is refused before anything is sent, even when asked for directly.
  for (const section of ["instructions", "tools", "knowledge-bases"] as const) { await openAgent(page, product, specialistId, "SDK Specialist", section);await expect(editAgent(page)).toHaveCount(0);await expect(accessNote(page)).toHaveCount(1); }
  expectNoWrites(api);

  // Availability stays separate: it is changed here, for this scope, and only that binding is written.
  await page.goto(`${agentsPath}?${product}`);await agentsReady(page);
  await expect(availability(page, "SDK Specialist")).toBeEnabled();
  await expect(agentRow(page, "SDK Specialist").getByRole("cell").nth(2)).toHaveText(/Tenant\s*Inherited/);
  const since = mark(api);
  await availability(page, "SDK Specialist").click();
  await expect(agentRow(page, "SDK Specialist").getByRole("cell").nth(2)).toHaveText(/Connected product\s*Set here/);
  await expect(availability(page, "SDK Specialist")).not.toBeChecked();
  expect(writeSequence(api, since)).toEqual([bindingPut]);
  expect(writes(api, since)[0].body).toMatchObject({ scope_type: "product", scope_id: productId, resource_type: "sub_agent", resource_id: specialistId, binding_action: "remove" });
  // It is still read only afterwards, and its page shows the availability set here.
  await agentLink(page, "SDK Specialist").click();
  await expect(heading(page)).toContainText("SDK Specialist");
  await expect(editAgent(page)).toHaveCount(0);
  await expect(metadata(page)).toContainText("Unavailable");await expect(metadata(page)).toContainText("Set here");
  await expectCalls(api, isWrite, 1, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.access.unrelated", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const otherId = "90000000-0000-4000-8000-000000000004", otherRef = { provider: "standalone", scope_type: "product", scope_id: otherId };
  const otherQuery = `provider=standalone&scopeType=product&scopeId=${otherId}`;
  const prepare = (api: Api) => {
    variants(api);
    // A second product beside the first, with an agent of its own.
    const option = { ...api.scopeOptions[0], id: otherId, value: otherId, label: "Other product", display_name: "Other product", ref: otherRef };
    api.scopeOptions.push(option);api.scopePaths.set(otherId, { provider_id: "standalone", scope: otherRef, path: [otherRef], segments: [option], resolved: true });
    seedSpecialist(api.state, { id: "90000000-0000-4000-8000-0000000000a3", name: "Other product agent" });seedOwnership(api.state, "90000000-0000-4000-8000-0000000000a3", otherRef);
  };
  const { api } = await connect(context, page, product, prepare);
  await agentsReady(page);
  // The product lists the tenant's agents and its own, not the other product's.
  await expect(agentLink(page, "Product agent")).toBeVisible();
  await expect(agentLink(page, "Other product agent")).toHaveCount(0);
  await expect(agentsTable(page).getByRole("rowheader")).toHaveCount(4);

  // The other product: the reverse.
  await page.goto(`${agentsPath}?${otherQuery}`);await agentsReady(page);
  await expect(agentLink(page, "Other product agent")).toBeVisible();
  await expect(agentLink(page, "Product agent")).toHaveCount(0);
  // An agent of the first product, opened here by its address: unavailable, never read, nothing to act on.
  const since = mark(api);
  await page.goto(`${detailPath("config", productAgentId)}?${otherQuery}`);
  await expect(main(page).getByRole("heading", { name: "Agent unavailable", exact: true })).toBeVisible();
  await expect(main(page).getByText("This agent is not available in the selected product and scope.", { exact: true })).toBeVisible();
  await expect(editAgent(page)).toHaveCount(0);await expect(deleteAgent(page)).toHaveCount(0);await expect(readOnlyBadge(page)).toHaveCount(0);
  expect(callsTo(api, call => call.path.includes(productAgentId), since).map(call => `${call.method} ${call.path}`)).toEqual([]);

  // The tenant: neither product's agents.
  await page.goto(`${agentsPath}?${tenant}`);await agentsReady(page);
  await expect(agentLink(page, "System helper")).toBeVisible();
  await expect(agentLink(page, "Product agent")).toHaveCount(0);await expect(agentLink(page, "Other product agent")).toHaveCount(0);
  await expect(agentsTable(page).getByRole("rowheader")).toHaveCount(3);
  // Searching for it by name finds nothing: it is not a hidden row.
  await page.getByRole("searchbox", { name: "Search agents", exact: true }).fill("Product agent");
  await expect(main(page).getByRole("heading", { name: "No matching agents found", exact: true })).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.access.system", async ({ page, context }) => {
  test.setTimeout(120_000);
  const warnings = diagnostics(page);
  for (const query of [tenant, product]) {
    const { api } = await connect(context, page, query, variants);
    await agentsReady(page);
    await agentLink(page, "System helper").click();
    await expect(heading(page)).toContainText("System helper");
    await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
    await expect(main(page).getByText("System agent", { exact: true })).toBeVisible();
    // Edit is there, cannot be pressed, and says why: in its description and in words on the page.
    await expect(editAgent(page)).toBeVisible();
    await expect(editAgent(page)).toBeDisabled();
    await expect(editAgent(page)).toHaveAccessibleDescription(systemAccessReason);
    await expect(accessNote(page)).toHaveCount(0);
    await expect(readOnlyBadge(page)).toHaveCount(0);
    await page.locator(".agents-detail-header").getByRole("link", { name: "Back to agents", exact: true }).focus();
    await page.keyboard.press("Tab");
    await expect(editAgent(page)).toBeFocused();
    await expect(page.getByRole("tooltip")).toHaveText(systemAccessReason);
    await editAgent(page).press("Escape");
    await expect(page.getByRole("tooltip")).toHaveCount(0);
    await editAgent(page).press("Enter");
    await editAgent(page).click({ force: true });
    await expect(saveChanges(page)).toHaveCount(0);await expect(page.getByRole("button", { name: "Cancel", exact: true })).toHaveCount(0);
    // Delete agent is not offered, and neither is anything else that would change it.
    await expectNothingToChange(page);
    await goToSection(page, "Skills", "skills");
    await expect(main(page).getByRole("heading", { name: "Skills", exact: true })).toBeVisible();
    await expect(accessNote(page)).toHaveCount(0);
    await expect(editAgent(page)).toBeDisabled();
    await expect(editAgent(page)).toHaveAccessibleDescription(systemAccessReason);
    await editAgent(page).hover();
    await expect(page.getByRole("tooltip")).toHaveText(systemAccessReason);
    expectNoWrites(api);
    await context.unroute("**/api/agentflow/api/v1/**");await context.unroute("https://login.example.invalid/**");
  }
  // Core refuses what the page does not offer; the page never asks.
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.access.main-always-on", async ({ page, context }) => {
  const warnings = diagnostics(page);
  for (const query of [tenant, product]) {
    const { api } = await connect(context, page, query, variants);
    await agentsReady(page);
    const row = agentRow(page, "SDK Coordinator");
    await expect(row.getByRole("cell").nth(1)).toHaveText("Always on");
    await expect(row.getByRole("switch")).toHaveCount(0);await expect(row.getByRole("checkbox")).toHaveCount(0);
    // Nothing says where its availability was set: it is not a setting.
    await expect(row.getByRole("cell").nth(2)).toHaveText("—");
    // Every other agent of the list has the switch (usable where this scope may set availability).
    await expect(availability(page, "SDK Specialist")).toBeVisible();
    await agentLink(page, "SDK Coordinator").click();
    await expect(heading(page)).toContainText("SDK Coordinator");
    await expect(main(page).getByText("Main agent", { exact: true })).toBeVisible();
    await expect(metadata(page)).toContainText("Always on");
    await expect(metadata(page)).not.toContainText(/Set here|Inherited|Unavailable/);
    await expect(main(page).getByRole("switch", { name: /^Available/ })).toHaveCount(0);
    // At the tenant it can be edited; at a product it is inherited, and the reason does not speak of availability.
    if (query === tenant) { await expect(description(page)).toBeEditable();await expect(accessNote(page)).toHaveCount(0);await enterAgentEdit(page);await expect(main(page).getByRole("switch", { name: /^Available/ })).toHaveCount(0); }
    else { await expect(editAgent(page)).toHaveCount(0);await expectOneReason(page, "Created in Tenant. Its settings can be changed there. The main agent is always on."); }
    expect(callsTo(api, bindingPut)).toEqual([]);
    expectNoWrites(api);
    await context.unroute("**/api/agentflow/api/v1/**");await context.unroute("https://login.example.invalid/**");
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.access.section-feature", async ({ page, context, browser }) => {
  test.setTimeout(150_000);
  const warnings = diagnostics(page);
  const others = ["Agent Settings", "Instructions", "Skills", "Artifacts", "Tools", "Guardrails"];
  /** The app's runtime configuration with the Knowledge Bases feature set. */
  const feature = (target: Page | BrowserContext, knowledgeBases: boolean) => target.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ response, json: { ...config, agentflow: { ...config.agentflow, features: { knowledgeBases } } } });
  });
  await feature(page, false);
  const { api } = await connect(context, page, tenant, variants);
  await agentsReady(page);

  // ---- An existing agent ------------------------------------------------------------------------
  await agentLink(page, "SDK Specialist").click();
  await expect(heading(page)).toContainText("SDK Specialist");
  for (const label of others) await expect(sectionLink(sections(page), label)).toBeVisible();
  await expect(sections(page).getByRole("link")).toHaveCount(6);
  await expect(sections(page).getByRole("link", { name: /Knowledge Bases/ })).toHaveCount(0);
  // The other sections work, and a draft made in one of them survives moving between them.
  await enterAgentEdit(page);
  await description(page).fill("A draft kept across sections");
  await goToSection(page, "Tools", "tools");
  await expect(main(page).getByRole("button", { name: `View ${tool} details`, exact: true })).toBeVisible();
  await goToSection(page, "Instructions", "instructions");
  await goToSection(page, "Agent Settings", "config");
  await expect(description(page)).toHaveValue("A draft kept across sections");
  await expect(main(page).getByText("Unsaved changes", { exact: true })).toBeVisible();
  let since = mark(api);
  await saveChanges(page).click();
  await expectAgentReadState(page);
  expect(writeSequence(api, since)).toEqual([`PATCH ${wirePaths.specialist}`]);
  expect("knowledge_base_ids" in writes(api, since)[0].body, "saving Config does not touch the knowledge base assignments").toBe(false);
  // The section's own address (typed, bookmarked) lands on Config, says why, and offers nothing to assign.
  await page.goto(`${agentsPath}?${tenant}`);await agentsReady(page);
  await page.goto(`${detailPath("knowledge-bases")}?${tenant}`);
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
  await expect(main(page).getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await expect(sectionLink(sections(page), "Agent Settings")).toHaveAttribute("aria-current", "page");
  // Focus is on the page heading, as after any navigation: not left on the page.
  await expect(heading(page)).toBeFocused();
  const arrived = main(page).getByRole("status").filter({ hasText: "Knowledge Bases is turned off for this workspace. Showing Config." });
  await expect(arrived).toBeVisible();
  // The line is about arriving: it goes with the next section and does not come back.
  await goToSection(page, "Tools", "tools");await goToSection(page, "Agent Settings", "config");
  await expect(arrived).toHaveCount(0);
  await page.goto(`${agentsPath}?${tenant}`);await agentsReady(page);
  await page.goto(`${detailPath("knowledge-bases")}?${tenant}`);
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
  await expect(main(page).getByRole("button", { name: "Select knowledge bases", exact: true })).toHaveCount(0);
  await expect(sections(page).getByRole("link", { name: /Knowledge Bases/ })).toHaveCount(0);
  // Back does not return to it: the address replaced itself.
  await page.goBack();
  await expect(page).toHaveURL(new RegExp(`${agentsPath}(\\?|$)`));await agentsReady(page);

  // ---- A new agent ------------------------------------------------------------------------------
  await page.goto(`${agentsPath}/new/config?${tenant}`);
  await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeVisible();
  const dialog = page.getByRole("dialog", { name: "New agent", exact: true });
  await expect(dialog.getByRole("textbox")).toHaveCount(2);
  await page.getByRole("textbox", { name: "Name", exact: true }).fill("Flagged agent");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Created with Knowledge Bases off");
  await expect(page.getByRole("textbox", { name: "Name", exact: true })).toHaveValue("Flagged agent");
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Created with Knowledge Bases off");
  // The request that creates it carries an explicit empty list of knowledge bases.
  since = mark(api);
  await page.getByRole("button", { name: "Create agent", exact: true }).click();
  await expectCalls(api, `POST ${wirePaths.agents}`, 1, since);
  expect(callsTo(api, `POST ${wirePaths.agents}`, since)[0].body).toMatchObject({ name: "Flagged agent", knowledge_base_ids: [] });
  await page.goto(`${agentsPath}/new/knowledge-bases?${tenant}`);
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  // Through all of the above, no knowledge base catalog was requested.
  expect(callsTo(api, call => call.path.startsWith("/api/v1/knowledge-bases")).map(call => `${call.method} ${call.path}`)).toEqual([]);
  expect(warnings).toEqual([]);

  // ---- At phone width the navigation drawer leaves it out too -------------------------------------
  const phoneContext = await browser.newContext({ viewport: { width: 390, height: 844 } }), phone = await phoneContext.newPage(), phoneWarnings = diagnostics(phone);
  await feature(phone, false);
  await connect(phoneContext, phone, tenant, variants, detailPath("config"));
  await expect(heading(phone)).toContainText("SDK Specialist");
  await phone.getByRole("button", { name: "Open navigation", exact: true }).click();
  const drawer = phone.getByRole("navigation", { name: "Mobile workspace navigation", exact: true });
  await expect(drawer.getByRole("link", { name: "Guardrails", exact: true })).toBeVisible();
  await expect(drawer.getByRole("link", { name: /Knowledge Bases/ })).toHaveCount(0);
  expect(phoneWarnings).toEqual([]);
  await phoneContext.close();

  // ---- With the feature on (the default, and when it is set) the section is where it always was ----
  for (const on of [undefined, true]) {
    const onContext = await browser.newContext({ viewport: { width: 1600, height: 1000 } }), shown = await onContext.newPage(), shownWarnings = diagnostics(shown);
    if (on !== undefined) await feature(shown, on);
    const { api: read } = await connect(onContext, shown, tenant, variants, detailPath("config"));
    await expectCalls(read, "GET /api/v1/knowledge-bases", { atLeast: 1 });
    await expect(heading(shown)).toContainText("SDK Specialist");
    await expect(sections(shown).getByRole("link")).toHaveCount(7);
    await goToSection(shown, "Knowledge Bases", "knowledge-bases");
    await expect(main(shown).getByRole("heading", { name: "Knowledge Bases", exact: true })).toBeVisible();
    await shown.goto(`${agentsPath}/new/config?${tenant}`);
    await expect(shown.getByRole("dialog", { name: "New agent", exact: true }).getByRole("textbox")).toHaveCount(2);
    expect(shownWarnings).toEqual([]);
    await onContext.close();
  }
});

// ---- Fix C: the low follow-up left at merge (PR #43, F8) ----------------------------------------

test("p16/preview mode honours the Knowledge Bases setting as a live workspace does", async ({ page }) => {
  const warnings = diagnostics(page);
  /** Preview mode, with the Knowledge Bases feature set (or left to its default, on). */
  const preview = (knowledgeBases?: boolean) => page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false, ...(knowledgeBases === undefined ? {} : { features: { knowledgeBases } }) } } });
  });
  // On by default: the section is offered.
  await preview();
  await page.goto(agentsPath);
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(sectionLink(sections(page), "Knowledge Bases")).toBeVisible();
  await expect(sections(page).getByRole("link")).toHaveCount(7);
  // Turned off: the link is absent, the other sections are there, and the section's own address lands on Config and says why.
  await page.unroute("**/api/runtime-config");await preview(false);
  await page.goto(agentsPath);
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(sectionLink(sections(page), "Agent Settings")).toBeVisible();
  await expect(sections(page).getByRole("link", { name: /Knowledge Bases/ })).toHaveCount(0);
  await expect(sections(page).getByRole("link")).toHaveCount(6);
  await goToSection(page, "Tools", "tools");
  await page.goto(page.url().replace("/tools", "/knowledge-bases"));
  await expect(page).toHaveURL(/\/config(\?|$)/);
  await expect(main(page).getByRole("status").filter({ hasText: "Knowledge Bases is turned off for this workspace. Showing Config." })).toBeVisible();
  await expect(sections(page).getByRole("link", { name: /Knowledge Bases/ })).toHaveCount(0);
  expect(warnings).toEqual([]);
});

// In tenant-switching mode (ES dev) the admin role comes from Core's own tenant listing, not from the sign-in
// token. A tenant Core lists as admin is offered agent management whatever the token grants; Core decides each request.
test("p16/a tenant Core lists as admin is offered agent management when the token grants none", async ({ page, context }) => {
  grantAccessToken(context, viewerClaims);
  await page.route("**/api/runtime-config", async route => { const response = await route.fetch(), config = await response.json();await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantSwitching: true } } }); });
  await page.route("**/api/agentflow/api/v1/standalone/access/tenants", route => route.fulfill({ json: [{ tenant: "tenant_a", role: "admin" }, { tenant: "tenant_b", role: "member" }] }));
  await connect(context, page, `tenant=tenant_a&${tenant}`, variants);
  await agentsReady(page);
  await expect(newAgent(page)).toBeVisible();
  await agentLink(page, "SDK Specialist").click();
  await expect(description(page)).toBeEditable();
  await expect(page.getByText("You have view access", { exact: false })).toHaveCount(0);
});
