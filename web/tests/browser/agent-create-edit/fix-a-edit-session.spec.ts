import { agentModelPicker, chooseAgentModelSetting, modelSelectionLabel } from "./helpers";
import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import type { BrowserContext, Page } from "@playwright/test";
import { callsTo, connect, expect, expectNoWrites, expectSavedAndRead, mark, openSpecialist, specialistId, test, wirePaths, writeSequence } from "./helpers";
import type { DetailSection, SdkApiFixture } from "./helpers";
import { setCreationModels } from "../../fixtures/sdk/create";
import { runtimeModel } from "../../fixtures/sdk/config";
import { aggregateSaveSteps } from "../../fixtures/sdk/aggregate-save";
import { instructionsBlock, instructionsSavedElsewhere } from "../../fixtures/sdk/instructions";
import { builderBlock, seedBuilderPrompt } from "../../fixtures/sdk/prompt-builder";

// Fix A · the saved agent's edit session, the aggregate Save and the host page.
// Regression tests for the issues listed in docs/workflows/scenes/fix-a-report.md. They are not
// Behavior IDs, so none is titled `sdk/`. Every test drives the real app and installed SDK against the
// synthetic Auth0 and Core boundaries. Local results only; not connected verification.

type Api = SdkApiFixture;
const prompts = `${wirePaths.specialist}/prompt-blocks`;
const putPrompt = `PUT ${prompts}`, patch = `PATCH ${wirePaths.specialist}`;
const step = aggregateSaveSteps(wirePaths.specialist);
const nameRequired = "Enter an agent name in Config. Nothing was saved. Your unsaved changes are still available.";
const saved = { text: "Authoritative saved instructions.", description: "Authoritative saved description", blocks: ["instructions", "tone", "account_context"] };
const catalog = () => [
  instructionsBlock(saved.text),
  builderBlock("tone", "conversation_context", { label: "Tone", description: "How the agent sounds", body: "Be concise and warm." }),
  builderBlock("account_context", "conversation_context", { label: "Account context", description: "Facts about the account", body: "The account is on the Pro plan." }),
  builderBlock("escalation", "conversation_context", { label: "Escalation steps", description: "When to hand over to a person", body: "Escalate refund requests over $500." }),
];
const ready = runtimeModel("model-ready", { name: "Ready model", efforts: ["low", "medium", "high"], sampling: ["temperature", "top_p"] });
const plain = runtimeModel("model-plain", { name: "Plain model", efforts: null, sampling: [] });
/** The builder prompt, the runtime models and, when given, the specialist's saved model. */
const seed = (model?: string) => (api: Api) => {
  seedBuilderPrompt(api.state, specialistId, { blocks: catalog(), blockIds: saved.blocks });
  setCreationModels(api.state, [ready, plain] as never);
  if (model) { const llm = api.configs[specialistId].llm_config as Record<string, unknown>;llm.model = model;delete llm.reasoning; }
};

