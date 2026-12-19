import { agentModelPicker, chooseAgentModelSetting } from "./helpers";
import { enterAgentEdit } from "../agent-edit-actions";
import { grantAccessToken } from "../auth0-fixture";
import type { BrowserContext, Page } from "@playwright/test";
import { acornWarnings, agentsReady, connect, expect, expectBody, expectCalls, expectNoWrites, expectSavedAndEditAgain, mark, openSpecialist, reloadAndReadBack, rootId, specialistId, test, wirePaths } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { setCreationModels } from "../../fixtures/sdk/create";
import { runtimeModel } from "../../fixtures/sdk/config";

// P02 · The saved agent's Config page in the order and with the model settings of the snc-spa agent
// details: temperature beside the model, and an Advanced model settings section. Settings sections are
// always open here (main dropped collapsible groups), so the section is found as a named region.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// Local results only; not connected verification.

type Api = SdkApiFixture;
const specialistPatch = `PATCH ${wirePaths.specialist}`;
const rootPatch = `PATCH ${wirePaths.root}`;

const main = (page: Page) => page.getByRole("main");
const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const saveChanges = (page: Page) => page.getByRole("button", { name: "Save changes", exact: true });
const status = (page: Page, text: "Unsaved changes" | "No unsaved changes") => main(page).getByText(text, { exact: true });
const textbox = (page: Page, name: string) => page.getByRole("textbox", { name, exact: true });
const advanced = (page: Page) => main(page).getByRole("region", { name: "Advanced model settings", exact: true });
async function expandAdvanced(page: Page) {
  await expect(advanced(page), "the Advanced model settings section exists").toHaveCount(1);
  await expect(advanced(page).getByRole("textbox", { name: "Maximum output tokens", exact: true })).toBeVisible();
}
async function save(page: Page) { await saveChanges(page).click();await expectSavedAndEditAgain(page); }
async function saveRefused(page: Page) { await saveChanges(page).click();await expect(status(page, "Unsaved changes")).toBeVisible();await expect(saveChanges(page)).toBeEnabled(); }

const ready = runtimeModel("model-ready", { name: "Ready model", efforts: ["low", "medium", "high"], sampling: ["temperature", "top_p", "frequency_penalty", "presence_penalty"] });
const narrow = runtimeModel("model-narrow", { name: "Narrow model", efforts: ["low", "medium", "high"], sampling: [] });
const savedLlm = (api: Api, id = specialistId) => api.configs[id].llm_config as Record<string, unknown>;
/** Seeds the runtime models and the saved model settings of the specialist and the main agent. */
const seeded = (model: string, settings: Record<string, unknown> = {}) => (api: Api) => {
  setCreationModels(api.state, [ready, narrow] as never);
  for (const id of [specialistId, rootId]) {
    const llm = api.configs[id].llm_config as Record<string, unknown>;
    for (const key of ["temperature", "max_tokens", "top_p", "frequency_penalty", "presence_penalty"]) delete llm[key];
    Object.assign(llm, { model }, settings);
  }
};
async function openEdit(page: Page, context: BrowserContext, prepare?: (api: Api) => void) {
  const { api } = await connect(context, page, undefined, prepare);
  await openSpecialist(page);await enterAgentEdit(page);
  await expect(textbox(page, "Description")).toBeEditable();
  return api;
}

test("p02/Config follows the snc-spa order: identity, parents, model, response format, approval, style, advanced, prompts", async ({ page, context }) => {
  await connect(context, page, undefined, seeded("model-ready"));await openSpecialist(page);
  await expect(textbox(page, "Temperature")).toBeVisible();
  // Each landmark is found by role or text and placed by where it is drawn.
  const heading = (name: string) => main(page).getByRole("heading", { name, exact: true });
  const summary = heading;
  const landmarks: [string, ReturnType<typeof heading>][] = [
    ["Description", textbox(page, "Description")], ["Agent relationships", heading("Agent relationships")], ["Model settings", heading("Model settings")],
    ["Model and reasoning", agentModelPicker(page)], ["Temperature", textbox(page, "Temperature")],
    ["Response format", heading("Response format")], ["Requires approval", main(page).getByText("Requires approval", { exact: true }).first()],
    ["Response style and memory", summary("Response style and memory")], ["Advanced model settings", summary("Advanced model settings")],
    ["Suggested starting prompts", heading("Suggested starting prompts")], ["Delete agent", heading("Delete agent")],
  ];
  const placed: [string, number][] = [];
  for (const [name, locator] of landmarks) {
    await expect(locator, name).toHaveCount(1);
    const top = await locator.evaluate(element => element.getBoundingClientRect().top + (document.scrollingElement?.scrollTop ?? 0));
    placed.push([name, top]);
  }
  expect([...placed].sort((a, b) => a[1] - b[1]).map(([name]) => name)).toEqual(landmarks.map(([name]) => name));
  await expect(main(page).getByText("Review drafted answers", { exact: true })).toHaveCount(0);
});

