import { agentModelPicker, chooseAgentModelSetting, modelSelectionLabel, openAgentModelMenu } from "./helpers";
import { viewportValues } from '../viewport-lanes';
import { enterAgentEdit } from "../agent-edit-actions";
import type { Browser, BrowserContext, Page } from "@playwright/test";
import { acornWarnings, agentsPath, agentsReady, callsTo, connect, expect, expectBody, expectCalls, expectNoWrites, expectSavedAndEditAgain, expectSavedAndRead, mark, openSpecialist, reloadAndReadBack, rootId, specialistId, test, wirePaths, writeSequence } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { modelInfo, setCreationModels } from "../../fixtures/sdk/create";
import { coreMemoryPolicyDefaults, runtimeModel } from "../../fixtures/sdk/config";

// P02 · Identity, model, reasoning, style and memory — 27 behaviors, listed in docs/workflows/scenes/p02.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// Local results only; not connected verification.

type Api = SdkApiFixture;
const specialistPatch = `PATCH ${wirePaths.specialist}`;
const rootPatch = `PATCH ${wirePaths.root}`;
const displayNamePut = (call: import("../../fixtures/sdk-agents-api").WireCall) => call.method === "PATCH" && call.path === wirePaths.specialist && "display_name_override" in call.body;
const modelsRead = "GET /api/v1/models";

// ---- Landmarks -----------------------------------------------------------------------------------
const main = (page: Page) => page.getByRole("main");
const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const saveChanges = (page: Page) => page.getByRole("button", { name: "Save changes", exact: true });
const status = (page: Page, text: "Unsaved changes" | "No unsaved changes") => main(page).getByText(text, { exact: true });
const textbox = (page: Page, name: string) => page.getByRole("textbox", { name, exact: true });
const picker = (page: Page, name: string) => page.getByRole(name === "Icon" ? "button" : "combobox", { name, exact: true });
const modelSearch = (page: Page) => page.getByRole("searchbox", { name: "Search models", exact: true });
const modelField = agentModelPicker;
const toggle = (page: Page, name: string) => page.getByRole("switch", { name, exact: true });
const menuChoice = (page: Page, name: string | RegExp) => page.getByRole("menuitemradio", { name, exact: typeof name === "string" });
async function dismissModelMenu(page: Page) {
  await page.keyboard.press("Escape");
  if (await modelField(page).getAttribute("aria-expanded") === "true") await page.keyboard.press("Escape");
}
const option = (page: Page, name: string | RegExp) => page.getByRole("option", { name, exact: typeof name === "string" });
/** A single settings group stays visible in a split content section. */
const styleMemory = (page: Page) => main(page).getByRole("region", { name: "Response style and memory", exact: true }).or(main(page).locator("details").filter({ has: page.locator("summary", { hasText: "Response style and memory" }) }));
async function another(browser: Browser) { const context = await browser.newContext({ baseURL: test.info().project.use.baseURL });return { context, page: await context.newPage() }; }

/** Visible option labels of the open list, without the selection checkmark. */
async function optionLabels(page: Page) {
  await expect(page.getByRole("menuitemradio").first()).toBeVisible();
  return await page.getByRole("menuitemradio").evaluateAll(items => items.map(item => item.getAttribute("aria-label")));
}
/** Choose from an Acorn Select (Reasoning effort, Voice, Style, Verbosity, Icon). */
async function choose(page: Page, field: string, label: string) {
  if (field === "Reasoning effort") {
    await chooseAgentModelSetting(page, field, label);
    await expect(modelField(page)).toContainText(label);
    return;
  }
  await picker(page, field).click();
  if (field === "Icon") await page.getByRole("combobox", { name: "Search icons" }).fill(label);
  await option(page, label).click();
  await expect(picker(page, field)).toContainText(label);
}
/** Choose a model in the searchable Model picker. */
async function chooseModel(page: Page, label: string) {
  await chooseAgentModelSetting(page, "Model", label === "Default" ? "Default (first available workspace model)" : label);
  await expect(modelSelectionLabel(modelField(page))).toHaveText(label);
}
async function expandStyleMemory(page: Page) {
  await expect(styleMemory(page), "the Response style and memory group exists").toHaveCount(1);
  if (await styleMemory(page).evaluate(element => element.tagName === "DETAILS" && !(element as HTMLDetailsElement).open)) await styleMemory(page).locator("summary").click();
  await expect(picker(page, "Voice")).toBeVisible();
}
/** Save from the header and wait until the session reports nothing unsaved. */
async function save(page: Page) { await saveChanges(page).click();await expectSavedAndEditAgain(page); }
/** Save from the header when the save is expected to be refused before or by the request. */
async function saveRefused(page: Page) { await saveChanges(page).click();await expect(status(page, "Unsaved changes")).toBeVisible();await expect(saveChanges(page)).toBeEnabled(); }

const ready = { ...runtimeModel("model-ready", { name: "Ready model", efforts: ["low", "medium", "high"], sampling: ["temperature", "top_p"] }), provider: "openai" };
const other = runtimeModel("model-other", { name: "Other model", efforts: ["low"], sampling: [] });
const plain = runtimeModel("model-plain", { name: "Plain model", efforts: null, sampling: [] });
const wide = runtimeModel("model-wide", { name: "Wide model", efforts: ["none", "minimal", "xhigh", "max"], sampling: ["temperature"] });
const locked = runtimeModel("model-locked", { name: "Locked model", efforts: ["low"], providerAccessible: false });
const disabledModel = runtimeModel("model-disabled", { name: "Disabled model", available: false });
type Model = ReturnType<typeof runtimeModel>;
/** Seeds the runtime models and, when given, the specialist's and main agent's saved model. */
const withModels = (models: Model[], saved?: string) => (api: Api) => {
  setCreationModels(api.state, models as never);
  if (saved !== undefined) for (const id of [specialistId, rootId]) (api.configs[id].llm_config as Record<string, unknown>).model = saved;
};
const savedLlm = (api: Api, id = specialistId) => api.configs[id].llm_config as Record<string, unknown>;
/** The seeded memory policy with the two recall flags as given: the complete policy every save sends. */
const policy = (archival_auto_recall: boolean, conversation_auto_recall: boolean) => ({ archival_auto_recall, conversation_auto_recall, min_score: 0.4, archival_limit: 8, conversation_limit: 3, conversation_max_chars: 1500, include_user_core: true, include_agent_core: false });

async function openEdit(page: Page, context: BrowserContext, prepare?: (api: Api) => void) {
  const { api } = await connect(context, page, undefined, prepare);
  await openSpecialist(page);await enterAgentEdit(page);
  await expect(textbox(page, "Description")).toBeEditable();
  return api;
}
async function openMain(page: Page, context: BrowserContext, prepare?: (api: Api) => void) {
  const { api } = await connect(context, page, undefined, prepare);
  await agentsReady(page);await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
  return api;
}
// ---- P02.A · Identity ----------------------------------------------------------------------------

test("sdk/config.agents.configure.specialist-name", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // A specialist with no label or display-name override is listed under its own name.
  const { api } = await connect(context, page, undefined, fixture => { fixture.sub.label = null as never;fixture.sub.display_name = fixture.sub.name; });
  await expect(page.getByRole("link", { name: "specialist-internal", exact: true })).toBeVisible();
  await page.getByRole("link", { name: "specialist-internal", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config`));
  await enterAgentEdit(page);
  const name = textbox(page, "Specialist name");
  await expect(name).toHaveValue("specialist-internal");
  const since = mark(api);
  await name.fill("renamed-specialist");await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  expect((await expectBody(api, specialistPatch, since)).name).toBe("renamed-specialist");
  // The display-name override is a separate setting and was not written.
  expect(callsTo(api, displayNamePut, since)).toHaveLength(0);
  expect(api.sub.id).toBe(specialistId);expect(api.sub.name).toBe("renamed-specialist");
  // Close and reopen: the list and the details show the saved name under the same agent ID.
  await page.getByRole("button", { name: "Cancel", exact: true }).first().click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const row = page.getByRole("link", { name: "renamed-specialist", exact: true });
  await expect(row).toBeVisible();await expect(row).toHaveAttribute("href", new RegExp(specialistId));
  await row.click();await expect(textbox(page, "Specialist name")).toHaveValue("renamed-specialist");
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config`));
  expect(await reloadAndReadBack(page, api, async reloaded => { await expect(textbox(reloaded, "Specialist name")).toHaveValue("renamed-specialist");return textbox(reloaded, "Specialist name").inputValue(); })).toBe("renamed-specialist");
  expect(warnings).toEqual([]);
});