// ---- Landmarks ---------------------------------------------------------------------------------
const main = (page: Page) => page.getByRole("main");
const header = (page: Page) => page.locator("acorn-surface-header.agents-detail-header");
const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const cancelButton = (page: Page) => header(page).getByRole("button", { name: "Cancel", exact: true });
const saveAll = (page: Page) => header(page).getByRole("button", { name: "Save changes", exact: true });
const status = (page: Page, text: "Unsaved changes" | "No unsaved changes") => main(page).getByText(text, { exact: true });
const alerts = (page: Page) => main(page).getByRole("alert");
const description = (page: Page) => page.getByRole("textbox", { name: "Description", exact: true });
const nameField = (page: Page) => page.getByRole("textbox", { name: "Name", exact: true });
const box = (page: Page) => page.getByRole("textbox", { name: "Agent instructions", exact: true });
const picker = (page: Page, name: string) => page.getByRole("combobox", { name, exact: true });
const option = (page: Page, name: string | RegExp) => page.getByRole("option", { name, exact: typeof name === "string" });
const notSaved = (page: Page) => main(page).getByText("Not saved. Save again to retry.", { exact: true });
const styleMemory = (page: Page) => main(page).getByRole("region", { name: "Response style and memory", exact: true });
async function choose(page: Page, field: string, label: string) { if (field === "Reasoning effort") { await chooseAgentModelSetting(page, field, label);return; } await picker(page, field).click();await option(page, label).click();await expect(picker(page, field)).toContainText(label); }
async function chooseModel(page: Page, label: string) { await chooseAgentModelSetting(page, "Model", label);await expect(modelSelectionLabel(agentModelPicker(page))).toHaveText(label); }
async function expandStyleMemory(page: Page) { await expect(styleMemory(page)).toBeVisible();await expect(picker(page, "Voice")).toBeVisible(); }
async function goSection(page: Page, section: DetailSection) {
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator(`a[href$="/${section}"], a[href*="/${section}?"]`).click();
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/${section}(\\?|$)`));
}
/** Console warnings a test must not produce: Acorn diagnostics and Vue warnings. */
function warningsOf(page: Page) {
  const warnings: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && (message.text().includes("acorn-") || message.text().includes("[Vue warn]"))) warnings.push(message.text()); });
  return warnings;
}
/** The seeded specialist, open and in Edit. */
async function begin(context: BrowserContext, page: Page, section: DetailSection = "config", prepare: (api: Api) => void = seed()) {
  const warnings = warningsOf(page);
  const { api } = await connect(context, page, undefined, prepare);await openSpecialist(page, section);
  await enterAgentEdit(page);await expect(cancelButton(page)).toBeVisible();
  return { api, warnings };
}

// ---- 1 · Reasoning effort the model lacks, and the "Not saved" mark ------------------------------

test("fix-a/an effort the model lacks refuses the whole Save before any section is written", async ({ page, context }) => {
  // The saved model has no reasoning effort settings. Edit keeps the fixed effort list (rows
  // `configure.unsupported-reasoning` and `configure.reasoning-detail-model`), so the pairing can be chosen.
  const { api, warnings } = await begin(context, page, "config", seed("model-plain"));
  const message = "This model doesn’t support the selected reasoning effort. Choose Default or a supported effort.";
  await choose(page, "Reasoning effort", "High");
  await expect(main(page).getByText(message, { exact: true })).toBeVisible();
  await goSection(page, "instructions");await box(page).fill("Answer in two short paragraphs.");
  const since = mark(api);
  await saveAll(page).click();
  // Refused where Save was pressed, naming the field, with nothing written in any section.
  await expect(alerts(page)).toHaveText([`Couldn’t save changes. ${message} Your unsaved changes are still available.`]);
  await expect(status(page, "Unsaved changes")).toBeVisible();await expect(saveAll(page)).toBeEnabled();
  expectNoWrites(api, since);
  // Pressing again unchanged is refused the same way: still nothing written.
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText([`Couldn’t save changes. ${message} Your unsaved changes are still available.`]);
  expectNoWrites(api, since);
  // "Go to" leads to the control, which states the reason.
  await main(page).getByRole("button", { name: "Go to Reasoning effort", exact: true }).click();
  await expect(agentModelPicker(page)).toBeFocused();
  await expect(main(page).getByText(message, { exact: true })).toBeVisible();
  // Guidance followed: the refusal's cause is gone, so its alert goes without waiting for the next Save.
  await choose(page, "Reasoning effort", "Default");
  await expect(alerts(page)).toHaveCount(0);await expect(main(page).getByText(message, { exact: true })).toHaveCount(0);
  // The whole Save goes through: Instructions, then nothing else (Config has no change left).
  await saveAll(page).click();await expectSavedAndRead(page);
  expect(writeSequence(api, since)).toEqual([putPrompt]);
  expect(callsTo(api, patch, since)).toEqual([]);
  expect(warnings).toEqual([]);
});

test("fix-a/changing the model re-validates the chosen effort before Save", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page, "config", seed("model-ready"));
  const message = "This model doesn’t support the selected reasoning effort. Choose Default or a supported effort.";
  await choose(page, "Reasoning effort", "High");
  await expect(main(page).getByText(message, { exact: true })).toHaveCount(0);
  // The same effort on a model without effort settings is flagged at once, and Save refuses it with nothing sent.
  await chooseModel(page, "Plain model");
  await expect(main(page).getByText(message, { exact: true })).toBeVisible();
  const since = mark(api);
  await saveAll(page).click();
  await expect(alerts(page).filter({ hasText: "Couldn’t save changes." })).toBeVisible();
  expectNoWrites(api, since);
  // Back on a model that has the effort, the flag goes and the Save is one request.
  await chooseModel(page, "Ready model");
  await expect(main(page).getByText(message, { exact: true })).toHaveCount(0);
  await saveAll(page).click();await expectSavedAndRead(page);
  expect(writeSequence(api, since)).toEqual([patch]);
  expect(warnings).toEqual([]);
});

test("fix-a/the Not saved mark is on every unsaved Config field or on none", async ({ page, context, browser }) => {
  // None: Instructions was saved and the server refused Config as a whole. Every Config change is
  // equally unsaved, so the page's alert says so and no single field is singled out.
  const first = await begin(context, page, "config", seed("model-ready"));
  // Save is pressed on Config itself, so the form is on screen when the outcome arrives (review: the mutant at the `within` check).
  await goSection(page, "instructions");await box(page).fill("Answer in two short paragraphs.");
  await goSection(page, "config");
  await description(page).fill("Handles billing questions");await expandStyleMemory(page);await choose(page, "Voice", "Quirky");
  first.api.failNth(patch, 1, 422);
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText(["Saved Instructions. Couldn’t save Config; those changes are still available. Save again to retry."]);
  await expandStyleMemory(page);
  await expect(picker(page, "Voice")).toContainText("Quirky");await expect(description(page)).toHaveValue("Handles billing questions");
  await expect(notSaved(page)).toHaveCount(0);
  await expect(picker(page, "Voice")).not.toHaveAttribute("aria-invalid", "true");
  expect(first.warnings).toEqual([]);

  // Every: one Config save landed the voice and not the description. The field that was not saved is
  // marked whether it is one of the generated settings or the form's own Description.
  const other = await browser.newContext({ baseURL: test.info().project.use.baseURL }), second = await other.newPage();
  const { api, warnings } = await begin(other, second, "config", seed("model-ready"));
  await description(second).fill("Handles billing questions");await expandStyleMemory(second);await choose(second, "Voice", "Quirky");
  const hold = api.hold(patch, { when: "after" });
  await saveAll(second).click();
  await hold.held;api.configs[specialistId].description = "Changed by someone else";hold.release();
  const alert = alerts(second).filter({ hasText: "Saved part of Config." });
  await expect(alert).toContainText("Not saved: Description.");
  await expect(notSaved(second)).toHaveCount(1);
  await expect(description(second)).toHaveAttribute("aria-invalid", "true");
  await expect(picker(second, "Voice")).not.toHaveAttribute("aria-invalid", "true");
  // The mark is the session's, not the form's: it is still there after another section and back (review F6).
  await goSection(second, "tools");await goSection(second, "config");
  await expect(notSaved(second)).toHaveCount(1);await expect(description(second)).toHaveAttribute("aria-invalid", "true");
  // Editing the marked field removes its mark, and it stays removed after another round trip.
  await description(second).fill("Handles billing and refunds");
  await expect(notSaved(second)).toHaveCount(0);
  await goSection(second, "tools");await goSection(second, "config");
  await expect(notSaved(second)).toHaveCount(0);
  expect(warnings).toEqual([]);
  await other.close();

  // Save pressed from another section: the form was not on screen when the outcome arrived, and is marked when the user comes to it.
  const third = await browser.newContext({ baseURL: test.info().project.use.baseURL }), page3 = await third.newPage();
  const away = await begin(third, page3, "config", seed("model-ready"));
  await description(page3).fill("Handles billing questions");await expandStyleMemory(page3);await choose(page3, "Voice", "Quirky");
  await goSection(page3, "tools");
  const held = away.api.hold(patch, { when: "after" });
  await saveAll(page3).click();
  await held.held;away.api.configs[specialistId].description = "Changed by someone else";held.release();
  await expect(alerts(page3).filter({ hasText: "Saved part of Config." })).toContainText("Not saved: Description.");
  await goSection(page3, "config");
  await expect(notSaved(page3)).toHaveCount(1);await expect(description(page3)).toHaveAttribute("aria-invalid", "true");
  expect(away.warnings).toEqual([]);
  await third.close();
});

test("fix-a/a refused effort stays refused until the effort or the model changes, whatever else is edited", async ({ page, context }) => {
  const { warnings } = await begin(context, page, "config", seed("model-plain"));
  const message = "This model doesn’t support the selected reasoning effort. Choose Default or a supported effort.";
  const refusal = `Couldn’t save changes. ${message} Your unsaved changes are still available.`;
  await choose(page, "Reasoning effort", "High");
  await goSection(page, "tools");
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText([refusal]);
  // Another field of the form is edited: the effort is as unsupported as before, so the alert and the field's message stay (review F4).
  await goSection(page, "config");
  await page.getByRole("textbox", { name: "Specialist name", exact: true }).fill("renamed-specialist");
  await description(page).fill("Handles billing questions");
  await expect(alerts(page)).toHaveText([refusal]);await expect(main(page).getByText(message, { exact: true })).toBeVisible();
  await expect(agentModelPicker(page)).toHaveAccessibleErrorMessage(message);
  await goSection(page, "tools");
  await expect(alerts(page)).toHaveText([refusal]);
  await expect(main(page).getByRole("button", { name: "Go to Reasoning effort", exact: true })).toBeVisible();
  // The model changes: the pairing that was refused is gone, and so is its alert.
  await goSection(page, "config");
  await chooseModel(page, "Ready model");
  await expect(alerts(page)).toHaveCount(0);await expect(main(page).getByText(message, { exact: true })).toHaveCount(0);
  await goSection(page, "tools");
  await expect(alerts(page)).toHaveCount(0);
  expect(warnings).toEqual([]);
});

// ---- 6, 7 · The refusal alert: gone when its cause is fixed, and said again on every refused press ----

test("fix-a/a blank Name refused from another section: the alert is announced on each press and goes when the name is fixed", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  const since = mark(api);
  await nameField(page).fill("   ");
  await goSection(page, "tools");
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText([nameRequired]);
  // The same refusal again is a new alert, so it is announced again; an unchanged node would say nothing.
  await alerts(page).evaluate(element => { (element as HTMLElement).dataset.seen = "before"; });
  await main(page).evaluate(element => { element.querySelector("acorn-main-content")?.scrollTo?.({ top: 0 }); });
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText([nameRequired]);await expect(alerts(page)).not.toHaveAttribute("data-seen", "before");
  await expect(alerts(page)).toBeInViewport();
  // On Config the field states the reason. Once the name is valid, nothing still says it is missing: here or back on Tools.
  await goSection(page, "config");
  await expect(main(page).getByText("Enter an agent name.", { exact: true })).toBeVisible();
  await nameField(page).fill("Billing specialist");
  await expect(main(page).getByText("Enter an agent name.", { exact: true })).toHaveCount(0);
  await goSection(page, "tools");
  await expect(alerts(page)).toHaveCount(0);
  await expect(main(page).getByRole("button", { name: "Go to Name", exact: true })).toHaveCount(0);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

// ---- 8 · Cancel says which draft it dropped beside an unconfirmed Prompt Builder save -------------

test("fix-a/Cancel after an unconfirmed Prompt Builder save names the instruction text it discards", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page, "instructions");
  // Prompt Builder and the text are unsaved; Config is not.
  await page.getByRole("button", { name: "Open Prompt Builder", exact: true }).click();
  const library = page.getByRole("dialog", { name: "Prompt Builder", exact: true }).getByRole("region", { name: "Block library", exact: true });
  await library.getByRole("checkbox", { name: "Escalation steps", exact: true }).check();
  await page.getByRole("button", { name: "Back to Block Preview", exact: true }).click();
  await box(page).fill("Answer in two short paragraphs.");
  // The builder's write is accepted and its confirming read fails: the text is never sent.
  api.failAfter({ write: step.builder, read: step.promptRead });
  const since = mark(api);
  await saveAll(page).click();
  await expect(alerts(page)).toHaveCount(1);
  expect(writeSequence(api, since)).toEqual([putPrompt]);
  await cancelButton(page).click();
  await expectAgentReadState(page);
  // The read-back's finding, and the draft this Cancel dropped: the text was never saved and is gone.
  await expect(main(page).getByText("Your earlier save was applied. Your unsaved Instructions changes were discarded.", { exact: true })).toBeVisible();
  expect(writeSequence(api, since)).toEqual([putPrompt]);
  expect(api.state.prompts.get(specialistId)!.blocks.find(block => block.id === "instructions")?.body).toBe(saved.text);
  expect(warnings).toEqual([]);
});

// ---- 10 · Save changes during an Instructions conflict: the reason stands for as long as it is unavailable ----

/** Text and Config unsaved, the saved instructions changed elsewhere, and a Save changes pressed on Config that found it. */
async function conflict(context: BrowserContext, page: Page) {
  const started = await begin(context, page, "instructions");
  await box(page).fill("My conflicting draft.");
  await goSection(page, "config");await description(page).fill("Handles billing questions");
  instructionsSavedElsewhere(started.api.state.prompts.get(specialistId)!, "Text saved by someone else.");
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText(["The saved instructions changed after you started editing. Reload instructions before saving. Nothing was saved. Your unsaved changes are still available."]);
  await expect(saveAll(page)).toBeDisabled();
  return started;
}
const blockedReason = "Save changes is unavailable: the saved instructions changed after you started editing. Reload instructions before saving.";
const reloadInstructions = (page: Page) => page.getByRole("button", { name: "Reload instructions", exact: true });

test("fix-a/during a conflict a section Save does not take away why Save changes is unavailable", async ({ page, context }) => {
  const { api, warnings } = await conflict(context, page);
  const goTo = main(page).getByRole("button", { name: "Go to Instructions", exact: true });
  // The refusal is found by P09's pre-save check, and is said on every section, not only where Save was pressed.
  await goSection(page, "tools");
  await expect(alerts(page)).toHaveText(["The saved instructions changed after you started editing. Reload instructions before saving. Nothing was saved. Your unsaved changes are still available."]);
  await goSection(page, "config");
  // Save config is its own command and succeeds. What it saved is said as that, not as the page's changes being saved.
  const since = mark(api);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(header(page).getByText("Config saved.", { exact: true })).toBeVisible();
  await expect(main(page).getByText("Changes saved.", { exact: true })).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expect(writeSequence(api, since)).toEqual([patch]);
  // Save changes is still unavailable, and the page still says why, with the way forward, on Config and on Tools.
  for (const section of ["config", "tools"] as const) {
    await goSection(page, section);
    await expect(saveAll(page)).toBeDisabled();
    await expect(saveAll(page)).toHaveAccessibleDescription(blockedReason);
    await expect(main(page).locator("acorn-inline-alert").filter({ hasText: blockedReason })).toHaveCount(1);
    // Said once on the page; the button carries the same words only as its description.
    await expect(main(page).getByText("the saved instructions changed after you started editing", { exact: false })).toHaveCount(1);
    await expect(goTo).toBeVisible();
  }
  // The way forward leads to Reload instructions. On Instructions the conflict has its one owner there, and the button is still described.
  await goTo.click();
  await expect(reloadInstructions(page)).toBeFocused();
  await expect(main(page).locator("acorn-inline-alert").filter({ hasText: blockedReason })).toHaveCount(0);
  await expect(saveAll(page)).toHaveAccessibleDescription(blockedReason);
  // Settled: the reason goes everywhere and Save changes is plain again.
  await reloadInstructions(page).click();
  await expect(box(page)).toHaveValue("Text saved by someone else.");
  await goSection(page, "config");
  await expect(page.getByText("the saved instructions changed", { exact: false })).toHaveCount(0);
  await expect(saveAll(page)).toHaveAccessibleDescription("");
  expect(warnings).toEqual([]);
});

test("fix-a/once the conflicting text is put back, Save changes is offered, nothing says to reload, and it saves and ends Edit", async ({ page, context }) => {
  const { api, warnings } = await conflict(context, page);
  // The text is put back to what was saved when Edit began: nothing of the user's conflicts any more.
  await goSection(page, "instructions");await box(page).fill(saved.text);
  await expect(saveAll(page)).toBeEnabled();await expect(saveAll(page)).toHaveAccessibleDescription("");
  // The alert that told the user to reload goes exactly when Save is offered again, on every section (review N2).
  for (const section of ["config", "tools"] as const) {
    await goSection(page, section);
    await expect(page.getByText("Reload instructions before saving.", { exact: false })).toHaveCount(0);
    await expect(alerts(page)).toHaveCount(0);await expect(main(page).locator("acorn-inline-alert")).toHaveCount(0);
  }
  // Typed again it is blocked again, with the reason; put back, free again.
  await goSection(page, "instructions");await box(page).fill("My conflicting draft.");
  await expect(saveAll(page)).toBeDisabled();await expect(saveAll(page)).toHaveAccessibleDescription(blockedReason);
  await box(page).fill(saved.text);
  await expect(saveAll(page)).toBeEnabled();
  // Save changes writes Config, which is all the user changed. The other admin's text is not theirs to save or to lose:
  // the page is fully saved, says so once, and Edit ends (row save-done).
  await goSection(page, "config");
  const since = mark(api);
  await saveAll(page).click();await expectSavedAndRead(page);
  expect(writeSequence(api, since)).toEqual([patch]);
  await expect(header(page).getByText("Changes saved.", { exact: true })).toBeVisible();
  await expect(main(page).getByText("Unsaved changes", { exact: true })).toHaveCount(0);
  expect(api.state.prompts.get(specialistId)!.blocks.find(block => block.id === "instructions")?.body).toBe("Text saved by someone else.");
  expect(api.configs[specialistId].description).toBe("Handles billing questions");
  expect(warnings).toEqual([]);
});

test("fix-a/instructions saved by someone else under an untouched draft are not the user's unsaved change", async ({ page, context }) => {
  // Only Config is edited. Another admin saves the instructions meanwhile. (Review N2; the same on the base.)
  const { api, warnings } = await begin(context, page);
  await description(page).fill("Handles billing questions");
  instructionsSavedElsewhere(api.state.prompts.get(specialistId)!, "Text saved by someone else.");
  const since = mark(api);
  await saveAll(page).click();await expectSavedAndRead(page);
  // One write, for what the user changed. Nothing is left unsaved, so Edit ends and the page says so once.
  expect(writeSequence(api, since)).toEqual([patch]);
  await expect(header(page).getByText("Changes saved.", { exact: true })).toBeVisible();
  await expect(main(page).getByText("Unsaved changes", { exact: true })).toHaveCount(0);await expect(alerts(page)).toHaveCount(0);
  expect(api.state.prompts.get(specialistId)!.blocks.find(block => block.id === "instructions")?.body).toBe("Text saved by someone else.");
  // The page shows the other admin's text, and a new Edit starts from it with nothing unsaved and no conflict.
  await goSection(page, "instructions");
  await enterAgentEdit(page);
  await expect(box(page)).toHaveValue("Text saved by someone else.");
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(saveAll(page)).toBeDisabled();
  await expect(reloadInstructions(page)).toHaveCount(0);
  // A draft the user did type is still theirs: a later change elsewhere is a conflict, not a silent replacement.
  await box(page).fill("My own draft.");
  instructionsSavedElsewhere(api.state.prompts.get(specialistId)!, "Changed again elsewhere.");
  const again = mark(api);
  await saveAll(page).click();
  await expect(reloadInstructions(page)).toBeVisible();
  await expect(box(page)).toHaveValue("My own draft.");
  expectNoWrites(api, again);
  expect(warnings).toEqual([]);
});

test("fix-a/a conflict that outlives Cancel blocks the next Edit, and another failure beside it does not hide the reason", async ({ page, context }) => {
  const { api, warnings } = await conflict(context, page);
  // A Config save that fails for a reason of its own: its alert and the standing reason are both there, each once.
  api.failNth(step.config, 1, 422);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(alerts(page)).toHaveText(["Couldn’t save changes. Your unsaved changes are still available."]);
  await expect(main(page).locator("acorn-inline-alert").filter({ hasText: blockedReason })).toHaveCount(1);
  await expect(main(page).getByRole("button", { name: "Go to Instructions", exact: true })).toBeVisible();
  // Cancel drops the draft, and the read that would settle the conflict fails: the conflict still stands in the next Edit.
  api.failures.set(`GET ${prompts}`, 503);
  await cancelButton(page).click();await expectAgentReadState(page);
  await enterAgentEdit(page);await expect(cancelButton(page)).toBeVisible();
  await goSection(page, "instructions");await box(page).fill("A new draft over the same conflict.");
  await expect(saveAll(page)).toBeDisabled();
  await expect(saveAll(page)).toHaveAccessibleDescription(blockedReason);
  api.failures.delete(`GET ${prompts}`);
  expect(warnings.filter(text => !text.includes("503"))).toEqual([]);
});

test("fix-a/a section Save that leaves other sections unsaved is said and announced as what it saved", async ({ page, context }) => {
  const { warnings } = await begin(context, page, "instructions");
  await box(page).fill("Two short paragraphs.");
  await goSection(page, "config");await description(page).fill("Handles billing questions");
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(header(page).getByText("Config saved.", { exact: true })).toBeVisible();
  // Announced as that too, not as the page's changes being saved (review N1).
  await expect(page.getByRole("status").filter({ hasText: "Config saved." })).toHaveCount(1);
  await expect(page.getByRole("status").filter({ hasText: "Changes saved" })).toHaveCount(0);
  await expect(main(page).getByText("Changes saved.", { exact: true })).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // It goes when Config is edited again, although the page was unsaved all along.
  await description(page).fill("Handles billing and refunds");
  await expect(header(page).getByText("Config saved.", { exact: true })).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expect(warnings).toEqual([]);
});

// ---- 12, 13 · Focus: a pending section Save, the leave dialog's Save, and where focus lands after it ----

test("fix-a/a pending section Save keeps focus on its button and cannot be started twice", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  const saveConfig = page.getByRole("button", { name: "Save config", exact: true });
  await description(page).fill("Handles billing questions");
  const held = api.hold(step.config), since = mark(api);
  await saveConfig.click();await held.held;
  // Busy and unavailable by Acorn's loading state, not natively disabled: focus stays where the user pressed.
  await expect(saveConfig).toBeFocused();
  await expect(saveConfig).toHaveAttribute("aria-busy", "true");await expect(saveConfig).toHaveAttribute("aria-disabled", "true");
  await expect(saveConfig).toHaveJSProperty("disabled", false);
  // The other commands are unavailable meanwhile, and a second press starts nothing.
  await expect(saveAll(page)).toBeDisabled();await expect(cancelButton(page)).toBeDisabled();
  await saveConfig.press("Enter");await saveConfig.click({ force: true });
  held.release();
  await expect(main(page).getByText("Changes saved.", { exact: true })).toBeVisible();
  expect(writeSequence(api, since)).toEqual([patch]);
  await expect(saveConfig).toHaveCount(0);
  await expect(main(page).locator('input[name="name"]')).toBeFocused();
  // A refused section Save gives the button back with focus still on it.
  await description(page).fill("Refused once");
  api.failNth(step.config, 1, 422);
  await saveConfig.click();
  await expect(alerts(page)).toHaveText(["Couldn’t save changes. Your unsaved changes are still available."]);
  await expect(saveConfig).toBeEnabled();await expect(saveConfig).toBeFocused();
  expect(warnings).toEqual([]);
});

test("fix-a/the leave dialog's Save keeps focus while pending, and focus lands on the destination afterwards", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  const dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true }), dialogSave = dialog.getByRole("button", { name: "Save changes", exact: true });
  await description(page).fill("Handles billing questions");
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(dialog).toBeVisible();
  const held = api.hold(step.config), since = mark(api);
  await dialogSave.click();await held.held;
  await expect(dialogSave).toBeFocused();
  await expect(dialogSave).toHaveAttribute("aria-busy", "true");await expect(dialogSave).toHaveAttribute("aria-disabled", "true");
  await expect(dialogSave).toHaveJSProperty("disabled", false);
  await expect(dialog.getByRole("button", { name: "Discard changes", exact: true })).toBeDisabled();await expect(dialog.getByRole("button", { name: "Close dialog", exact: true })).toBeDisabled();
  await page.keyboard.press("Escape");await expect(dialog).toBeVisible();
  await dialogSave.press("Enter");
  held.release();
  // Saved once, the dialog closes and the list opens with focus on its heading: not on the page, and not on something left behind.
  await expect(page).toHaveURL(/\/configuration\/agents(\?|$)/);
  await expect(dialog).toBeHidden();
  await expect(page.getByRole("heading", { name: "Agents", exact: true, level: 1 })).toBeFocused();
  expect(writeSequence(api, since)).toEqual([patch]);
  // The same from browser Back, and when the Save is refused the button is usable again with focus on it.
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
  await enterAgentEdit(page);await description(page).fill("Refused once");
  api.failNth(step.config, 1, 422);
  // A Save refused on the page says so on the page. The dialog opened next does not repeat it: one owner per message (review F7).
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText(["Couldn’t save changes. Your unsaved changes are still available."]);
  api.failNth(step.config, 1, 422);
  await page.goBack();
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("alert")).toHaveCount(0);await expect(dialog).not.toContainText("Couldn’t save changes.");
  // The dialog's own Save failing is the dialog's to say.
  await dialogSave.click();
  await expect(dialog.getByRole("alert")).toHaveText("Couldn’t save changes. Your unsaved changes are still available.");
  await expect(dialogSave).toBeEnabled();await expect(dialogSave).toBeFocused();
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(alerts(page)).toHaveCount(0);
  api.failNth(step.config, 1, 422);
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText(["Couldn’t save changes. Your unsaved changes are still available."]);
  await page.goBack();
  await expect(dialog).toBeVisible();await expect(dialog.getByRole("alert")).toHaveCount(0);
  await dialogSave.click();
  await expect(page).toHaveURL(/\/configuration\/agents(\?|$)/);
  await expect(page.getByRole("heading", { name: "Agents", exact: true, level: 1 })).toBeFocused();
  expect(warnings).toEqual([]);
});

test("fix-a/a refusal that names a field, raised by the leave dialog's Save, stays on the page after closing", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page, "config", seed("model-plain"));
  const message = "This model doesn’t support the selected reasoning effort. Choose Default or a supported effort.";
  const dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  await choose(page, "Reasoning effort", "High");
  const since = mark(api);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(dialog.getByRole("alert")).toHaveText(`Couldn’t save changes. ${message} Your unsaved changes are still available.`);
  // The effort is as unsupported as before the dialog: its alert and the way to the field stay (review N5).
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(alerts(page)).toHaveText([`Couldn’t save changes. ${message} Your unsaved changes are still available.`]);
  await expect(main(page).getByRole("button", { name: "Go to Reasoning effort", exact: true })).toBeVisible();
  await choose(page, "Reasoning effort", "Default");
  await expect(alerts(page)).toHaveCount(0);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

// ---- 4 · "Changes saved." where the user is ------------------------------------------------------

test("fix-a/Changes saved is in view after a Save pressed far down the page, and the page does not jump to the top", async ({ page, context }) => {
  await page.setViewportSize({ width: 1280, height: 560 });
  const { warnings } = await begin(context, page);
  const sectionHeading = main(page).getByRole("heading", { name: "Agent Settings", exact: true, level: 2 });
  // Change the last setting of the form, well below the fold.
  await expandStyleMemory(page);
  const recall = page.getByRole("switch", { name: "Auto-recall past conversations", exact: true });
  await recall.scrollIntoViewIfNeeded();await recall.click();
  await expect(sectionHeading).not.toBeInViewport();
  await saveAll(page).click();await expectSavedAndRead(page);
  // Said once, in view, without taking the user back to the top of the page.
  const notice = main(page).getByText("Changes saved.", { exact: true });
  await expect(notice).toHaveCount(1);await expect(notice).toBeInViewport({ ratio: 1 });
  await expect(sectionHeading).not.toBeInViewport();
  // It is announced once: the polite status carries it, and the visible text is not a second live region.
  await expect(page.getByRole("status").filter({ hasText: "Changes saved and confirmed by AgentFlow." })).toHaveCount(1);
  await expect(notice.locator("xpath=ancestor-or-self::*[@role='status' or @role='alert' or @aria-live]")).toHaveCount(0);
  // It goes with the next Edit.
  await enterAgentEdit(page);
  await expect(notice).toHaveCount(0);await expect(status(page, "No unsaved changes")).toBeVisible();
  // A section Save pressed far down the page is confirmed in the same place, beside the edit status, and Edit stays open (review F3).
  await expandStyleMemory(page);
  await recall.scrollIntoViewIfNeeded();await recall.click();
  await expect(sectionHeading).not.toBeInViewport();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(notice).toHaveCount(1);await expect(notice).toBeInViewport({ ratio: 1 });
  await expect(header(page).getByText("Changes saved.", { exact: true })).toBeVisible();
  await expect(status(page, "No unsaved changes")).toBeInViewport({ ratio: 1 });
  await expect(sectionHeading).not.toBeInViewport();
  await expect(page.getByRole("status").filter({ hasText: "Changes saved" })).toHaveCount(1);
  await expect(cancelButton(page)).toBeVisible();
  // It goes when that section is edited again.
  await recall.click();
  await expect(notice).toHaveCount(0);
  expect(warnings).toEqual([]);
});

// ---- 11, 19 · The edit header: one primary action, and no broken words at phone width -------------

test("fix-a/the edit header keeps the overall actions and the page footer owns Config saves", async ({ page, context }) => {
  const { warnings } = await begin(context, page);
  const actions = header(page).getByRole("group", { name: "Edit actions", exact: true });
  const variant = (name: string) => actions.getByRole("button", { name, exact: true }).locator("xpath=ancestor::acorn-button").getAttribute("variant");
  await description(page).fill("Handles billing questions");
  await expect(actions.getByRole("button")).toHaveText(["Cancel", "Save changes"]);
  await expect(actions).toHaveCSS("gap", "4px");
  expect([await variant("Cancel"), await variant("Save changes")]).toEqual(["secondary", "primary"]);
  await expect(header(page).locator('acorn-button[variant="primary"]')).toHaveCount(1);
  const footer = page.locator(".unsaved-changes-page-footer");
  await expect(footer.getByRole("button")).toHaveText(["Clear", "Save config"]);
  await expect(footer.getByRole("status")).toHaveText("Saving here applies only to Agent Settings.");
  await goSection(page, "instructions");
  await expect(actions.getByRole("button")).toHaveText(["Save instructions", "Cancel", "Save changes"]);
  // A section with nothing of its own to save has no section Save.
  await goSection(page, "tools");
  await expect(actions.getByRole("button")).toHaveText(["Cancel", "Save changes"]);
  expect(warnings).toEqual([]);
});

test("fix-a/at phone width the header keeps the agent's name and kind whole", async ({ page, context }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { warnings } = await begin(context, page);
  await description(page).fill("Handles billing questions");
  const lines = (locator: ReturnType<Page["locator"]>) => locator.evaluate(element => Math.round(element.getBoundingClientRect().height / parseFloat(getComputedStyle(element).lineHeight)));
  const badge = header(page).locator("acorn-badge").filter({ hasText: "Specialist" });
  // "Specialist" is one word on one line, and so is each word of the name.
  await expect(badge).toBeVisible();
  expect(await badge.evaluate(element => { const range = document.createRange();range.selectNodeContents(element);return range.getClientRects().length; })).toBe(1);
  expect(await lines(page.locator("#agents-page-heading span").last())).toBe(1);
  // The native ButtonGroup may wrap with platform font metrics; actions retain reading order and stay reachable.
  let previous: { x: number; y: number } | null = null;
  for (const name of ["Cancel", "Save changes"]) {
    const button = header(page).getByRole("button", { name, exact: true });
    await expect(button).toBeInViewport();
    const bounds = (await button.boundingBox())!;
    if (previous) expect(Math.round(bounds.y) > Math.round(previous.y) || Math.round(bounds.y) === Math.round(previous.y) && bounds.x > previous.x).toBe(true);
    previous = bounds;
  }
  // Nothing is pushed off the side of the page.
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  expect(warnings).toEqual([]);
});


test("fix-a/at 1024 a block's details open beside the Prompt Builder", async ({ page, context }) => {
  await page.setViewportSize({ width: 1024, height: 768 });
  const { warnings } = await begin(context, page, "instructions");
  await page.getByRole("button", { name: "Open Prompt Builder", exact: true }).click();
  const opener = page.getByRole("button", { name: "View Escalation steps details", exact: true }).first();
  await opener.click();
  const drawer = page.getByRole("dialog", { name: "Prompt Builder", exact: true });
  const panel = drawer.locator("#prompt-block-details"), pageMain = drawer.locator(".drawer-primary-pane");
  await expect(panel).toBeVisible();
  await expect.poll(async () => (await panel.boundingBox())?.width ?? 0).toBeGreaterThanOrEqual(320);
  const [panelBox, mainBox] = [(await panel.boundingBox())!, (await pageMain.boundingBox())!];
  expect(Math.round(panelBox.y)).toBe(Math.round(mainBox.y));
  expect(panelBox.x).toBeGreaterThanOrEqual(mainBox.x + mainBox.width);
  expect(mainBox.width).toBeGreaterThanOrEqual(640);expect(panelBox.width).toBeGreaterThanOrEqual(320);
  await expect(drawer.getByRole("button", { name: "Save changes", exact: true })).toBeInViewport({ ratio: 1 });
  await expect(drawer.getByRole("button", { name: "Cancel agent edit", exact: true })).toBeInViewport({ ratio: 1 });
  expect(await pageMain.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  // Closing it gives the page its width back and returns focus to the opener.
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);await expect(opener).toBeFocused();
  expect(warnings).toEqual([]);
});

// ---- 20 · The Instructions navigation item carries no unexplained number --------------------------

test("fix-a/the Instructions navigation item has no count once loaded; assignment sections keep theirs", async ({ page, context }) => {
  const warnings = warningsOf(page);
  await connect(context, page, undefined, seed());await openSpecialist(page);
  const sections = page.getByRole("navigation", { name: "Agent sections", exact: true });
  await expect(sections.getByRole("link", { name: /^Tools/ }).locator("acorn-badge")).toHaveText("1");
  await expect(sections.getByRole("link", { name: /^Skills/ }).locator("acorn-badge")).toHaveText("0");
  await expect(sections.getByRole("link", { name: "Instructions", exact: true })).toBeVisible();
  await expect(sections.getByRole("link", { name: /^Instructions/ }).locator("acorn-badge")).toHaveCount(0);
  await expect(sections.getByRole("link", { name: "Agent Settings", exact: true }).locator("acorn-badge")).toHaveCount(0);
  expect(warnings).toEqual([]);
});

// ---- 15 · Browser Back while the page is busy ----------------------------------------------------

test("fix-a/Back pressed during a Save is neither dropped nor asked about changes that no longer exist", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  const dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  await description(page).fill("Handles billing questions");
  const held = api.hold(step.config), since = mark(api);
  await saveAll(page).click();await held.held;
  await page.goBack();
  // While the Save is out the page stays, and says it is finishing first.
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
  await expect(page.getByRole("status").filter({ hasText: "Finishing the current operation before going back." })).toHaveCount(1);
  await expect(dialog).toHaveCount(0);
  held.release();
  // Saved: nothing is left to ask about, so Back goes where it was going.
  await expect(page).toHaveURL(/\/configuration\/agents(\?|$)/);
  await expect(dialog).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Agents", exact: true, level: 1 })).toBeFocused();
  expect(writeSequence(api, since)).toEqual([patch]);
  expect(api.configs[specialistId].description).toBe("Handles billing questions");

  // A Save that fails leaves changes: the same Back then asks, and the question is true.
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
  await enterAgentEdit(page);await description(page).fill("Refused");
  const again = api.hold(step.config, { when: "after" });api.failNth(step.config, 1, 422);
  await saveAll(page).click();await again.held;
  await page.goBack();
  await expect(dialog).toHaveCount(0);
  again.release();
  await expect(dialog).toBeVisible();await expect(dialog).toContainText("You have unsaved changes in Config.");
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
  await dialog.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(page).toHaveURL(/\/configuration\/agents(\?|$)/);
  expect(warnings).toEqual([]);
});

test("fix-a/Back pressed while a prompt preview is loading goes back once the page is free, with no question about a clean draft", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page, "instructions");
  const builder = page.getByRole("dialog", { name: "Prompt Builder", exact: true }), dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  await page.getByRole("button", { name: "Open Prompt Builder", exact: true }).click();
  await page.getByRole("tablist", { name: "Prompt Builder views", exact: true }).getByRole("tab", { name: "Preview", exact: true }).click();
  await expect(builder.getByText("No unsaved changes", { exact: true })).toBeVisible();
  const held = api.hold(`POST ${prompts}/preview`), since = mark(api);
  await builder.getByRole("button", { name: "Generate preview", exact: true }).click();await held.held;
  await page.goBack();
  // The preview holds the page: Back is not dropped and nothing is asked. The page says it is finishing first.
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/instructions(\\?|$)`));
  await expect(page.getByRole("status").filter({ hasText: "Finishing the current operation before going back." })).toHaveCount(1);
  await expect(dialog).toHaveCount(0);
  held.release();
  // Free again, with nothing unsaved: Back goes to the section the user came from, and no dialog appears on the way.
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
  await expect(dialog).toHaveCount(0);
  await expect(main(page).getByText("You have unsaved changes", { exact: false })).toHaveCount(0);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