test("p02/a read-only viewer can inspect agent settings without exposing editing controls", async ({ page, context }) => {
  grantAccessToken(context, { scope: "openid profile email", permissions: ["agentflow:conversations"] });
  const { api } = await connect(context, page, undefined, seeded(""));
  await openSpecialist(page);
  await expect(textbox(page, "Description")).toBeVisible();
  await expect(textbox(page, "Description")).not.toBeEditable();
  const modelSection = main(page).getByRole("group", { name: "Model settings", exact: true });
  const model = modelSection.getByRole("combobox", { name: "Model and reasoning", exact: true });
  await expect(model).toContainText("Default ·");
  await expect(model).toHaveAttribute("aria-readonly", "true");
  await model.press("Enter");
  await expect(page.getByRole("menuitemradio")).toHaveCount(0);
  await expect(agentModelPicker(page)).toHaveCount(0);
  await expect(main(page).getByRole("heading", { name: "Response format", exact: true })).toBeVisible();
  await expect(main(page).getByText("Review drafted answers", { exact: true })).toHaveCount(0);
  await expect(saveChanges(page)).toHaveCount(0);
  expectNoWrites(api);
});

test("p02/temperature is shown beside the model, saved through the agent update and read back", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await openEdit(page, context, seeded("model-ready", { temperature: 0.35 }));
  await expect(textbox(page, "Temperature")).toHaveValue("0.35");
  const since = mark(api);
  await textbox(page, "Temperature").fill("0.7");
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ temperature: 0.7 });
  expect(savedLlm(api).temperature).toBe(0.7);
  await reloadAndReadBack(page, api, async reloaded => { await expect(textbox(reloaded, "Temperature")).toHaveValue("0.7"); });

  // Clearing the field removes the saved value: the model's own default applies.
  await enterAgentEdit(page);
  const cleared = mark(api);
  await textbox(page, "Temperature").fill("");await save(page);
  expect((await expectBody(api, specialistPatch, cleared)).llm_config).toEqual({ temperature: null });
  expect("temperature" in savedLlm(api)).toBe(false);
  expect(warnings).toEqual([]);
});

test("p02/a temperature outside 0 to 2, or one that is not a number, is refused on its field and nothing is sent", async ({ page, context }) => {
  const api = await openEdit(page, context, seeded("model-ready"));
  const message = "Enter a temperature from 0 to 2, or leave it blank to use the model’s default.";
  for (const value of ["2.5", "-1", "warm"]) {
    const since = mark(api);
    await textbox(page, "Temperature").fill(value);await saveRefused(page);
    await expect(main(page).getByText(message, { exact: true }).first(), value).toBeVisible();
    expectNoWrites(api, since);
  }
  const since = mark(api);
  await textbox(page, "Temperature").fill("1.2");await save(page);
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ temperature: 1.2 });
  await expect(main(page).getByText(message, { exact: true })).toHaveCount(0);
});

test("p02/Advanced model settings is its own section, and saves output tokens, top P and the two penalties", async ({ page, context }) => {
  const api = await openEdit(page, context, seeded("model-ready", { max_tokens: 1024 }));
  await expect(advanced(page)).toHaveCount(1);
  await expect(advanced(page).locator("acorn-disclosure")).toHaveCount(0);
  await expandAdvanced(page);
  await expect(textbox(page, "Maximum output tokens")).toHaveValue("1024");
  for (const name of ["Top P", "Frequency penalty", "Presence penalty"]) await expect(textbox(page, name)).toHaveValue("");
  const since = mark(api);
  await textbox(page, "Maximum output tokens").fill("2048");
  await textbox(page, "Top P").fill("0.9");
  await textbox(page, "Frequency penalty").fill("-0.5");
  await textbox(page, "Presence penalty").fill("1.5");
  await save(page);
  await expectCalls(api, specialistPatch, 1, since);
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ max_tokens: 2048, top_p: 0.9, frequency_penalty: -0.5, presence_penalty: 1.5 });
  expect(savedLlm(api)).toMatchObject({ max_tokens: 2048, top_p: 0.9, frequency_penalty: -0.5, presence_penalty: 1.5 });
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(advanced(reloaded)).toHaveCount(1);
    await expect(textbox(reloaded, "Maximum output tokens")).toHaveValue("2048");
    await expect(textbox(reloaded, "Top P")).toHaveValue("0.9");
    await expect(textbox(reloaded, "Frequency penalty")).toHaveValue("-0.5");
    await expect(textbox(reloaded, "Presence penalty")).toHaveValue("1.5");
  });
});