test("sdk/config.agent-settings.save", async ({ page, context, browser }) => {
  const api = await openEdit(page, context);
  const since = mark(api);
  await textbox(page, "Description").fill("   Schedules follow-up visits   ");await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  expect(await expectBody(api, specialistPatch, since)).toEqual({ description: "Schedules follow-up visits" });
  await expect(textbox(page, "Description")).toHaveValue("Schedules follow-up visits");
  // The description says what it is for, not that it is a description (F10).
  await expect(main(page).getByText("Summarize this agent’s role. It appears in the Agents list and is searchable.", { exact: true })).toBeVisible();
  expect(await reloadAndReadBack(page, api, async reloaded => { await expect(textbox(reloaded, "Description")).toHaveValue("Schedules follow-up visits");return api.configs[specialistId].description; })).toBe("Schedules follow-up visits");
  // The main agent's description saves the same way, through its own config route.
  const second = await another(browser);
  try {
    const rootApi = await openMain(second.page, second.context);await enterAgentEdit(second.page);
    const from = mark(rootApi);
    await textbox(second.page, "Description").fill("  Routes requests  ");await save(second.page);
    expect(await expectBody(rootApi, rootPatch, from)).toEqual({ description: "Routes requests" });
    expect(rootApi.configs[rootId].description).toBe("Routes requests");
  } finally { await second.context.close(); }
});

