import type { Browser, BrowserContext, Page } from "@playwright/test";
import { acornWarnings, agentsReady, callsTo, connect, expect, expectBody, expectCalls, expectNoWrites, mark, productId, reloadAndReadBack, rootId, test, wirePaths } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { creationIds, modelInfo, seedCreationCatalogs, setCreationModels } from "../../fixtures/sdk/create";
import { agentSections } from "../../../src/lib/agents";
import { startupStatus } from "../startup-status";

type Api = SdkApiFixture;
const createCall = `POST ${wirePaths.agents}`;
const createdId = "90000000-0000-4000-8000-000000000101";
const validName = "Weekly planner", validDescription = "Plans the week from open requests.";
const tenant = "provider=standalone&scopeType=tenant";
const agentsPath = "/configuration/agents";
const newAgent = (page: Page) => page.getByRole("button", { name: "New agent", exact: true });
const newAgentDialog = (page: Page) => page.getByRole("dialog", { name: "New agent", exact: true });
const createAgent = (page: Page) => newAgentDialog(page).getByRole("button", { name: "Create agent", exact: true });
const closeCreation = (page: Page) => newAgentDialog(page).getByRole("button", { name: "Close dialog", exact: true });
const nameField = (page: Page) => newAgentDialog(page).getByRole("textbox", { name: "Name (required)", exact: true });
const descriptionField = (page: Page) => newAgentDialog(page).getByRole("textbox", { name: "Description (required)", exact: true });

async function another(browser: Browser) {
  const context = await browser.newContext({ baseURL: test.info().project.use.baseURL });
  return { context, page: await context.newPage() };
}
async function openDialog(page: Page, context: BrowserContext, prepare?: (api: Api) => void) {
  const { api } = await connect(context, page, undefined, fixture => { seedCreationCatalogs(fixture.state);prepare?.(fixture); });
  await agentsReady(page);
  await newAgent(page).click();
  await expect(newAgentDialog(page)).toBeVisible();
  return api;
}
async function fillIdentity(page: Page, name = validName, description = validDescription) {
  await nameField(page).fill(name);
  await descriptionField(page).fill(description);
}
async function submit(page: Page, api: Api, since = mark(api)) {
  await createAgent(page).click();
  const body = await expectBody(api, createCall, since);
  await expectCalls(api, createCall, 1, since);
  await expect(page).toHaveURL(new RegExp(`/configuration/agents/${createdId}/config(\\?|$)`));
  return body;
}