// ---- 17 · The workspace picker: a 403 is not something to retry ----------------------------------

test("fix-a/a caller the scope directory refuses is told what access is needed, with no Retry", async ({ page, context, browser }) => {
  const warnings = warningsOf(page);
  const providers = "GET /api/v1/admin/scopes/providers";
  const needed = "You need tenant admin access to manage agents here. Ask a tenant admin for access, then sign in again.";
  // A deep link to a workspace, as Core answers a caller without tenant admin.
  const { api } = await connect(context, page, undefined, fixture => fixture.failures.set(providers, 403));
  await expect(page.getByRole("heading", { name: "Choose your workspace", exact: true })).toBeVisible();
  await expect(page.getByRole("alert")).toHaveText(needed);
  await expect(page.getByRole("button", { name: /Retry/ })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /^Choose another/ })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Sign out", exact: true })).toBeVisible();
  expect(api.calls.some(call => call.path === "/api/v1/agents")).toBe(false);
  expect(warnings).toEqual([]);

  // The picker itself (no workspace in the address), refused the same way.
  const other = await browser.newContext({ baseURL: test.info().project.use.baseURL }), second = await other.newPage();
  const picker = await connect(other, second, "", fixture => fixture.failures.set(providers, 403));
  await expect(second.getByRole("alert")).toHaveText(needed);
  await expect(second.getByRole("button", { name: /Retry/ })).toHaveCount(0);
  // The refusal is the page's whole message, as an alert: no invitation to choose, and no form with nothing to choose from.
  await expect(second.locator("acorn-inline-alert")).toHaveCount(1);
  await expect(second.getByText("Choose a product or scope", { exact: false })).toHaveCount(0);
  await expect(second.getByRole("button", { name: "Open agents", exact: true })).toHaveCount(0);await expect(second.getByRole("combobox")).toHaveCount(0);
  await expect(second.getByRole("button", { name: "Sign out", exact: true })).toBeVisible();
  // A failure that is not a refusal can still be retried, and then works.
  picker.api.failures.set(providers, 503);
  await second.reload();
  await expect(second.getByRole("alert")).toHaveText("Couldn’t load authorized workspaces. Check your session and access, then retry.");
  await expect(second.getByRole("button", { name: "Choose another context", exact: true })).toHaveCount(0);
  picker.api.failures.delete(providers);
  await second.getByRole("button", { name: "Retry workspaces", exact: true }).click();
  await expect(second.getByRole("alert")).toHaveCount(0);
  await expect(second.getByRole("button", { name: "Open agents", exact: true })).toBeVisible();
  await expect(second.getByText("Choose a product or scope", { exact: false })).toBeVisible();
  await other.close();

  // The directory answers but the linked workspace refuses: another workspace may still be the user's, so the way back to the choice is offered (review F5).
  const third = await browser.newContext({ baseURL: test.info().project.use.baseURL }), linked = await third.newPage();
  const scoped = await connect(third, linked, undefined, fixture => fixture.failures.set("POST /api/v1/admin/scopes/effective-config", 403));
  await expect(linked.getByRole("alert")).toHaveText("You don’t have access to this workspace. Choose another workspace, or ask a tenant admin for access.");
  await expect(linked.getByRole("button", { name: /Retry/ })).toHaveCount(0);
  expect(scoped.api.calls.some(call => call.path === "/api/v1/agents")).toBe(false);
  scoped.api.failures.clear();
  await linked.getByRole("button", { name: "Choose another workspace", exact: true }).focus();await linked.keyboard.press("Enter");
  await expect(linked.getByRole("alert")).toHaveCount(0);
  // The pressed button is gone with the message; focus is on the heading of the choice, not on the page (review N3).
  await expect(linked.getByRole("heading", { name: "Choose your workspace", exact: true, level: 1 })).toBeFocused();
  await expect(linked.getByRole("button", { name: "Open agents", exact: true })).toBeVisible();
  await expect(linked).not.toHaveURL(/provider=/);
  await third.close();
});