test("sdk/config.agents.configure.icon", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEdit(page, context);
  const since = mark(api);
  await choose(page, "Icon", "Calendar");
  await expectNoWrites(api, since);await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  expect(await expectBody(api, specialistPatch, since)).toEqual({ icon: "calendar" });
  expect(api.configs[specialistId].icon).toBe("calendar");
  await expect(page.locator('#agents-page-heading [data-record-icon]')).toHaveAttribute('data-record-icon', 'calendar');
  // Displayed for that specialist once saved, in read mode and after a reload.
  await page.getByRole("button", { name: "Cancel", exact: true }).first().click();
  await expect(picker(page, "Icon")).toContainText("Calendar");
  await reloadAndReadBack(page, api, async reloaded => { await expect(picker(reloaded, "Icon")).toContainText("Calendar"); });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.configure.display-name", async ({ page, context }) => {
  const api = await openEdit(page, context);
  const since = mark(api);
  await expect(textbox(page, "Specialist name")).toHaveValue("specialist-internal");
  await textbox(page, "Name").fill("Visible override");await save(page);
  await expectCalls(api, displayNamePut, 1, since);
  expect(await expectBody(api, displayNamePut, since)).toEqual({ display_name_override: "Visible override" });
  // Only the override was written: the internal name and the label are untouched.
  expect(callsTo(api, specialistPatch, since)).toHaveLength(1);
  expect(api.sub.name).toBe("specialist-internal");expect(api.sub.label).toBe("SDK Specialist");expect(api.sub.id).toBe(specialistId);
  await expect(page.locator("#agents-page-heading")).toContainText("Visible override");
  await expect(textbox(page, "Specialist name")).toHaveValue("specialist-internal");
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(reloaded.locator("#agents-page-heading")).toContainText("Visible override");
    await expect(textbox(reloaded, "Name")).toHaveValue("Visible override");
    await expect(textbox(reloaded, "Specialist name")).toHaveValue("specialist-internal");
  });
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config`));
});

test("sdk/config.agents.configure.identity-validation", async ({ page, context, browser }) => {
  // Saved-detail Edit applies no such client limits: the request is sent, and a refusal keeps the draft.
  const second = await another(browser);
  try {
    const api = await openEdit(second.page, second.context);
    const long = "n".repeat(60), since = mark(api);
    await expect(textbox(second.page, "Specialist name")).not.toHaveAttribute("maxlength", "50");
    await textbox(second.page, "Specialist name").fill(long);await textbox(second.page, "Description").fill("D".repeat(501));
    api.failures.set(specialistPatch, 422);
    await saveRefused(second.page);
    await expectCalls(api, specialistPatch, 1, since);
    expect(await expectBody(api, specialistPatch, since)).toEqual({ name: long, description: "D".repeat(501) });
    await expect(main(second.page).getByRole("alert").filter({ hasText: "Couldn’t save changes. Your unsaved changes are still available." })).toBeVisible();
    await expect(textbox(second.page, "Specialist name")).toHaveValue(long);
    await expect(textbox(second.page, "Description")).toHaveValue("D".repeat(501));
    expect(api.sub.name).toBe("specialist-internal");
    // Recovery: once the backend accepts it, the same draft saves.
    api.failures.delete(specialistPatch);
    await save(second.page);expect(api.sub.name).toBe(long);
  } finally { await second.context.close(); }
});

test("sdk/config.agents.configure.main-identity", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openMain(page, context, withModels([ready, other], "model-ready"));
  for (const mode of ["read", "edit"] as const) {
    if (mode === "edit") { await enterAgentEdit(page);await expect(textbox(page, "Description")).toBeEditable(); }
    await expect(textbox(page, "Specialist name")).toHaveCount(0);
    await expect(picker(page, "Icon")).toBeEnabled();
    await expect(toggle(page, "Requires approval")).toHaveCount(0);
    await expect(main(page).getByText("Parent agents", { exact: true })).toHaveCount(0);
    // Present: description, model, reasoning, response style, memory and starting prompts.
    await expect(textbox(page, "Description")).toBeVisible();
    await expect(modelSelectionLabel(modelField(page))).toHaveText("Ready model");
    await expect(modelField(page)).toBeVisible();
    await expandStyleMemory(page);
    for (const field of ["Voice", "Style", "Verbosity"]) await expect(picker(page, field)).toBeVisible();
    await expect(toggle(page, "Auto-recall saved memories")).toBeVisible();
    await expect(toggle(page, "Auto-recall past conversations")).toBeVisible();
    await expect(page.getByRole("heading", { name: "Suggested starting prompts", exact: true })).toBeVisible();
  }
  // A main-agent save goes to the main agent's config route and carries no specialist-only field.
  const since = mark(api);
  await choose(page, "Voice", "Professional");await save(page);
  const body = await expectBody(api, rootPatch, since);
  expect(body).toEqual({ voice: "professional" });
  expect(writeSequence(api, since)).toEqual([rootPatch]);
  expect(warnings).toEqual([]);
});

// ---- P02.B · Model picker ------------------------------------------------------------------------

test("sdk/config.agents.configure.model", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEdit(page, context, withModels([ready, other], "model-ready"));
  await expect(modelSelectionLabel(modelField(page))).toHaveText("Ready model");
  const since = mark(api);
  await chooseModel(page, "Other model");
  expectNoWrites(api, since);
  // "Other model" supports only low effort, so the saved high effort is set to a supported one first.
  await choose(page, "Reasoning effort", "Low");
  await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  // The seeded temperature is reset with the switch: "Other model" supports no sampling.
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ model: "model-other", reasoning: { mode: "effort", effort: "low" }, temperature: null });
  expect(savedLlm(api).model).toBe("model-other");
  await reloadAndReadBack(page, api, async reloaded => { await expect(modelSelectionLabel(modelField(reloaded))).toHaveText("Other model"); });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.configure.default-model", async ({ browser }) => {
  // Default becomes a concrete model before it is saved: the first runtime model that can run here.
  // The user approved this first-executable fallback on 2026-11-18. Saved model-preference
  // tiers are not consulted; see PROJECT_PLAN.md, "Model Default requirement decision".
  const models = [disabledModel, locked, runtimeModel("model-first", { name: "First model" }), runtimeModel("model-second", { name: "Second model" })];
  for (const agent of ["specialist", "main"] as const) {
    const { context, page } = await another(browser);
    try {
      const prepare = (api: Api) => { withModels(models, "model-second")(api);for (const id of [specialistId, rootId]) delete (api.configs[id].llm_config as Record<string, unknown>).reasoning; };
      const api = agent === "main" ? await openMain(page, context, prepare) : await openEdit(page, context, prepare);
      if (agent === "main") await enterAgentEdit(page);
      const id = agent === "main" ? rootId : specialistId, patch = agent === "main" ? rootPatch : specialistPatch;
      const since = mark(api);
      await chooseModel(page, "Default");await save(page);
      // The concrete ID is what is persisted, never an empty or placeholder model, and never one that cannot run.
      // The seeded temperature goes with it: the resolved model supports no sampling.
      expect((await expectBody(api, patch, since)).llm_config, agent).toEqual({ model: "model-first", temperature: null });
      expect(savedLlm(api, id), agent).toEqual({ model: "model-first" });
      // Only the model catalogue was read to resolve it: no settings or scope document.
      expect(callsTo(api, /settings|effective-config/, since).map(call => call.path), agent).toEqual([]);
      await expect(modelSelectionLabel(modelField(page)), agent).toHaveText("First model");
      await reloadAndReadBack(page, api, async reloaded => { await expect(modelSelectionLabel(modelField(reloaded)), agent).toHaveText("First model"); });
    } finally { await context.close(); }
  }
});

test("sdk/config.agents.configure.unavailable-model", async ({ browser }) => {
  const cases = [
    { title: "no longer in the catalogue", saved: "model-retired", shown: "model-retired", why: "No longer in the model catalogue" },
    { title: "listed but unavailable", saved: "model-disabled", shown: "Disabled model", why: "Not enabled for this workspace" },
    { title: "listed but not accessible through the provider", saved: "model-locked", shown: "Locked model", why: "No provider key" },
  ];
  for (const item of cases) {
    const { context, page } = await another(browser);
    try {
      const api = await openEdit(page, context, withModels([ready, disabledModel, locked], item.saved));
      // The saved model stays selected; it is not swapped for an available one.
      await expect(modelSelectionLabel(modelField(page)), item.title).toHaveText(item.shown);
      // It is listed as it is, disabled, with why it cannot be used.
      await openAgentModelMenu(page, "Model");
      const current = menuChoice(page, new RegExp(`^${item.shown}`));
      await expect(current, item.title).toBeDisabled();await expect(current, item.title).toContainText(item.why);
      await dismissModelMenu(page);
      const since = mark(api);
      await choose(page, "Reasoning effort", "Low");await saveRefused(page);
      await expect(main(page).getByText("Choose an available model. The selected model isn’t available in this workspace.", { exact: true }), item.title).toBeVisible();
      expectNoWrites(api, since);
      await expect(modelSelectionLabel(modelField(page)), item.title).toHaveText(item.shown);
      await expect(modelField(page)).toContainText("Low");
      expect(savedLlm(api).model, item.title).toBe(item.saved);
      // Recovery: choosing an available model lets the same draft save.
      await chooseModel(page, "Ready model");await save(page);
      expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ model: "model-ready", reasoning: { mode: "effort", effort: "low" } });
      await expect(main(page).getByText("Choose an available model. The selected model isn’t available in this workspace.", { exact: true })).toHaveCount(0);
    } finally { await context.close(); }
  }
});

test("a disabled duplicate model includes its availability explanation", async ({ page, context }) => {
  const direct = { ...modelInfo("openai/gpt-5.4-mini", { name: "GPT-5.4 Mini" }), provider: "openai" };
  const routed = { ...modelInfo("openrouter/openai/gpt-5.4-mini", { name: "GPT-5.4 Mini", available: false }), provider: "openrouter" };
  await openEdit(page, context, withModels([direct, routed], direct.id));
  await openAgentModelMenu(page, "Model");
  const choice = page.getByRole("menuitemradio", { name: "GPT-5.4 Mini", exact: true }).last();
  await expect(choice).toBeDisabled();
  await expect(choice).toHaveAccessibleDescription(/Not enabled for this workspace/);
});

test("sdk/config.agents.configure.catalogue-unavailable", async ({ page, context, browser }) => {
  // Model information is unavailable: the save explains why, writes nothing and substitutes nothing.
  const api = await openEdit(page, context, fixture => { withModels([ready], "model-ready")(fixture);fixture.failures.set(modelsRead, 503); });
  await expect(main(page).getByRole("alert").filter({ hasText: "Models couldn’t be loaded. The current model is kept." })).toBeVisible();
  const since = mark(api);
  await choose(page, "Reasoning effort", "Low");await saveRefused(page);
  // One statement of the refusal, in the page's save alert, which leads to the field; the retry alert at the field speaks for the field.
  const refusal = main(page).getByRole("alert").filter({ hasText: "Couldn’t save changes. Models couldn’t be loaded, so the model settings can’t be saved. Try again. Your unsaved changes are still available." });
  await expect(refusal).toBeVisible();await expect(main(page).getByRole("button", { name: "Go to Model", exact: true })).toBeVisible();
  await expect(main(page).getByText("Models couldn’t be loaded, so the model settings can’t be saved. Try again.", { exact: true })).toHaveCount(0);
  await expect(modelField(page)).not.toHaveAttribute("aria-invalid", "true");
  expectNoWrites(api, since);expect(savedLlm(api)).toMatchObject({ model: "model-ready", reasoning: { mode: "effort", effort: "high" } });
  // Recovery: retry the read, then the same draft saves.
  api.failures.delete(modelsRead);
  await page.getByRole("button", { name: "Retry loading models", exact: true }).click();
  await expect(modelSelectionLabel(modelField(page))).toHaveText("Ready model");
  await save(page);
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ reasoning: { mode: "effort", effort: "low" } });

  // No executable model exists: the same block, and the inaccessible models are not used.
  const second = await another(browser);
  try {
    const none = await openEdit(second.page, second.context, withModels([disabledModel, locked], "model-disabled"));
    const from = mark(none);
    // Default has nothing to resolve to, so it is not offered.
    await openAgentModelMenu(second.page, "Model");await expect(menuChoice(second.page, /^Disabled model/)).toBeVisible();await expect(menuChoice(second.page, /^Default/)).toHaveCount(0);await dismissModelMenu(second.page);
    await choose(second.page, "Reasoning effort", "Low");await saveRefused(second.page);
    await expect(main(second.page).getByRole("alert").filter({ hasText: "No model is available in this workspace. Enable a model before saving." }).first()).toBeVisible();
    expectNoWrites(none, from);expect(savedLlm(none).model).toBe("model-disabled");
  } finally { await second.context.close(); }
});

test("sdk/config.agents.configure.model-picker.open", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEdit(page, context, withModels([ready, other, locked, disabledModel], "model-ready"));
  const model = modelField(page), since = mark(api);
  await expect(modelSelectionLabel(model)).toHaveText("Ready model");
  await expect(model).toHaveAccessibleName(/Ready model/);
  await openAgentModelMenu(page, "Model");
  // The current model and the catalogue are listed; models that cannot run stay disabled, with the reason.
  await expect(menuChoice(page, /^Ready model/)).toHaveAttribute("aria-checked", "true");
  await expect(menuChoice(page, /^Ready model/).locator("[data-acorn-model-menu-icon] use")).toHaveAttribute("href", /#openai$/);
  for (const label of ["Default", "Other model"]) await expect(menuChoice(page, new RegExp(`^${label}`))).toBeVisible();
  await expect(menuChoice(page, /^Default/).locator("[data-acorn-model-menu-icon]")).toBeHidden();
  await expect(menuChoice(page, /^Locked model/)).toBeDisabled();await expect(menuChoice(page, /^Locked model/)).toContainText("No provider key");
  await expect(menuChoice(page, /^Disabled model/)).toBeDisabled();await expect(menuChoice(page, /^Disabled model/)).toContainText("Not enabled for this workspace");
  // Filtering changes nothing until a model is chosen.
  await modelSearch(page).fill("oth");
  await expect(menuChoice(page, /^Other model/)).toBeVisible();await expect(menuChoice(page, /^Ready model/)).toHaveCount(0);
  await dismissModelMenu(page);
  await expect(modelSelectionLabel(model)).toHaveText("Ready model");await expect(status(page, "No unsaved changes")).toBeVisible();
  // A disabled model cannot be chosen.
  await openAgentModelMenu(page, "Model");
  await menuChoice(page, /^Locked model/).click({ force: true });
  await dismissModelMenu(page);await expect(modelSelectionLabel(model)).toHaveText("Ready model");await expect(status(page, "No unsaved changes")).toBeVisible();
  await chooseModel(page, "Other model");await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.configure.model-search", async ({ page, context, browser }) => {
  const api = await openEdit(page, context, withModels([ready, other, plain, wide], "model-ready"));
  const model = modelField(page), since = mark(api);
  await openAgentModelMenu(page, "Model");await modelSearch(page).fill("wide");
  await expect(menuChoice(page, /^Wide model/)).toBeVisible();await expect(page.getByRole("menuitemradio")).toHaveCount(1);
  // A query that matches nothing says so rather than showing an empty list.
  await modelSearch(page).fill("zzz");await expect(page.getByRole("menuitemradio")).toHaveCount(0);
  await expect(page.locator("p").filter({ hasText: "No matching models." })).toBeVisible();
  // Clearing the query restores every option; the draft model never changed.
  await modelSearch(page).fill("");
  for (const label of ["Default", "Ready model", "Other model", "Plain model", "Wide model"]) await expect(menuChoice(page, new RegExp(`^${label}`))).toBeVisible();
  await dismissModelMenu(page);await expect(modelSelectionLabel(model)).toHaveText("Ready model");
  await expect(status(page, "No unsaved changes")).toBeVisible();expectNoWrites(api, since);

});

// ---- P02.C · Reasoning and model switching -------------------------------------------------------

test("sdk/config.agents.configure.reasoning", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEdit(page, context, withModels([ready, wide], "model-ready"));
  // Every supported effort of two representative models is sent as chosen.
  const runs: [string, string, string][] = [["Ready model", "Low", "low"], ["Ready model", "Medium", "medium"], ["Ready model", "High", "high"], ["Wide model", "None", "none"], ["Wide model", "Minimal", "minimal"], ["Wide model", "Extra High", "xhigh"], ["Wide model", "Max", "max"]];
  // Start from Default so that every effort, including the seeded High, is a change.
  await choose(page, "Reasoning effort", "Default");await save(page);
  for (const [model, label, effort] of runs) {
    const since = mark(api);
    if (await modelSelectionLabel(modelField(page)).textContent() !== model) await chooseModel(page, model);
    await choose(page, "Reasoning effort", label);await save(page);
    await expectCalls(api, specialistPatch, 1, since);
    expect((await expectBody(api, specialistPatch, since)).llm_config, `${model} ${label}`).toEqual(effort === "none" ? { model: "model-wide", reasoning: { mode: "disabled" } } : { reasoning: { mode: "effort", effort } });
    expect(savedLlm(api).reasoning, `${model} ${label}`).toEqual(effort === "none" ? { mode: "disabled" } : { mode: "effort", effort });
  }
  // Default removes the custom effort.
  const since = mark(api);
  await choose(page, "Reasoning effort", "Default");await save(page);
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ reasoning: null });
  expect("reasoning" in savedLlm(api)).toBe(false);
  await reloadAndReadBack(page, api, async reloaded => { await expect(modelField(reloaded)).toContainText("Default"); });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.configure.unsupported-reasoning", async ({ browser }) => {
  const message = "This model doesn’t support the selected reasoning effort. Choose Default or a supported effort.";
  const pairings: [Model, string, string][] = [[other, "High", "Low"], [plain, "Low", "Default"], [wide, "Medium", "Max"]];
  for (const [model, unsupported, supported] of pairings) {
    const { context, page } = await another(browser);
    try {
      const api = await openEdit(page, context, fixture => { withModels([ready, other, plain, wide], model.id)(fixture);delete savedLlm(fixture).reasoning; });
      const since = mark(api), title = `${model.id} ${unsupported}`;
      await choose(page, "Reasoning effort", unsupported);await saveRefused(page);
      await expect(main(page).getByText(message, { exact: true }), title).toBeVisible();
      expectNoWrites(api, since);expect("reasoning" in savedLlm(api), title).toBe(false);
      await expect(modelField(page), title).toContainText(unsupported);
      // Guidance followed: Default or a supported effort saves.
      await choose(page, "Reasoning effort", supported);
      if (supported === "Default") { await expect(status(page, "No unsaved changes")).toBeVisible();expectNoWrites(api, since); }
      else { await save(page);expect((await expectBody(api, specialistPatch, since)).llm_config, title).toEqual(supported === "Max" ? { reasoning: { mode: "effort", effort: "max" } } : { reasoning: { mode: "effort", effort: "low" }, temperature: null }); }
      await expect(main(page).getByText(message, { exact: true }), title).toHaveCount(0);
    } finally { await context.close(); }
  }
});

test("sdk/config.agents.configure.model-switch", async ({ page, context, browser }) => {
  // Update: the saved agent has temperature 0.35 and high effort on a model that supports both.
  const api = await openEdit(page, context, fixture => { withModels([ready, other], "model-ready")(fixture);savedLlm(fixture).top_p = 0.9; });
  const since = mark(api);
  await chooseModel(page, "Other model");
  // Detail keeps the chosen effort; Save rejects the unsupported pairing.
  await expect(modelField(page)).toContainText("High");
  await saveRefused(page);
  await expect(main(page).getByText("This model doesn’t support the selected reasoning effort. Choose Default or a supported effort.", { exact: true })).toBeVisible();
  expectNoWrites(api, since);
  await choose(page, "Reasoning effort", "Low");await save(page);
  // Sampling the new model does not support is reset with null on update.
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ model: "model-other", reasoning: { mode: "effort", effort: "low" }, temperature: null, top_p: null });
  expect(savedLlm(api)).toEqual({ model: "model-other", reasoning: { mode: "effort", effort: "low" } });


});

test("sdk/config.agents.configure.reasoning-default", async ({ page, context }) => {
  const api = await openEdit(page, context, withModels([wide], "model-wide"));
  await expect(modelField(page)).toContainText("High");
  // Explicit None is a concrete effort, not Default.
  let since = mark(api);
  await choose(page, "Reasoning effort", "None");await save(page);
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ reasoning: { mode: "disabled" } });
  expect(savedLlm(api).reasoning).toEqual({ mode: "disabled" });
  await reloadAndReadBack(page, api, async reloaded => { await expect(modelField(reloaded)).toContainText("None"); });
  // Default clears the prior effort with a null reset and stores no override.
  await enterAgentEdit(page);since = mark(api);
  await choose(page, "Reasoning effort", "Default");await save(page);
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ reasoning: null });
  expect("reasoning" in savedLlm(api)).toBe(false);
  await reloadAndReadBack(page, api, async reloaded => { await expect(modelField(reloaded)).toContainText("Default"); });
  // With Default saved, another Config save sends no effort at all.
  await enterAgentEdit(page);since = mark(api);
  await textbox(page, "Description").fill("Default effort kept");await save(page);
  expect(await expectBody(api, specialistPatch, since)).toEqual({ description: "Default effort kept" });
});

test("sdk/config.agents.configure.reasoning-detail-model", async ({ page, context }) => {
  const api = await openEdit(page, context, fixture => { withModels([ready, plain], "model-ready")(fixture);delete savedLlm(fixture).reasoning; });
  const fixed = ["Default", "None", "Minimal", "Low", "Medium", "High", "Extra High", "Max"];
  const reasoning = modelField(page), since = mark(api);
  await openAgentModelMenu(page, "Reasoning effort");expect(await optionLabels(page)).toEqual(fixed);await dismissModelMenu(page);
  // Choosing a model with no reasoning support does not narrow the detail picker.
  await chooseModel(page, "Plain model");
  await expect(reasoning).toBeEnabled();
  await openAgentModelMenu(page, "Reasoning effort");expect(await optionLabels(page)).toEqual(fixed);
  await menuChoice(page, "High").click();
  await saveRefused(page);
  await expect(main(page).getByText("This model doesn’t support the selected reasoning effort. Choose Default or a supported effort.", { exact: true })).toBeVisible();
  // The pairing is rejected as it is: neither the model nor the effort was replaced.
  expectNoWrites(api, since);
  await expect(modelSelectionLabel(modelField(page))).toHaveText("Plain model");await expect(reasoning).toContainText("High");
  expect(savedLlm(api).model).toBe("model-ready");
});

// ---- P02.D · Response style and memory -----------------------------------------------------------

test("sdk/config.agents.configure.voice", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEdit(page, context);
  await expandStyleMemory(page);
  await expect(picker(page, "Voice")).toContainText("Friendly");
  for (const [label, value] of [["Professional", "professional"], ["Cynical", "cynical"], ["Default", "default"]] as const) {
    const since = mark(api);
    await choose(page, "Voice", label);await save(page);
    await expectCalls(api, specialistPatch, 1, since);
    expect(await expectBody(api, specialistPatch, since), label).toEqual({ voice: value });
    expect(api.configs[specialistId].voice).toBe(value);
  }
  await reloadAndReadBack(page, api, async reloaded => { await expandStyleMemory(reloaded);await expect(picker(reloaded, "Voice")).toContainText("Default"); });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.configure.style", async ({ page, context }) => {
  const api = await openEdit(page, context);
  await expandStyleMemory(page);
  await expect(picker(page, "Style")).toContainText("Balanced");
  for (const [label, value] of [["Bullet-pointed", "bullet-pointed"], ["Step-by-step", "step-by-step"], ["Narrative", "narrative"]] as const) {
    const since = mark(api);
    await choose(page, "Style", label);await save(page);
    expect(await expectBody(api, specialistPatch, since), label).toEqual({ style: value });
    expect(api.configs[specialistId].style).toBe(value);
  }
  await reloadAndReadBack(page, api, async reloaded => { await expandStyleMemory(reloaded);await expect(picker(reloaded, "Style")).toContainText("Narrative"); });
});

test("sdk/config.agents.configure.verbosity", async ({ page, context }) => {
  const api = await openEdit(page, context);
  await expandStyleMemory(page);
  await expect(picker(page, "Verbosity")).toContainText("Detailed");
  for (const [label, value] of [["Concise", "low"], ["Balanced", "medium"]] as const) {
    const since = mark(api);
    await choose(page, "Verbosity", label);await save(page);
    expect(await expectBody(api, specialistPatch, since), label).toEqual({ verbosity: value });
    expect(api.configs[specialistId].verbosity).toBe(value);
  }
  await reloadAndReadBack(page, api, async reloaded => { await expandStyleMemory(reloaded);await expect(picker(reloaded, "Verbosity")).toContainText("Balanced"); });
});

test("sdk/config.agents.configure.saved-memory", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // Seeded: saved memories on, past conversations off.
  const api = await openEdit(page, context);
  await expandStyleMemory(page);
  const saved = toggle(page, "Auto-recall saved memories"), past = toggle(page, "Auto-recall past conversations");
  await expect(saved).toBeChecked();await expect(past).not.toBeChecked();
  let since = mark(api);
  await saved.uncheck();await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  expect((await expectBody(api, specialistPatch, since)).memory_policy).toEqual(policy(false, false));
  expect(api.configs[specialistId].memory_policy).toEqual(policy(false, false));
  await reloadAndReadBack(page, api, async reloaded => { await expandStyleMemory(reloaded);await expect(toggle(reloaded, "Auto-recall saved memories")).not.toBeChecked();await expect(toggle(reloaded, "Auto-recall past conversations")).not.toBeChecked(); });
  // Back on, independently of the other toggle.
  await enterAgentEdit(page);await expandStyleMemory(page);since = mark(api);
  await toggle(page, "Auto-recall saved memories").check();await save(page);
  expect((await expectBody(api, specialistPatch, since)).memory_policy).toEqual(policy(true, false));
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.configure.past-conversations", async ({ page, context }) => {
  const api = await openEdit(page, context);
  await expandStyleMemory(page);
  const saved = toggle(page, "Auto-recall saved memories"), past = toggle(page, "Auto-recall past conversations");
  let since = mark(api);
  await past.check();await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  expect((await expectBody(api, specialistPatch, since)).memory_policy).toEqual(policy(true, true));
  await reloadAndReadBack(page, api, async reloaded => { await expandStyleMemory(reloaded);await expect(toggle(reloaded, "Auto-recall past conversations")).toBeChecked();await expect(toggle(reloaded, "Auto-recall saved memories")).toBeChecked(); });
  // The remaining combination: past conversations on with saved memories off, changed in one save.
  await enterAgentEdit(page);await expandStyleMemory(page);since = mark(api);
  await saved.uncheck();await save(page);
  expect((await expectBody(api, specialistPatch, since)).memory_policy).toEqual(policy(false, true));
  expect(api.configs[specialistId].memory_policy).toEqual(policy(false, true));
});

test("sdk/config.agents.configure.style-memory.open", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(context, page);await openSpecialist(page);
  const since = mark(api);
  for (const mode of ["read", "edit"] as const) {
    if (mode === "edit") await enterAgentEdit(page);
    await expect(styleMemory(page), mode).toHaveCount(1);
    await expandStyleMemory(page);
    await expect(picker(page, "Voice")).toContainText("Friendly");await expect(picker(page, "Style")).toContainText("Balanced");await expect(picker(page, "Verbosity")).toContainText("Detailed");
    await expect(toggle(page, "Auto-recall saved memories")).toBeChecked();await expect(toggle(page, "Auto-recall past conversations")).not.toBeChecked();
    await expect(styleMemory(page).locator("acorn-disclosure")).toHaveCount(0);
    await expect(picker(page, "Voice")).toBeVisible();
  }
  // Editing preserves the visible current value and does not write until Save.
  await choose(page, "Voice", "Quirky");
  await expect(picker(page, "Voice")).toContainText("Quirky");
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.configure.memory-preserve", async ({ page, context }) => {
  // The saved policy has keys this form does not expose: min_score 0.4, limits 8 / 3 / 1500, core flags true / false.
  const api = await openEdit(page, context);
  const before = structuredClone(api.configs[specialistId].memory_policy);
  expect(before).not.toMatchObject({ min_score: coreMemoryPolicyDefaults.min_score });
  await expandStyleMemory(page);
  // Another writer changes an unexposed key after the detail was opened; it must survive too.
  api.configs[specialistId].memory_policy.archival_limit = 12;
  const since = mark(api);
  await toggle(page, "Auto-recall past conversations").check();await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  const expected = { ...before, archival_limit: 12, conversation_auto_recall: true };
  // Core replaces the whole policy, so the complete policy is sent with only the intended change.
  expect((await expectBody(api, specialistPatch, since)).memory_policy).toEqual(expected);
  expect(api.configs[specialistId].memory_policy).toEqual(expected);
  await reloadAndReadBack(page, api, async reloaded => { await expandStyleMemory(reloaded);await expect(toggle(reloaded, "Auto-recall past conversations")).toBeChecked();await expect(toggle(reloaded, "Auto-recall saved memories")).toBeChecked(); });
  expect(api.configs[specialistId].memory_policy).toEqual(expected);
});

// ---- P02.E · Dispatch approval -------------------------------------------------------------------

test("sdk/config.agents.configure.dispatch-approval", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  const api = await openEdit(page, context);
  const approval = toggle(page, "Requires approval");
  await expect(approval).not.toBeChecked();
  let since = mark(api);
  await approval.check();expectNoWrites(api, since);await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  expect(await expectBody(api, specialistPatch, since)).toEqual({ require_approval: true });
  expect(api.configs[specialistId].require_approval).toBe(true);
  await reloadAndReadBack(page, api, async reloaded => { await expect(toggle(reloaded, "Requires approval")).toBeChecked(); });
  await enterAgentEdit(page);since = mark(api);
  await toggle(page, "Requires approval").uncheck();await save(page);
  expect(await expectBody(api, specialistPatch, since)).toEqual({ require_approval: false });
  // The main agent has no delegation-approval setting.
  const second = await another(browser);
  try {
    await openMain(second.page, second.context);
    await expect(toggle(second.page, "Requires approval")).toHaveCount(0);
    await enterAgentEdit(second.page);await expect(textbox(second.page, "Description")).toBeEditable();
    await expect(toggle(second.page, "Requires approval")).toHaveCount(0);
  } finally { await second.context.close(); }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.configure.approval-distinction", async ({ page, context }) => {
  const api = await openEdit(page, context);
  // The dispatch flag is labeled as approval for handing work to this specialist, and points to where tool approval lives.
  const approval = toggle(page, "Requires approval");
  await expect(approval).toBeVisible();
  await expect(main(page).getByText("Ask for approval before another agent hands work to this specialist. Approval for individual tools is set on Tools.", { exact: true })).toBeVisible();
  const since = mark(api);
  await approval.check();await save(page);
  // Saved as its own policy: one specialist update with the dispatch flag and no tool-approval override.
  const body = await expectBody(api, specialistPatch, since);
  expect(body).toEqual({ require_approval: true });expect("tool_approval_overrides" in body).toBe(false);
  expect(writeSequence(api, since)).toEqual([specialistPatch]);
  expect(callsTo(api, /\/tools\//, since).filter(call => call.method !== "GET")).toHaveLength(0);
  // The Tools section does not carry the dispatch flag, so neither control stands in for the other.
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: /^Tools/ }).click();
  await expect(page).toHaveURL(new RegExp(`${agentsPath}/${specialistId}/tools`));
  await expect(page.getByRole("heading", { name: "Tools", exact: true, level: 3 })).toBeVisible();
  await expect(toggle(page, "Requires approval")).toHaveCount(0);
});

// ---- Review round 1 (PR #29): regressions and seams. Not Behavior IDs, so not titled `sdk/`. ---------

/** Saves, lets the PATCH land, then makes the saved voice differ from what was sent before the answer arrives. */
async function saveWithVoiceNotApplied(page: Page, api: Api) {
  const hold = api.hold(specialistPatch, { when: "after" });
  await saveChanges(page).click();
  await hold.held;api.configs[specialistId].voice = "friendly" as never;hold.release();
  // Part of the save is shown as saved and the rest as still unsaved; it is not reported as nothing saved.
  const alert = main(page).getByRole("alert").filter({ hasText: "Saved part of Config." });
  await expect(alert).toBeVisible();await expect(alert).toContainText("Not saved: Response settings.");
  await expect(main(page).getByRole("alert").filter({ hasText: "Your changes weren’t saved" })).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // Something was saved, so it is a warning, and the field that was not saved says so.
  await expect(alert.locator("xpath=ancestor::acorn-inline-alert")).toHaveAttribute("tone", "warning");
  await expect(picker(page, "Voice")).toHaveAttribute("aria-invalid", "true");
  await expect(main(page).getByText("Not saved. Save again to retry.", { exact: true })).toHaveCount(1);
  // A partial save is not a saved confirmation.
  await expect(main(page).getByText("Changes saved.", { exact: true })).toHaveCount(0);
}
/** The second Save after a partly reflected one: it sends only what is still unsaved. */
async function saveAgain(page: Page, api: Api) {
  const since = mark(api);
  await saveChanges(page).click();await expectSavedAndRead(page);
  await expect(main(page).getByText("Not saved. Save again to retry.", { exact: true })).toHaveCount(0);
  await expect(main(page).getByText("Changes saved.", { exact: true })).toBeVisible();
  await expectCalls(api, specialistPatch, 1, since);
  expect(await expectBody(api, specialistPatch, since)).toEqual({ voice: "quirky" });
  expect(api.configs[specialistId].voice).toBe("quirky");
}
test("p02/a second Save after a partly reflected save keeps the approval that was saved", async ({ page, context }) => {
  const api = await openEdit(page, context);
  const since = mark(api);
  await toggle(page, "Requires approval").check();
  await expandStyleMemory(page);await choose(page, "Voice", "Quirky");
  await saveWithVoiceNotApplied(page, api);
  expect(await expectBody(api, specialistPatch, since)).toEqual({ require_approval: true, voice: "quirky" });
  await saveAgain(page, api);
  expect(api.configs[specialistId].require_approval).toBe(true);await expect(toggle(page, "Requires approval")).toBeChecked();
  await reloadAndReadBack(page, api, async reloaded => { await expect(toggle(reloaded, "Requires approval")).toBeChecked(); });
});
test("p02/a second Save after a partly reflected save keeps the recall flags that were saved", async ({ page, context }) => {
  const api = await openEdit(page, context, fixture => { Object.assign(fixture.configs[specialistId].memory_policy, { archival_auto_recall: false, conversation_auto_recall: false }); });
  const since = mark(api);
  await expandStyleMemory(page);
  await toggle(page, "Auto-recall saved memories").check();await toggle(page, "Auto-recall past conversations").check();
  await choose(page, "Voice", "Quirky");
  await saveWithVoiceNotApplied(page, api);
  expect(await expectBody(api, specialistPatch, since)).toEqual({ memory_policy: policy(true, true), voice: "quirky" });
  await saveAgain(page, api);
  expect(api.configs[specialistId].memory_policy).toEqual(policy(true, true));
  await expect(toggle(page, "Auto-recall saved memories")).toBeChecked();await expect(toggle(page, "Auto-recall past conversations")).toBeChecked();
});
test("p02/a second Save after a partly reflected save keeps the model that was saved and still saves", async ({ page, context }) => {
  const api = await openEdit(page, context, withModels([ready, other], "model-ready"));
  const since = mark(api);
  await chooseModel(page, "Other model");await choose(page, "Reasoning effort", "Low");
  await expandStyleMemory(page);await choose(page, "Voice", "Quirky");
  await saveWithVoiceNotApplied(page, api);
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ model: "model-other", reasoning: { mode: "effort", effort: "low" }, temperature: null });
  await saveAgain(page, api);
  expect(savedLlm(api)).toEqual({ model: "model-other", reasoning: { mode: "effort", effort: "low" } });await expect(modelSelectionLabel(modelField(page))).toHaveText("Other model");
  // Later saves are not blocked either.
  const later = mark(api);
  await enterAgentEdit(page);await textbox(page, "Description").fill("Saved after the retry");await save(page);
  expect(await expectBody(api, specialistPatch, later)).toEqual({ description: "Saved after the retry" });
});

test("p02/a blank specialist name is refused on its field, and a trailing space is not kept", async ({ page, context }) => {
  const api = await openEdit(page, context);
  const name = textbox(page, "Specialist name"), since = mark(api);
  await name.fill("   ");await saveRefused(page);
  await expect(main(page).getByText("Enter a specialist name.", { exact: true })).toBeVisible();
  await expect(name).toHaveAttribute("aria-invalid", "true");
  await expect(main(page).getByRole("alert").filter({ hasText: "Couldn’t save changes. Enter a specialist name. Your unsaved changes are still available." })).toBeVisible();
  expectNoWrites(api, since);expect(api.sub.name).toBe("specialist-internal");
  // Recovery, with a trailing space: the trimmed name is saved and the field shows what was saved.
  await name.fill("renamed-specialist  ");await save(page);
  expect(await expectBody(api, specialistPatch, since)).toEqual({ name: "renamed-specialist" });
  await expect(name).toHaveValue("renamed-specialist");
  await expect(main(page).getByText("Enter a specialist name.", { exact: true })).toHaveCount(0);
  // A trailing-space-only edit changes nothing: no request, and the spaces do not stay in the field.
  const again = mark(api);
  await name.fill("renamed-specialist   ");await saveChanges(page).click();
  await expectSavedAndRead(page);await expect(name).toHaveValue("renamed-specialist");
  expectNoWrites(api, again);
});

test("p02/Config composes scene sections into one form in the saved order", async ({ page, context }) => {
  await connect(context, page);await openSpecialist(page);
  const form = page.locator('#agent-config-form');
  await expect(form).toHaveCount(1);await expect(form.locator('form')).toHaveCount(0);
  const order = await form.evaluate(root => {
    const model = root.querySelector('#agent-config-model-form')!, settings = root.querySelector('#agent-config-settings-form')!, slot = root.querySelector('[data-config-scene-units]')!;
    return Boolean(model.compareDocumentPosition(slot) & Node.DOCUMENT_POSITION_FOLLOWING) && Boolean(slot.compareDocumentPosition(settings) & Node.DOCUMENT_POSITION_FOLLOWING);
  });
  expect(order).toBe(true);
});

test("p02/a failed save is a critical alert in view from wherever Save was pressed", { tag: '@viewport-matrix' }, async ({ page, context }) => {
  for (const size of viewportValues([{ width: 1280, height: 720 }, { width: 390, height: 844 }], value => value.width)) {
    await page.setViewportSize(size);
    const { api } = await connect(context, page);await openSpecialist(page);await enterAgentEdit(page);
    api.failures.set(specialistPatch, 422);
    // The last control on the page, far below the notices.
    await expandStyleMemory(page);
    const last = toggle(page, "Auto-recall past conversations");
    await last.scrollIntoViewIfNeeded();await last.check();
    await expect(last).toBeInViewport({ ratio: 1 });
    await saveChanges(page).click();
    const alert = main(page).getByRole("alert").filter({ hasText: "Couldn’t save changes. Your unsaved changes are still available." });
    await expect(alert, `${size.width}px`).toBeInViewport({ ratio: 1 });
    // The page goes back to its heading: "Config" stays in view above the alert, which is not flush under the header.
    const heading = main(page).getByRole("heading", { name: "Agent Settings", exact: true, level: 2 });
    await expect(heading, `${size.width}px`).toBeInViewport({ ratio: 1 });
    expect((await alert.boundingBox())!.y, `${size.width}px`).toBeGreaterThan((await heading.boundingBox())!.y + (await heading.boundingBox())!.height);
    await expect(alert.locator("xpath=ancestor::acorn-inline-alert"), `${size.width}px`).toHaveAttribute("tone", "critical");
    await context.clearCookies();await page.goto("about:blank");
  }
});

// ---- Design review round 2 ------------------------------------------------------------------------
test("p02/a failed models read never shows the raw model ID, and a refused save says so once and leads to the field", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, fixture => { withModels([ready], "model-ready")(fixture);fixture.failures.set(modelsRead, 503); });
  await openSpecialist(page);
  // Read mode, then edit mode: a neutral label, never the ID.
  await expect(modelSelectionLabel(modelField(page))).toHaveText("Current model (name unavailable)");
  await expect(main(page).getByText("model-ready").filter({ visible: true })).toHaveCount(0);
  await enterAgentEdit(page);
  await expect(modelSelectionLabel(modelField(page))).toHaveText("Current model (name unavailable)");
  await expect(main(page).getByText("model-ready").filter({ visible: true })).toHaveCount(0);
  await choose(page, "Reasoning effort", "Low");
  await expandStyleMemory(page);await toggle(page, "Auto-recall past conversations").scrollIntoViewIfNeeded();
  const since = mark(api);
  await saveRefused(page);
  // Two messages, not three: the page's save alert, and the retry alert that owns the field.
  await expect(main(page).getByRole("alert")).toHaveCount(2);
  await expect(main(page).getByRole("alert").filter({ hasText: "Models couldn’t be loaded. The current model is kept." })).toBeVisible();
  await expect(main(page).getByText(/first available workspace model/).filter({ visible: true })).toHaveCount(0);
  await main(page).getByRole("button", { name: "Go to Model", exact: true }).click();
  // The field is centred, so the retry alert under it is in view with it.
  await expect(modelField(page)).toBeFocused();await expect(modelField(page)).toBeInViewport({ ratio: 1 });
  await expect(main(page).getByRole("button", { name: "Retry loading models", exact: true })).toBeInViewport({ ratio: 1 });
  expectNoWrites(api, since);
});
test("p02/one model picker shows the saved model and reasoning together", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  await connect(context, page, undefined, withModels([ready, other], "model-ready"));await openSpecialist(page);
  const group = main(page).getByRole("group", { name: "Model and reasoning", exact: true });
  await expect(group.getByRole("button", { name: /^Model:.*Ready model.*High/ })).toHaveCount(1);
  await expect(main(page).getByRole("combobox", { name: "Reasoning effort", exact: true })).toHaveCount(0);
  await chooseModel(page, "Default");
  expect(warnings).toEqual([]);
});

test("p02/Config fields share presentation across generated and direct controls", { tag: '@viewport-matrix' }, async ({ page, context }) => {
  await connect(context, page, undefined, withModels([ready, other], "model-ready"));
  await openSpecialist(page);
  await expect(page.locator("#agent-config-form [data-acorn-field-icon] svg")).toHaveCount(0);
  await page.mouse.move(0, 0);
  const form = page.locator("#agent-config-form");
  await expect(form).toHaveAttribute("data-acorn-field-layout", "horizontal");
  await expect(form.locator("acorn-content-section[layout=split]")).toHaveCount(0);
  const controls = [
    textbox(page, "Name"),
    textbox(page, "Description"),
    main(page).getByRole("combobox", { name: "Parent agents", exact: true }),
    textbox(page, "Child agents"),
    textbox(page, "Temperature"),
    toggle(page, "Require JSON responses"),
  ];
  await expect(controls[0]).toHaveAccessibleDescription("Shown when people choose this agent.");
  await expect(controls[4]).toHaveAccessibleDescription(/Lower values give more focused replies/);
  await expect(controls[5]).toHaveAccessibleDescription(/Replies are JSON/);

  for (const viewport of viewportValues([{ width: 1440, height: 1000 }, { width: 390, height: 844 }], value => value.width)) {
    await page.setViewportSize(viewport);
    for (const theme of ["light", "dark"]) {
      await page.locator("html").evaluate((root, theme) => { root.dataset.theme = theme; }, theme);
      const fields = await Promise.all(controls.map(control => control.evaluate(node => {
        const field = node.closest("acorn-form-field, [data-acorn-configuration-boolean]")!;
        const label = field.querySelector("label")!;
        const help = field.querySelector("small")!;
        const frame = node.closest("acorn-combobox")?.querySelector("[data-acorn-combobox-control]") ?? node;
        const typography = (element: Element) => {
          const { color, fontSize, fontWeight, lineHeight } = getComputedStyle(element);
          return { color, fontSize, fontWeight, lineHeight };
        };
        const box = frame.getBoundingClientRect();
        const labelBox = label.getBoundingClientRect();
        const fieldBox = field.getBoundingClientRect();
        const helpBox = help.hidden ? null : help.getBoundingClientRect();
        const labelText = label.querySelector("[data-acorn-configuration-boolean-label]");
        const labelTextBox = labelText?.getBoundingClientRect() ?? labelBox;
        const frameStyle = getComputedStyle(frame);
        const borderStyle = frame !== node && !frame.matches("button") ? getComputedStyle(frame, "::before") : frameStyle;
        return {
          label: typography(label),
          help: helpBox ? typography(help) : null,
          control: {
            fontSize: getComputedStyle(node).fontSize,
            radius: frameStyle.borderRadius,
            shadow: frameStyle.boxShadow,
            borderColor: borderStyle.borderInlineStartColor,
            borderWidth: borderStyle.borderInlineStartWidth,
          },
          labelGap: helpBox ? helpBox.top - (labelText && getComputedStyle(label).display === "grid" ? labelTextBox.bottom : labelBox.bottom) : null,
          controlGap: box.top - (helpBox?.bottom ?? labelBox.bottom),
          beside: box.left > labelBox.left + 1,
          fieldRight: fieldBox.right,
          box: { x: box.x, top: box.top, right: box.right, bottom: box.bottom, height: box.height },
          fieldTop: fieldBox.top,
          fieldBottom: fieldBox.bottom,
        };
      })));
      const jsonMode = fields.pop()!;
      const [name, description, parent, child, model] = fields;
      const at = `${theme}, ${viewport.width}px`;
      for (const [index, field] of fields.entries()) {
        expect(field.label, `${at}, field ${index + 1} label`).toEqual(model.label);
        expect(field.label.fontSize, at).toBe("14px");
        if (field.help) {
          expect(field.help, `${at}, field ${index + 1} help`).toEqual(model.help);
          expect(field.help.fontSize, at).toBe("14px");
          expect(field.help.lineHeight, at).toBe(field.label.lineHeight);
          expect(field.labelGap, `${at}, field ${index + 1} label gap`).toBe(2);
        }
        expect(field.control, `${at}, field ${index + 1} control`).toEqual(name.control);
        const beside = viewport.width > 600 && (index === 0 || index >= 4);
        expect(field.beside, `${at}, field ${index + 1} layout`).toBe(beside);
        if (beside) expect(field.box.right, at).toBeCloseTo(field.fieldRight);
        else expect(field.controlGap, `${at}, field ${index + 1} control gap`).toBeCloseTo(8);
        expect(field.box.right, at).toBeLessThanOrEqual(viewport.width);
      }
      expect(description.box.right, at).toBeCloseTo(description.fieldRight);
      expect(name.box.height, at).toBe(40);
      expect(model.box.height, at).toBeCloseTo(name.box.height);
      const cardRowGap = 16 + 1 + 16;
      expect(description.fieldTop - name.fieldBottom, at).toBeCloseTo(cardRowGap);
      expect(child.fieldTop - parent.fieldBottom, at).toBeCloseTo(cardRowGap);
      expect(jsonMode.label, at).toEqual(model.label);
      expect(jsonMode.help, at).toEqual(model.help);
      expect(jsonMode.labelGap, at).toBe(2);
      if (viewport.width > 600) expect(jsonMode.box.right, at).toBeCloseTo(jsonMode.fieldRight);
    }
  }
});

test("p02/a saved agent immediately says when no model can run", async ({ page, context }) => {
  await connect(context, page, undefined, withModels([disabledModel, locked], "model-disabled"));await openSpecialist(page);
  const statement = main(page).getByText("No model can run in this workspace yet, so model and reasoning changes can’t be saved. Ask a workspace admin to enable a model.", { exact: true });
  await expect(modelSelectionLabel(modelField(page))).toHaveText("Disabled model");await expect(statement).toBeVisible();
  await enterAgentEdit(page);
  await expect(statement).toBeVisible();
  await openAgentModelMenu(page, "Model");
  await expect(menuChoice(page, /^Default/)).toHaveCount(0);
});
test("p02/a confirmed save is said on the page until the next change", async ({ page, context }) => {
  const api = await openEdit(page, context);
  const saved = main(page).getByText("Changes saved.", { exact: true });
  await expect(saved).toHaveCount(0);
  await textbox(page, "Description").fill("A saved description");await saveChanges(page).click();await expectSavedAndRead(page);
  await expect(saved).toBeVisible();expect(api.configs[specialistId].description).toBe("A saved description");
  await enterAgentEdit(page);await textbox(page, "Description").fill("Another change");
  await expect(saved).toHaveCount(0);
  // It belongs to the section it was said on, and is not an alert.
  await saveChanges(page).click();await expectSavedAndRead(page);await expect(saved).toBeVisible();await expect(main(page).getByRole("alert")).toHaveCount(0);
  await page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: /^Tools/ }).click();
  await expect(saved).toHaveCount(0);
  await page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: /^Agent Settings/ }).click();
  await expect(textbox(page, "Description")).toHaveValue("Another change");await expect(saved).toHaveCount(0);
});

// ---- Adversarial re-check (N3, N5) ----------------------------------------------------------------
test("p02/after a partly reflected save, undoing what was not saved leaves nothing unsaved", async ({ page, context }) => {
  // N3: the model and approval were saved by the first Save. The form's own copy of them must follow the
  // saved detail, or it reads as an edit that no control can undo.
  const api = await openEdit(page, context, withModels([ready, other], "model-ready"));
  await chooseModel(page, "Other model");await choose(page, "Reasoning effort", "Low");await toggle(page, "Requires approval").check();
  await expandStyleMemory(page);await choose(page, "Voice", "Quirky");
  await saveWithVoiceNotApplied(page, api);
  const since = mark(api);
  await choose(page, "Voice", "Friendly");
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(saveChanges(page)).toBeDisabled();
  expectNoWrites(api, since);
});

// ---- Design review round 3 ------------------------------------------------------------------------
test("p02/Go to opens Config from another section, and focuses the refused field", async ({ page, context }) => {
  const api = await openEdit(page, context, withModels([ready, other], "model-other"));
  const sections = page.getByRole("navigation", { name: "Agent sections" }), since = mark(api);
  // A blank specialist name, saved from Tools.
  await textbox(page, "Specialist name").fill("   ");
  await sections.getByRole("link", { name: /^Tools/ }).click();await expect(sections.getByRole("link", { name: /^Tools/ })).toHaveAttribute("aria-current", "page");
  await saveRefused(page);
  await main(page).getByRole("button", { name: "Go to Specialist name", exact: true }).click();
  await expect(sections.getByRole("link", { name: /^Agent Settings/ })).toHaveAttribute("aria-current", "page");
  await expect(textbox(page, "Specialist name")).toBeFocused();await expect(textbox(page, "Specialist name")).toBeInViewport({ ratio: 1 });
  // An effort the model lacks: Go to lands on the Reasoning effort control, not its hidden native select.
  await textbox(page, "Specialist name").fill("specialist-internal");
  await choose(page, "Reasoning effort", "Medium");await expandStyleMemory(page);await toggle(page, "Auto-recall past conversations").scrollIntoViewIfNeeded();
  await saveRefused(page);
  await main(page).getByRole("button", { name: "Go to Reasoning effort", exact: true }).click();
  const effort = modelField(page);
  await expect(effort).toBeFocused();await expect(effort).toBeInViewport({ ratio: 1 });
  expectNoWrites(api, since);
});
test("p02/after a partial save the Model that was not saved is marked, and a mark goes when its field is edited", async ({ page, context }) => {
  const api = await openEdit(page, context, withModels([ready, other], "model-ready"));
  await chooseModel(page, "Other model");await choose(page, "Reasoning effort", "Low");await expandStyleMemory(page);await choose(page, "Voice", "Quirky");
  const mark2 = main(page).getByText("Not saved. Save again to retry.", { exact: true });
  // The voice and the effort land; the model does not.
  const hold = api.hold(specialistPatch, { when: "after" });
  await saveChanges(page).click();
  await hold.held;savedLlm(api).model = "model-ready";hold.release();
  await expect(main(page).getByRole("alert").filter({ hasText: "Saved part of Config." })).toBeVisible();
  await expect(mark2).toHaveCount(1);await expect(modelField(page)).toHaveAttribute("aria-invalid", "true");await expect(picker(page, "Voice")).not.toHaveAttribute("aria-invalid", "true");
  await expect(main(page).getByText("Changes saved.", { exact: true })).toHaveCount(0);
  // Editing the marked field removes its mark.
  await chooseModel(page, "Ready model");
  await expect(mark2).toHaveCount(0);await expect(modelField(page)).not.toHaveAttribute("aria-invalid", "true");
});

test("p02/choosing a model closes the menu and returns focus", async ({ page, context }) => {
  await openEdit(page, context, withModels([ready, wide], "model-ready"));
  await chooseModel(page, "Wide model");
  await expect(modelField(page)).toBeFocused();
});

test("Reply behavior changes save on the agent and survive a reload", async ({ page, context }) => {
  const api = await openEdit(page, context);
  await expandStyleMemory(page);
  const label = "Reply behavior";
  await expect(picker(page, label)).toContainText("Respond when relevant");
  for (const [choice, mode] of [["Always respond", "always"], ["Only when mentioned", "mentions_only"]] as const) {
    const since = mark(api);
    await choose(page, label, choice);
    await save(page);
    await expectCalls(api, specialistPatch, 1, since);
    expect(await expectBody(api, specialistPatch, since)).toEqual({ reply_mode: mode });
  }
  await reloadAndReadBack(page, api, async reloaded => {
    await expandStyleMemory(reloaded);
    await expect(picker(reloaded, label)).toContainText("Only when mentioned");
  });
});