test("sdk/config.agents.create.modal", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openDialog(page, context);
  const dialog = newAgentDialog(page);
  await expect(page).toHaveURL(/\/configuration\/agents(\?|$)/);
  await expect(dialog.getByRole("textbox")).toHaveCount(2);
  await expect(dialog.locator("header").getByRole("button", { name: "Close dialog", exact: true })).toBeVisible();
  await expect(dialog.locator("footer").getByRole("button", { name: "Cancel", exact: true })).toHaveCount(0);
  await expect(nameField(page)).toBeFocused();
  await createAgent(page).click();
  await expect(nameField(page)).toBeFocused();
  await expect(dialog.getByText("Enter a name of 2–50 characters.")).toBeVisible();
  await expect(dialog.getByText("Enter a description.")).toBeVisible();
  await fillIdentity(page);
  await closeCreation(page).click();
  await expect(dialog).toBeHidden();
  await expect(newAgent(page)).toBeFocused();
  await newAgent(page).press("Enter");
  await expect(nameField(page)).toHaveValue("");
  await expect(descriptionField(page)).toHaveValue("");
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(newAgent(page)).toBeFocused();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.create.default-resolution", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  const api = await openDialog(page, context, fixture => setCreationModels(fixture.state, [modelInfo("model-offline", { available: false }), modelInfo("model-locked", { providerAccessible: false }), modelInfo("model-ready"), modelInfo("model-second")]));
  const replies = newAgentDialog(page).getByRole("combobox", { name: "Reply behavior" });
  await expect(replies).toContainText("Respond when relevant");
  await replies.click();
  await page.getByRole("option", { name: "Only when mentioned", exact: true }).click();
  await fillIdentity(page, ` ${validName} `, ` ${validDescription} `);
  const body = await submit(page, api);
  for (const key of ["artifact_type_ids", "skill_ids", "tool_ids", "prompt_block_ids"]) expect(body).not.toHaveProperty(key);
  expect(body).toMatchObject({
    name: validName, description: validDescription, reply_mode: "mentions_only", llm_config: { model: "model-ready" },
    parent_ids: [rootId], guardrail_ids: [creationIds.piiGuardrail],
    knowledge_base_ids: [],
    voice: "default", style: "default", verbosity: "medium",
    memory_policy: { archival_auto_recall: false, conversation_auto_recall: false },
  });
  await expect(newAgentDialog(page)).toBeHidden();
  await expect(page.getByRole("textbox", { name: "Name (required)", exact: true })).toBeEditable();
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(reloaded.locator("#agents-page-heading")).toHaveText(validName);
    expect(api.state.configs[createdId].llm_config).toMatchObject({ model: "model-ready" });
  });

  // Created, but the list refresh after it fails: the new agent's detail still opens and says so.
  const { context: other, page: refresh } = await another(browser);
  const second = await openDialog(refresh, other);
  await fillIdentity(refresh, "Unlisted agent");
  second.failAfter({ write: createCall, read: "GET /api/v1/agents" });
  await createAgent(refresh).click();
  await expect(refresh).toHaveURL(new RegExp(`/configuration/agents/${createdId}/config(\\?|$)`));
  const notice = refresh.getByRole("dialog", { name: "Agents list not refreshed", exact: true });
  await expect(notice.getByText("Agent created. The agents list couldn’t be refreshed.", { exact: true })).toBeVisible();
  await expect(refresh.locator("#agents-page-heading")).toHaveText("Unlisted agent");
  await notice.getByRole("button", { name: "Retry loading agents", exact: true }).click();
  await expect(notice).toHaveCount(0);
  await refresh.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(refresh.getByRole("link", { name: "Unlisted agent", exact: true })).toBeVisible();
  expect(callsTo(second, createCall)).toHaveLength(1);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.create.cancel", async ({ page, context }) => {
  const query = `${tenant}&q=SDK&sort=description&dir=desc`;
  const { api } = await connect(context, page, query, undefined, `${agentsPath}/new`);
  const dialog = newAgentDialog(page);
  await expect(dialog).toBeVisible();
  await expect(page).toHaveURL(`${agentsPath}?${query}`);
  await expect(nameField(page)).toBeFocused();
  await fillIdentity(page);
  await closeCreation(page).click();
  await expect(dialog).toBeHidden();
  await expect(page.locator("#agents-page-heading")).toBeFocused();
  await expect(page.getByRole("searchbox", { name: "Search agents" })).toHaveValue("SDK");
  await page.reload();
  await agentsReady(page);
  await expect(dialog).toBeHidden();
  await newAgent(page).click();
  await expect(nameField(page)).toHaveValue("");
  await expect(descriptionField(page)).toHaveValue("");
  expectNoWrites(api);
});

test("old section URLs open the same dialog with the current product and filters", async ({ page, context }) => {
  const query = `provider=standalone&scopeType=product&scopeId=${productId}&q=SDK`;
  const { api } = await connect(context, page, query);
  await agentsReady(page);
  for (const { id } of agentSections) {
    await page.goto(`${agentsPath}/new/${id}?${query}`);
    await expect(newAgentDialog(page).getByRole("textbox")).toHaveCount(2);
    await expect(page).toHaveURL(`${agentsPath}?${query}`);
    await expect(page.getByRole("navigation", { name: "New agent sections" })).toHaveCount(0);
    await page.keyboard.press("Escape");
    await expect(newAgentDialog(page)).toBeHidden();
    await expect(page.getByRole("searchbox", { name: "Search agents" })).toHaveValue("SDK");
  }
  expectNoWrites(api);
});

test("sdk/config.agents.create.open.denied", async ({ page, context, browser }) => {
  let hold!: ReturnType<Api["hold"]>;
  const { api } = await connect(context, page, tenant, fixture => { hold = fixture.hold("GET /api/v1/agents"); }, `${agentsPath}/new/config`);
  await hold.held;
  await expect(startupStatus(page)).toBeVisible();
  await expect(newAgentDialog(page)).toBeHidden();
  hold.release();
  await expect(newAgentDialog(page)).toBeVisible();
  expectNoWrites(api);

  const { context: other, page: failed } = await another(browser);
  const { api: failedApi } = await connect(other, failed, tenant, fixture => fixture.failures.set("GET /api/v1/agents", 503), `${agentsPath}/new/config`);
  await expect(newAgent(failed)).toBeDisabled();
  await expect(newAgentDialog(failed)).toBeHidden();
  expectNoWrites(failedApi);
  failedApi.failures.delete("GET /api/v1/agents");
  await failed.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(newAgentDialog(failed)).toBeVisible();
  await expect(failed).toHaveURL(`${agentsPath}?${tenant}`);
  expectNoWrites(failedApi);
});