test("p02/an advanced value out of range is refused on its field and nothing is sent", async ({ page, context }) => {
  const api = await openEdit(page, context, seeded("model-ready"));
  await expandAdvanced(page);
  const cases: [string, string, string][] = [
    ["Maximum output tokens", "0", "Enter a whole number of 1 or more for maximum output tokens, or leave it blank."],
    ["Maximum output tokens", "12.5", "Enter a whole number of 1 or more for maximum output tokens, or leave it blank."],
    ["Top P", "1.5", "Enter a top P from 0 to 1, or leave it blank."],
    ["Frequency penalty", "3", "Enter a frequency penalty from -2 to 2, or leave it blank."],
    ["Presence penalty", "-2.1", "Enter a presence penalty from -2 to 2, or leave it blank."],
  ];
  for (const [field, value, message] of cases) {
    const since = mark(api);
    await textbox(page, field).fill(value);await saveRefused(page);
    await expect(main(page).getByText(message, { exact: true }).first(), `${field} ${value}`).toBeVisible();
    expectNoWrites(api, since);
    await textbox(page, field).fill("");
    await expect(status(page, "No unsaved changes")).toBeVisible();
  }
});

test("p02/a sampling value the chosen model does not support is refused, and switching model resets the saved ones", async ({ page, context }) => {
  const api = await openEdit(page, context, seeded("model-narrow"));
  const message = "This model doesn’t support temperature. Clear it or choose another model.";
  const since = mark(api);
  await textbox(page, "Temperature").fill("0.5");await saveRefused(page);
  await expect(main(page).getByText(message, { exact: true }).first()).toBeVisible();
  expectNoWrites(api, since);
  // Maximum output tokens is not a sampling setting: every model takes it.
  await textbox(page, "Temperature").fill("");
  await expandAdvanced(page);
  await textbox(page, "Maximum output tokens").fill("512");await save(page);
  expect((await expectBody(api, specialistPatch, since)).llm_config).toEqual({ max_tokens: 512 });

  // A model that supports sampling takes the value; going back to one that does not resets it.
  const supported = mark(api);
  await chooseAgentModelSetting(page, "Model", "Ready model");
  await textbox(page, "Temperature").fill("0.5");await save(page);
  expect((await expectBody(api, specialistPatch, supported)).llm_config).toEqual({ model: "model-ready", temperature: 0.5 });
  const back = mark(api);
  await chooseAgentModelSetting(page, "Model", "Narrow model");
  await save(page);
  expect((await expectBody(api, specialistPatch, back)).llm_config).toEqual({ model: "model-narrow", temperature: null });
  await expect(textbox(page, "Temperature")).toHaveValue("");
  expect(savedLlm(api)).toEqual(expect.objectContaining({ model: "model-narrow", max_tokens: 512 }));
  expect("temperature" in savedLlm(api)).toBe(false);
});

test("p02/the main agent saves temperature and advanced settings through its own update", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, seeded("model-ready"));
  await agentsReady(page);await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await enterAgentEdit(page);
  await expect(textbox(page, "Temperature")).toBeEditable();
  const since = mark(api);
  await textbox(page, "Temperature").fill("0.2");
  await expandAdvanced(page);
  await textbox(page, "Top P").fill("0.8");
  await save(page);
  await expectCalls(api, rootPatch, 1, since);
  expect((await expectBody(api, rootPatch, since)).llm_config).toEqual({ temperature: 0.2, top_p: 0.8 });
  expect(savedLlm(api, rootId)).toMatchObject({ temperature: 0.2, top_p: 0.8 });
});

for (const unapplied of ["voice", "max_tokens"] as const) {
  test(`p02/partial-save recovery adopts a model-cleared temperature and preserves unsaved ${unapplied}`, async ({ page, context }) => {
    const api = await openEdit(page, context, seeded("model-ready", { temperature: 0.5, max_tokens: 1024 }));
    await chooseAgentModelSetting(page, "Model", "Narrow model");
    await expandAdvanced(page);
    await textbox(page, "Maximum output tokens").fill("2048");
    const voice = page.getByRole("combobox", { name: "Voice", exact: true });
    await voice.click();await page.getByRole("option", { name: "Quirky", exact: true }).click();
    const since = mark(api), hold = api.hold(specialistPatch, { when: "after" });
    await saveChanges(page).click();await hold.held;
    // A confirming read independently reports one requested change missing, while the model
    // and its unsupported-sampling reset landed. These remain synthetic Core responses.
    if (unapplied === "voice") api.configs[specialistId].voice = "friendly" as never;
    else savedLlm(api).max_tokens = 1024;
    hold.release();
    await expect(main(page).getByRole("alert").filter({ hasText: "Saved part of Config." })).toBeVisible();
    await expectCalls(api, specialistPatch, 1, since);
    expect(savedLlm(api)).toMatchObject({ model: "model-narrow", max_tokens: unapplied === "max_tokens" ? 1024 : 2048 });
    expect("temperature" in savedLlm(api)).toBe(false);
    await expect(textbox(page, "Temperature")).toHaveValue("");
    await expect(textbox(page, "Maximum output tokens")).toHaveValue("2048");
    const reverting = mark(api);
    if (unapplied === "voice") {
      await voice.click();await page.getByRole("option", { name: "Friendly", exact: true }).click();
    } else await textbox(page, "Maximum output tokens").fill("1024");
    await expect(status(page, "No unsaved changes")).toBeVisible();
    await expect(saveChanges(page)).toBeDisabled();
    expectNoWrites(api, reverting);
  });
}