test("sdk/config.agents.create.reopen", async ({ page, context }) => {
  const api = await openDialog(page, context, fixture => fixture.failures.set("GET /api/v1/models", 503));
  await fillIdentity(page);
  await createAgent(page).click();
  const alert = newAgentDialog(page).getByRole("alert");
  await expect(alert).toContainText("Models couldn’t be loaded");
  await closeCreation(page).click();
  await newAgent(page).click();
  await expect(nameField(page)).toHaveValue("");
  await expect(descriptionField(page)).toHaveValue("");
  await expect(alert).toHaveCount(0);
  api.failures.delete("GET /api/v1/models");
  setCreationModels(api.state, [modelInfo("model-second")]);
  await fillIdentity(page);
  const body = await submit(page, api, 0);
  expect(body.llm_config).toEqual({ model: "model-second" });
});

test("sdk/config.agents.create.invalid-name", async ({ page, context }) => {
  const api = await openDialog(page, context);
  await descriptionField(page).fill(validDescription);
  for (const name of ["", "  ", " A ", "N".repeat(51)]) {
    await nameField(page).fill(name);
    await createAgent(page).click();
    await expect(nameField(page)).toBeFocused();
    await expect(newAgentDialog(page).getByText("Enter a name of 2–50 characters.")).toBeVisible();
  }
  expectNoWrites(api);
  await nameField(page).fill(` ${"N".repeat(50)} `);
  expect((await submit(page, api)).name).toBe("N".repeat(50));
});

test("sdk/config.agents.create.invalid-description", async ({ page, context }) => {
  const api = await openDialog(page, context);
  await nameField(page).fill(validName);
  for (const [description, message] of [[" ", "Enter a description."], ["D".repeat(501), "Use 500 characters or fewer."]]) {
    await descriptionField(page).fill(description);
    await createAgent(page).click();
    await expect(descriptionField(page)).toBeFocused();
    await expect(newAgentDialog(page).getByText(message)).toBeVisible();
  }
  expectNoWrites(api);
  await descriptionField(page).fill(` ${"D".repeat(500)} `);
  expect((await submit(page, api)).description).toBe("D".repeat(500));
});

test("sdk/config.agents.create.defaults", async ({ page, context }) => {
  let hold!: ReturnType<Api["hold"]>;
  const api = await openDialog(page, context, fixture => { hold = fixture.hold("GET /api/v1/guardrails"); });
  await fillIdentity(page);
  const since = mark(api);
  await createAgent(page).click();
  await hold.held;
  await expect(createAgent(page)).toBeDisabled();
  await expect(closeCreation(page)).toBeDisabled();
  await expect(descriptionField(page)).toBeDisabled();
  expectNoWrites(api);
  hold.release();
  const body = await expectBody(api, createCall, since);
  await expectCalls(api, createCall, 1, since);
  expect(body).toMatchObject({ parent_ids: [rootId], knowledge_base_ids: [], guardrail_ids: [creationIds.piiGuardrail] });
  expect(body.block_mutations ?? []).toEqual([]);
  expect(body.prompt_chips ?? null).toBeNull();
  await expect(page.locator("#agents-page-heading")).toHaveText(validName);
});

test("sdk/config.agents.create.no-model", async ({ page, context }) => {
  const api = await openDialog(page, context, fixture => setCreationModels(fixture.state, [modelInfo("model-offline", { available: false })]));
  await fillIdentity(page);
  await createAgent(page).click();
  await expect(newAgentDialog(page).getByRole("alert")).toContainText("No model is available");
  await expect(nameField(page)).toHaveValue(validName);
  expectNoWrites(api);
  setCreationModels(api.state, [modelInfo("model-ready")]);
  expect((await submit(page, api)).llm_config).toEqual({ model: "model-ready" });
});

test("sdk/config.agents.create.guardrail-defaults", async ({ page, context }) => {
  let hold!: ReturnType<Api["hold"]>;
  const api = await openDialog(page, context, fixture => {
    fixture.failures.set("GET /api/v1/guardrails", 503);
    hold = fixture.hold("GET /api/v1/guardrails");
  });
  await fillIdentity(page);
  await createAgent(page).click();
  await hold.held;
  expectNoWrites(api);
  hold.release();
  await expect(newAgentDialog(page).getByRole("alert")).toContainText("The tenant’s default guardrails couldn’t be loaded");
  await expect(descriptionField(page)).toHaveValue(validDescription);
  expectNoWrites(api);
  api.failures.delete("GET /api/v1/guardrails");
  expect((await submit(page, api)).guardrail_ids).toEqual([creationIds.piiGuardrail]);
});
