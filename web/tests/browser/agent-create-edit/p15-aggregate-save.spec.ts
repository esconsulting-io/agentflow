import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import type { Browser, BrowserContext, Page } from "@playwright/test";
import { callsTo, connect, expect, expectCalls, expectNoWrites, mark, openSpecialist, reloadAndReadBack, specialistId, test, wirePaths, writeSequence } from "./helpers";
import type { DetailSection, SdkApiFixture, WireMatch } from "./helpers";
import { matches } from "../../fixtures/sdk-agents-api";
import { aggregateSaveSteps, instructionsChangeWithBuilderSave } from "../../fixtures/sdk/aggregate-save";
import { instructionsBlock } from "../../fixtures/sdk/instructions";
import { builderBlock, seedBuilderPrompt } from "../../fixtures/sdk/prompt-builder";

// P15 · Aggregate Save and partial completion — 12 behaviors, listed in docs/workflows/scenes/p15.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// Local results only; not connected verification.
//
// One Save changes saves three domains in order, each with its own request:
//   Prompt Builder   PUT …/prompts/config   ordered block IDs (no `instructions` mutation)
//   Instructions     PUT …/prompts/config   the `instructions` block mutation, after reading the prompt again
//   Config           PATCH …                the changed fields
// The section Save ("Save config", "Save instructions") saves only its own section and stays in Edit.

type Api = SdkApiFixture;
const prompts = `${wirePaths.specialist}/prompt-blocks`;
const putPrompt = `PUT ${prompts}`, patch = `PATCH ${wirePaths.specialist}`, postPreview = `POST ${prompts}/preview`;
const step = aggregateSaveSteps(wirePaths.specialist);

const saved = { text: "Authoritative saved instructions.", description: "Authoritative saved description", blocks: ["instructions", "tone", "account_context"] };
const draft = { text: "Answer in two short paragraphs.", description: "Handles billing questions", blocks: ["instructions", "tone", "account_context", "escalation"] };
const catalog = () => [
  instructionsBlock(saved.text),
  builderBlock("tone", "conversation_context", { label: "Tone", description: "How the agent sounds", body: "Be concise and warm." }),
  builderBlock("account_context", "conversation_context", { label: "Account context", description: "Facts about the account", body: "The account is on the Pro plan." }),
  builderBlock("escalation", "conversation_context", { label: "Escalation steps", description: "When to hand over to a person", body: "Escalate refund requests over $500." }),
];
const seed = (api: Api) => { seedBuilderPrompt(api.state, specialistId, { blocks: catalog(), blockIds: saved.blocks }); };
const promptOf = (api: Api) => api.state.prompts.get(specialistId)!;
const savedState = (api: Api) => ({ blocks: promptOf(api).config.prompt_block_ids, text: promptOf(api).blocks.find(block => block.id === "instructions")?.body, description: api.state.configs[specialistId].description });

const copy = {
  saved: "Changes saved.",
  rejected: "Couldn’t save changes. Your unsaved changes are still available.",
  textRefused: "Couldn’t save changes. AgentFlow didn’t accept the instructions, so nothing was saved. Your unsaved changes are still available.",
  builderRefused: "Couldn’t save changes. AgentFlow didn’t accept the prompt blocks, so nothing was saved. Your unsaved changes are still available.",
  configForbidden: "Couldn’t save changes. You don’t have permission to change this agent, so nothing was saved. Your unsaved changes are still available.",
  textForbidden: "Couldn’t save changes. You don’t have permission to change these instructions, so nothing was saved. Your unsaved changes are still available.",
  builderForbidden: "Couldn’t save changes. You don’t have permission to change this agent’s prompt blocks, so nothing was saved. Your unsaved changes are still available.",
  partialConfigForbidden: "Saved Instructions. Couldn’t save Config: you don’t have permission to change this agent. Those changes are still available.",
  partialConfig: "Saved Instructions. Couldn’t save Config; those changes are still available. Save again to retry.",
  partialConfigAfterBoth: "Saved Prompt Builder and Instructions. Couldn’t save Config; those changes are still available. Save again to retry.",
  partialText: "Saved Prompt Builder. Couldn’t save Instructions; those changes are still available. Save again to retry. Config wasn’t saved yet.",
  configUnconfirmed: "Saved Instructions. Couldn’t confirm Config; those changes are still available. Save again to check what was saved.",
  unconfirmed: "Couldn’t confirm the save. Your changes are still available; save again to check what was saved.",
  configNotApplied: "Your changes weren’t saved. They’re still available; save again to retry.",
  textUnconfirmed: "Couldn’t confirm Instructions; those changes are still available. Save again to check what was saved. Config wasn’t saved yet.",
  builderUnconfirmed: "Couldn’t confirm Prompt Builder; those changes are still available. Save again to check what was saved. Instructions and Config weren’t saved yet.",
  conflictElsewhere: "Saved Prompt Builder. Couldn’t save Instructions: the saved instructions changed after you started editing. Config wasn’t saved yet.",
  conflictHere: "Saved Prompt Builder. Couldn’t save Instructions. Config wasn’t saved yet.",
  conflictNote: "The saved instructions changed after you started editing.",
  conflictNotePartial: "The saved instructions changed after you started editing. Reloading replaces your draft.",
  cancelAfterText: "Draft changes discarded. Instructions were already saved.",
  cancelAfterConfig: "Draft changes discarded. Config changes were already saved.",
  nameRequired: "Enter an agent name in Config. Nothing was saved. Your unsaved changes are still available.",
};

// ---- Landmarks ---------------------------------------------------------------------------------
const main = (page: Page) => page.getByRole("main");
const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const cancelButton = (page: Page) => page.locator("acorn-surface-header, .p10-drawer footer").getByRole("button", { name: /^(Cancel|Cancel agent edit|Discard agent changes)$/ });
const saveAll = (page: Page) => page.locator("acorn-surface-header, .p10-drawer footer").getByRole("button", { name: "Save changes", exact: true });
const saveSection = (page: Page, section: "config" | "instructions") => page.getByRole("button", { name: `Save ${section}`, exact: true });
const status = (page: Page, text: "Unsaved changes" | "No unsaved changes") => main(page).or(builderDrawer(page)).getByText(text, { exact: true });
const alerts = (page: Page) => main(page).getByRole("alert");
const savedNotice = (page: Page) => main(page).getByText(copy.saved, { exact: true });
const description = (page: Page) => page.getByRole("textbox", { name: "Description", exact: true });
const box = (page: Page) => page.getByRole("textbox", { name: "Agent instructions", exact: true });
const custom = (page: Page) => page.getByRole("region", { name: "Agent instructions", exact: true });
const builderDrawer = (page: Page) => page.getByRole("dialog", { name: "Prompt Builder", exact: true });
const builder = (page: Page) => builderDrawer(page).or(page.getByRole("region", { name: "Prompt Builder", exact: true }).and(page.locator(".p10-launcher")));
const choice = (page: Page, name: string) => builder(page).getByRole("region", { name: "Block library", exact: true }).getByRole("checkbox", { name, exact: true });
const openBuilder = (page: Page) => page.getByRole("button", { name: "Open Prompt Builder", exact: true });
const closeBuilder = (page: Page) => page.getByRole("button", { name: "Back to Block Preview", exact: true });
const hiddenDirty = (page: Page) => builder(page).locator("acorn-badge").getByText("Unsaved prompt changes", { exact: true });
const reloadInstructions = (page: Page) => page.getByRole("button", { name: "Reload instructions", exact: true });
const leaveDialog = (page: Page) => page.getByRole("dialog", { name: "Unsaved changes", exact: true });
const busyButtons = (page: Page) => page.locator('button[aria-busy="true"]:visible');
async function goSection(page: Page, section: "config" | "instructions" | "tools") {
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator(`a[href$="/${section}"], a[href*="/${section}?"]`).click();
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/${section}(\\?|$)`));
}
/** Console warnings a test must not produce: Acorn diagnostics and Vue warnings. */
function warningsOf(page: Page) {
  const warnings: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && (message.text().includes("acorn-") || message.text().includes("[Vue warn]"))) warnings.push(message.text()); });
  return warnings;
}

interface Session { page: Page; api: Api; warnings: string[]; context: BrowserContext | null }
/** The seeded specialist, open and in Edit. */
async function begin(browserContext: BrowserContext, page: Page, section: DetailSection = "config", prepare: (api: Api) => void = seed): Promise<Session> {
  const warnings = warningsOf(page);
  const { api } = await connect(browserContext, page, undefined, prepare);await openSpecialist(page, section);
  await enterAgentEdit(page);await expect(cancelButton(page)).toBeVisible();
  return { page, api, warnings, context: null };
}
/** A second signed-in page with its own fixture, for the next case of a matrix. */
async function fresh(browser: Browser, section: DetailSection = "config", prepare: (api: Api) => void = seed): Promise<Session> {
  const browserContext = await browser.newContext({ baseURL: test.info().project.use.baseURL });
  return { ...await begin(browserContext, await browserContext.newPage(), section, prepare), context: browserContext };
}
/** Run each case of a matrix on its own page: the first on the test's page, the rest on fresh ones. */
async function eachCase<T>(cases: readonly T[], first: { page: Page; context: BrowserContext }, browser: Browser, run: (item: T, session: Session) => Promise<void>, section: DetailSection = "config") {
  for (const [index, item] of cases.entries()) {
    const session = index === 0 ? await begin(first.context, first.page, section) : await fresh(browser, section);
    await run(item, session);
    expect(session.warnings).toEqual([]);
    await session.context?.close();
  }
}
type Domain = "builder" | "text" | "config";
/** Make the named domains unsaved, in the order a person meets them. Ends on Config when Config is one of them, otherwise on Instructions. */
async function change(page: Page, domains: readonly Domain[], values: { text?: string; description?: string } = {}) {
  if (domains.includes("builder") || domains.includes("text")) {
    await goSection(page, "instructions");await expect(box(page)).toBeVisible();
    if (domains.includes("builder")) {
      await openBuilder(page).click();await expect(choice(page, "Escalation steps")).toBeVisible();
      await choice(page, "Escalation steps").check();await closeBuilder(page).click();await expect(box(page)).toBeVisible();
    }
    if (domains.includes("text")) await box(page).fill(values.text ?? draft.text);
  }
  if (domains.includes("config")) { await goSection(page, "config");await description(page).fill(values.description ?? draft.description); }
  await expect(status(page, "Unsaved changes")).toBeVisible();
}
/** A section Save has finished: its writes are out and no button is still working. */
async function sectionSaved(page: Page, api: Api, since: number, expected: string[]) {
  await expect.poll(() => writeSequence(api, since), { message: "writes of the section Save" }).toEqual(expected);
  await expect(busyButtons(page)).toHaveCount(0);
}
const wireOf: Record<Domain, string> = { builder: putPrompt, text: putPrompt, config: patch };
/** Edit has ended: the header offers Edit agent, with focus, and nothing says there are changes. */
async function expectEditEnded(page: Page, focused = true) {
  await expectAgentReadState(page);if (focused) await expectAgentReadState(page,true);
  await expect(cancelButton(page)).toHaveCount(0);await expect(saveAll(page)).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toHaveCount(0);await expect(status(page, "No unsaved changes")).toHaveCount(0);
}
/** Edit is still open. */
async function expectStillEditing(page: Page, unsaved = true) {
  await expect(cancelButton(page)).toBeVisible();await expect(editButton(page)).toHaveCount(0);
  await expect(status(page, unsaved ? "Unsaved changes" : "No unsaved changes")).toBeVisible();
}
/** What the saved agent shows after a reload, read from the wire. */
async function readBack(page: Page, api: Api) {
  return reloadAndReadBack(page, api, async reloaded => {
    await expect(reloaded.locator("#agents-page-heading")).toContainText("SDK Specialist");
    await goSection(reloaded, "config");await expect(description(reloaded)).toBeEditable();
    const shownDescription = await description(reloaded).inputValue();
    await goSection(reloaded, "instructions");await reloaded.getByRole("tab", { name: "Block Preview", exact: true }).click();
    await expect(custom(reloaded)).toBeVisible();
    const text = (await custom(reloaded).locator(".p09-text").first().textContent())?.trim();
    const blocks = await reloaded.getByRole("list", { name: "Included prompt blocks", exact: true }).getByRole("listitem").locator("summary").allTextContents();
    return { description: shownDescription, text, blocks: blocks.map(name => name.trim()) };
  });
}
const blockNames = { saved: ["Tone", "Account context"], draft: ["Tone", "Account context", "Escalation steps"] };

// ---- W31 · Save one section or all pending changes --------------------------------------------

test("sdk/config.agents.edit.save-noop", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  const since = mark(api);
  await expectStillEditing(page, false);
  await expect(saveAll(page)).toBeDisabled();await expect(saveSection(page, "config")).toHaveCount(0);
  await saveAll(page).click({ force: true });
  // Each kind of draft makes Save available, and undoing it makes Save unavailable again.
  await description(page).fill(draft.description);
  await expect(saveAll(page)).toBeEnabled();await expect(status(page, "Unsaved changes")).toBeVisible();
  await description(page).fill(saved.description);
  await expect(saveAll(page)).toBeDisabled();await expect(status(page, "No unsaved changes")).toBeVisible();
  // A starting prompt (chip).
  const chips = page.getByRole("region", { name: "Suggested starting prompts", exact: true });
  await chips.getByRole("button", { name: "Add prompt", exact: true }).click();
  await chips.getByRole("textbox", { name: "Label (required)", exact: true }).fill("Refund status");
  await expect(saveAll(page)).toBeEnabled();await expect(status(page, "Unsaved changes")).toBeVisible();
  await chips.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(saveAll(page)).toBeDisabled();await expect(status(page, "No unsaved changes")).toBeVisible();
  // Instruction text.
  await goSection(page, "instructions");await expect(saveSection(page, "instructions")).toBeDisabled();
  await box(page).fill(draft.text);
  await expect(saveAll(page)).toBeEnabled();await expect(saveSection(page, "instructions")).toBeEnabled();
  await box(page).fill(saved.text);
  await expect(saveAll(page)).toBeDisabled();await expect(saveSection(page, "instructions")).toBeDisabled();
  // Prompt Builder.
  await openBuilder(page).click();await choice(page, "Escalation steps").check();
  await expect(saveAll(page)).toBeEnabled();
  await choice(page, "Escalation steps").uncheck();
  await expect(saveAll(page)).toBeDisabled();await expect(status(page, "No unsaved changes")).toBeVisible();
  await saveAll(page).click({ force: true });
  expectNoWrites(api, since);
  expect(savedState(api)).toEqual({ blocks: saved.blocks, text: saved.text, description: saved.description });
  expect(await readBack(page, api)).toEqual({ description: saved.description, text: saved.text, blocks: blockNames.saved });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.edit.busy", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  await change(page, ["builder", "text", "config"]);
  // A builder operation (its draft preview) is running: the host Save and Cancel wait for it.
  await goSection(page, "instructions");await openBuilder(page).click();
  await page.getByRole("tablist", { name: "Prompt Builder views", exact: true }).getByRole("tab", { name: "Preview", exact: true }).click();
  const previewing = api.hold(postPreview);
  let since = mark(api);
  await builder(page).getByRole("button", { name: "Generate preview", exact: true }).click();await previewing.held;
  await expect(saveAll(page)).toBeDisabled();await expect(saveSection(page, "instructions")).toBeDisabled();await expect(cancelButton(page)).toBeDisabled();
  await saveAll(page).click({ force: true });
  previewing.release();
  await expect(saveAll(page)).toBeEnabled();
  expectNoWrites(api, since);
  await closeBuilder(page).click();await goSection(page, "config");
  // The host save: every step is held in turn. While any is out, Save changes is unavailable and
  // shows that it is the one working, Cancel is disabled, and pressing again sends nothing more.
  const held = { builder: api.hold(step.builder), text: api.hold(step.text), config: api.hold(step.config) };
  since = mark(api);
  await saveAll(page).click();
  for (const [index, name] of (["builder", "text", "config"] as const).entries()) {
    await held[name].held;
    await expect(saveAll(page), name).toBeDisabled();await expect(cancelButton(page), name).toBeDisabled();await expect(saveSection(page, "config"), name).toBeDisabled();
    await expect(busyButtons(page), name).toHaveText(["Save changes"]);
    await expect(description(page), name).toBeDisabled();
    await saveAll(page).click({ force: true });await saveSection(page, "config").click({ force: true });await cancelButton(page).click({ force: true });
    // Edit has not ended while a step is still out, and nothing claims to be saved yet.
    await expect(editButton(page), name).toHaveCount(0);await expect(savedNotice(page), name).toHaveCount(0);
    expect(writeSequence(api, since), name).toEqual([putPrompt, putPrompt, patch].slice(0, index + 1));
    held[name].release();
  }
  // Busy controls can leave focus on the page; the always-editable Name field receives it after Save.
  await expectEditEnded(page);
  // One request per step, however often Save was pressed.
  expect(writeSequence(api, since)).toEqual([putPrompt, putPrompt, patch]);
  expect(savedState(api)).toEqual({ blocks: draft.blocks, text: draft.text, description: draft.description });
  expect(warnings).toEqual([]);
});

{
  const cases: { dirty: Domain[]; from: "config" | "instructions" | "tools" }[] = [
    { dirty: ["config"], from: "config" },
    { dirty: ["text"], from: "instructions" },
    { dirty: ["builder"], from: "instructions" },
    { dirty: ["text", "config"], from: "tools" },
    { dirty: ["builder", "text", "config"], from: "config" },
  ];
  for (const [index, scenario] of cases.entries()) {
    test(index === 0 ? "sdk/config.agents.edit.save-done" : `p15/save-done/${scenario.dirty.join("+")} from ${scenario.from}`, async ({ page, context, browser }) => {
      await eachCase([scenario], { page, context }, browser, async (item, { page, api }) => {
        const name = item.dirty.join("+");
        await change(page, item.dirty);await goSection(page, item.from);
        // The last step is held: Edit ends only after the whole sequence has succeeded.
        const last = api.hold(step[item.dirty.at(-1)!]), since = mark(api);
        await saveAll(page).click();await last.held;
        await expect(cancelButton(page), name).toBeVisible();await expect(editButton(page), name).toHaveCount(0);await expect(savedNotice(page), name).toHaveCount(0);
        last.release();
        // Saved: Edit has ended, focus is on Edit agent, and the page says so once.
        await expectEditEnded(page);
        await expect(savedNotice(page), name).toBeVisible();await expect(alerts(page), name).toHaveCount(0);
        await expect(page.getByRole("status").filter({ hasText: "Changes saved and confirmed by AgentFlow." }), name).toHaveCount(1);
        // Dirty domains in order, clean ones skipped, one request each.
        expect(writeSequence(api, since), name).toEqual(item.dirty.map(domain => wireOf[domain]));
        const expected = { blocks: item.dirty.includes("builder") ? draft.blocks : saved.blocks, text: item.dirty.includes("text") ? draft.text : saved.text, description: item.dirty.includes("config") ? draft.description : saved.description };
        expect(savedState(api), name).toEqual(expected);
        if (item.dirty.includes("config")) expect(callsTo(api, patch, since)[0].body, name).toEqual({ description: draft.description });
        // Read mode shows what was saved, and the next Edit starts with nothing unsaved.
        if (item.from === "config") { await expect(description(page), name).toBeEditable();await expect(description(page), name).toHaveValue(expected.description); }
        await enterAgentEdit(page);
        await expectStillEditing(page, false);await expect(saveAll(page), name).toBeDisabled();await expect(savedNotice(page), name).toHaveCount(0);
        await cancelButton(page).click();await expectAgentReadState(page);
        expectNoWrites(api, mark(api));
        expect(await readBack(page, api), name).toEqual({ description: expected.description, text: expected.text, blocks: item.dirty.includes("builder") ? blockNames.draft : blockNames.saved });
      });
    });
  }
}

test("sdk/config.agents.edit.save-tab", async ({ page, context, browser }) => {
  // Config's Save, then Instructions' Save: each saves only its own section, and Edit stays open.
  const first = await begin(context, page);
  {
    const { api } = first;
    await change(page, ["builder", "text", "config"]);
    let since = mark(api);
    await saveSection(page, "config").click();
    await sectionSaved(page, api, since, [patch]);
    await expect(saveSection(page, "config")).toHaveCount(0);
    expect(savedState(api)).toEqual({ blocks: saved.blocks, text: saved.text, description: draft.description });
    // The other section is still unsaved, and nothing claims the whole agent was saved.
    await expectStillEditing(page);await expect(saveAll(page)).toBeEnabled();await expect(alerts(page)).toHaveCount(0);
    await expect(description(page)).toBeEditable();await expect(description(page)).toHaveValue(draft.description);
    await goSection(page, "instructions");
    await expect(box(page)).toHaveValue(draft.text);await expect(hiddenDirty(page)).toBeVisible();
    since = mark(api);
    await saveSection(page, "instructions").click();
    // Instructions is the builder and the text, in that order.
    await sectionSaved(page, api, since, [putPrompt, putPrompt]);
    await expectStillEditing(page, false);
    expect(savedState(api)).toEqual({ blocks: draft.blocks, text: draft.text, description: draft.description });
    await expect(savedNotice(page)).toBeVisible();
    await expect(box(page)).toBeEditable();await expect(box(page)).toHaveValue(draft.text);
    await expect(saveAll(page)).toBeDisabled();await expect(saveSection(page, "instructions")).toBeDisabled();
    // Cancel with nothing unsaved: there is nothing it could seem to undo.
    await cancelButton(page).click();await expectAgentReadState(page);
    await expect(main(page).getByText(/discarded|already saved/)).toHaveCount(0);
    expect(await readBack(page, api)).toEqual({ description: draft.description, text: draft.text, blocks: blockNames.draft });
    expect(first.warnings).toEqual([]);
  }
  // Each section's Save with the other section left unsaved, then Cancel: what was saved stays saved, and Cancel says so.
  const cases = [
    { save: "instructions" as const, writes: [putPrompt], kept: { blocks: saved.blocks, text: draft.text, description: saved.description }, cancel: copy.cancelAfterText },
    { save: "config" as const, writes: [patch], kept: { blocks: saved.blocks, text: saved.text, description: draft.description }, cancel: copy.cancelAfterConfig },
  ];
  for (const item of cases) {
    const { page, api, warnings, context } = await fresh(browser);
    await change(page, ["text", "config"]);await goSection(page, item.save);
    const since = mark(api);
    await saveSection(page, item.save).click();
    await sectionSaved(page, api, since, item.writes);
    if (item.save === "config") await expect(saveSection(page, item.save)).toHaveCount(0);
    else await expect(saveSection(page, item.save)).toBeDisabled();
    await expectStillEditing(page);
    expect(savedState(api), item.save).toEqual(item.kept);
    await cancelButton(page).click();
    await expectAgentReadState(page);
    await expect(main(page).getByText(item.cancel, { exact: true }), item.save).toBeVisible();
    expect(writeSequence(api, since), item.save).toEqual(item.writes);
    expect(await readBack(page, api), item.save).toEqual({ description: item.kept.description, text: item.kept.text, blocks: blockNames.saved });
    expect(warnings).toEqual([]);
    await context?.close();
  }
});

test("sdk/config.agents.edit.error", async ({ page, context, browser }) => {
  const cases: { dirty: Domain; from: "config" | "instructions" | "tools"; message: string }[] = [
    { dirty: "config", from: "config", message: copy.rejected },
    { dirty: "config", from: "tools", message: copy.rejected },
    { dirty: "text", from: "instructions", message: copy.textRefused },
    { dirty: "builder", from: "config", message: copy.builderRefused },
  ];
  await eachCase(cases, { page, context }, browser, async (item, { page, api }) => {
    const name = `${item.dirty} from ${item.from}`;
    await change(page, [item.dirty]);await goSection(page, item.from);
    api.failNth(step[item.dirty], 1, 422);
    const since = mark(api);
    await saveAll(page).click();
    // One error, where Save was pressed and in view; focus is back on Save changes, which can be pressed again.
    await expect(alerts(page), name).toHaveText([item.message]);
    await expect(alerts(page), name).toBeInViewport();
    await expect(saveAll(page), name).toBeEnabled();await expect(saveAll(page), name).toBeFocused();
    await expectStillEditing(page);await expect(savedNotice(page), name).toHaveCount(0);
    // The one request was refused and nothing was saved.
    expect(writeSequence(api, since), name).toEqual([wireOf[item.dirty]]);
    expect(savedState(api), name).toEqual({ blocks: saved.blocks, text: saved.text, description: saved.description });
    // The draft is still there to fix or retry.
    if (item.dirty === "config") { await goSection(page, "config");await expect(description(page), name).toBeEditable();await expect(description(page), name).toHaveValue(draft.description); }
    if (item.dirty === "text") { await expect(box(page), name).toBeEditable();await expect(box(page), name).toHaveValue(draft.text); }
    if (item.dirty === "builder") { await goSection(page, "instructions");await expect(hiddenDirty(page), name).toBeVisible();await openBuilder(page).click();await expect(choice(page, "Escalation steps"), name).toBeChecked(); }
    for (const text of await main(page).allInnerTexts()) expect(text, name).not.toMatch(/9[0-9a-f]{7}-[0-9a-f]{4}-/);
  });
});

test("sdk/config.agents.edit.retry", async ({ page, context, browser }) => {
  const cases: { dirty: Domain[]; fail: Domain; revise: boolean }[] = [
    { dirty: ["config"], fail: "config", revise: false },
    { dirty: ["config"], fail: "config", revise: true },
    { dirty: ["text"], fail: "text", revise: false },
    { dirty: ["builder"], fail: "builder", revise: false },
  ];
  await eachCase(cases, { page, context }, browser, async (item, { page, api }) => {
    const name = `${item.fail}${item.revise ? " revised" : ""}`;
    await change(page, item.dirty);
    api.failNth(step[item.fail], 1, 422);
    let since = mark(api);
    await saveAll(page).click();
    await expect(alerts(page), name).toHaveCount(1);await expectStillEditing(page);
    const refused = callsTo(api, step[item.fail], since)[0].body;
    if (item.revise) await description(page).fill("Handles billing and refunds");
    // Saving again sends the retained draft again: the same request, once, and nothing else.
    since = mark(api);
    await saveAll(page).click();
    await expectEditEnded(page);
    await expect(alerts(page), name).toHaveCount(0);await expect(savedNotice(page), name).toBeVisible();
    expect(writeSequence(api, since), name).toEqual([wireOf[item.fail]]);
    const sent = callsTo(api, step[item.fail], since)[0].body;
    if (item.revise) expect(sent, name).toEqual({ description: "Handles billing and refunds" });else expect(sent, name).toEqual(refused);
    const expected = { blocks: item.fail === "builder" ? draft.blocks : saved.blocks, text: item.fail === "text" ? draft.text : saved.text, description: item.fail === "config" ? (item.revise ? "Handles billing and refunds" : draft.description) : saved.description };
    expect(savedState(api), name).toEqual(expected);
    expect(await readBack(page, api), name).toEqual({ description: expected.description, text: expected.text, blocks: item.fail === "builder" ? blockNames.draft : blockNames.saved });
  });
});

test("sdk/config.agents.edit.partial-save", async ({ page, context, browser }) => {
  const cases: { dirty: Domain[]; fail: Domain; writes: string[]; message: string; kept: ReturnType<typeof savedState>; cancel: string; names: string[] }[] = [
    { dirty: ["text", "config"], fail: "config", writes: [putPrompt, patch], message: copy.partialConfig, kept: { blocks: saved.blocks, text: draft.text, description: saved.description }, cancel: copy.cancelAfterText, names: blockNames.saved },
    { dirty: ["builder", "text", "config"], fail: "text", writes: [putPrompt, putPrompt], message: copy.partialText, kept: { blocks: draft.blocks, text: saved.text, description: saved.description }, cancel: "Draft changes discarded. Prompt Builder changes were already saved.", names: blockNames.draft },
    { dirty: ["builder", "text", "config"], fail: "config", writes: [putPrompt, putPrompt, patch], message: copy.partialConfigAfterBoth, kept: { blocks: draft.blocks, text: draft.text, description: saved.description }, cancel: "Draft changes discarded. Prompt Builder changes and Instructions were already saved.", names: blockNames.draft },
  ];
  await eachCase(cases, { page, context }, browser, async (item, { page, api }) => {
    const name = `${item.dirty.join("+")} failing ${item.fail}`;
    await change(page, item.dirty);
    api.failNth(step[item.fail], 1, 422);
    const since = mark(api);
    await saveAll(page).click();
    // The later failure is shown where Save was pressed, names what was saved and what was not, and never reads as "saved".
    await expect(alerts(page), name).toHaveText([item.message]);await expect(alerts(page), name).toBeInViewport();
    await expect(saveAll(page), name).toBeEnabled();await expect(saveAll(page), name).toBeFocused();
    await expectStillEditing(page);await expect(savedNotice(page), name).toHaveCount(0);
    // The earlier steps were written and stay written; the failed step stopped the rest.
    expect(writeSequence(api, since), name).toEqual(item.writes);
    expect(savedState(api), name).toEqual(item.kept);
    // The failed change is still there to retry; the saved sections have nothing left to save.
    await expect(description(page), name).toBeEditable();await expect(description(page), name).toHaveValue(draft.description);
    await expect(saveSection(page, "config"), name).toBeEnabled();
    await goSection(page, "instructions");
    await expect(alerts(page), name).toHaveText([item.message]);
    await expect(hiddenDirty(page), name).toHaveCount(0);
    if (item.fail === "config") { await expect(box(page), name).toHaveValue(draft.text);await expect(saveSection(page, "instructions"), name).toBeDisabled(); }
    else { await expect(box(page), name).toHaveValue(draft.text);await expect(saveSection(page, "instructions"), name).toBeEnabled(); }
    // Leaving Edit drops only what was not saved, and says what already was.
    await cancelButton(page).click();await expectAgentReadState(page);
    await expect(main(page).getByText(item.cancel, { exact: true }), name).toBeVisible();
    expect(writeSequence(api, since), name).toEqual(item.writes);
    // Reopening the agent shows the earlier request's changes saved and the failed one not.
    expect(await readBack(page, api), name).toEqual({ description: item.kept.description, text: item.kept.text, blocks: item.names });
  });
});

{
  // An earlier step is the unconfirmed one: it is named, the later sections are reported as not saved
  // yet, and Save again checks it instead of sending it twice, then goes on with the rest.
  const cases: { dirty: Domain[]; unconfirmed: "builder" | "text"; message: string; first: string[]; retry: string[] }[] = [
    { dirty: ["text", "config"], unconfirmed: "text", message: copy.textUnconfirmed, first: [putPrompt], retry: [patch] },
    { dirty: ["builder", "text", "config"], unconfirmed: "builder", message: copy.builderUnconfirmed, first: [putPrompt], retry: [putPrompt, patch] },
  ];
  const variants = [{ name: "config-read-failed" }, { name: "config-not-applied" }, { name: "reconciliation-read-failed" },
    ...cases.map(item => ({ name: `${item.unconfirmed}-unconfirmed`, item }))];
  for (const [index, variant] of variants.entries()) {
    test(index === 0 ? "sdk/config.agents.edit.confirmation-error" : `p15/confirmation-error/${variant.name}`, async ({ page, context, browser }) => {
      const startSession = () => begin(context, page);

      // Config is accepted and its confirming read fails, after Instructions was saved and confirmed.
      if (index === 0) {
        const { api, warnings } = await begin(context, page);
        await change(page, ["text", "config"]);
        api.failAfter({ write: step.config, read: step.configRead });
        let since = mark(api);
        await saveAll(page).click();
        // Instructions is reported saved, Config as not confirmed: never as saved, never as rolled back.
        await expect(alerts(page)).toHaveText([copy.configUnconfirmed]);await expect(alerts(page)).toBeInViewport();
        await expect(saveAll(page)).toBeEnabled();await expect(saveAll(page)).toBeFocused();
        await expectStillEditing(page);await expect(savedNotice(page)).toHaveCount(0);
        expect(writeSequence(api, since)).toEqual([putPrompt, patch]);
        expect(savedState(api)).toEqual({ blocks: saved.blocks, text: draft.text, description: draft.description });
        await goSection(page, "instructions");await expect(saveSection(page, "instructions")).toBeDisabled();
        await goSection(page, "config");await expect(saveSection(page, "config")).toBeEnabled();await expect(description(page)).toHaveValue(draft.description);
        // Save again reconciles first: the read shows the write landed, so it is not sent a second time.
        since = mark(api);
        await saveAll(page).click();
        await expectEditEnded(page);await expect(savedNotice(page)).toBeVisible();await expect(alerts(page)).toHaveCount(0);
        expectNoWrites(api, since);await expectCalls(api, step.configRead, { atLeast: 1 }, since);
        expect(await readBack(page, api)).toEqual({ description: draft.description, text: draft.text, blocks: blockNames.saved });
        expect(warnings).toEqual([]);
      }

      // Accepted, and the read shows it was not applied: said plainly, and Save again sends it once more.
      if (index === 1) {
        const { page, api, warnings, context } = await startSession();
        await change(page, ["config"]);
        api.setWritesEnabled(false);
        let since = mark(api);
        await saveAll(page).click();
        await expect(alerts(page)).toHaveText([copy.configNotApplied]);
        await expectStillEditing(page);await expect(savedNotice(page)).toHaveCount(0);await expect(description(page)).toHaveValue(draft.description);
        expect(writeSequence(api, since)).toEqual([patch]);
        api.setWritesEnabled(true);
        since = mark(api);
        await saveAll(page).click();
        await expectEditEnded(page);
        expect(writeSequence(api, since)).toEqual([patch]);
        expect(callsTo(api, patch, since)[0].body).toEqual({ description: draft.description });
        expect(warnings).toEqual([]);await context?.close();
      }

      // The read that would settle an unconfirmed Config save fails: nothing is sent, and the message does not guess which section is in doubt.
      if (index === 2) {
        const { page, api, warnings, context } = await startSession();
        await change(page, ["text", "config"]);
        api.failAfter({ write: step.config, read: step.configRead });
        await saveAll(page).click();
        await expect(alerts(page)).toHaveText([copy.configUnconfirmed]);
        await goSection(page, "instructions");await box(page).fill("Edited after the unconfirmed save.");
        api.failures.set(`GET ${wirePaths.specialist}`, 503);
        let since = mark(api);
        await saveAll(page).click();
        await expect(alerts(page)).toHaveText([copy.unconfirmed]);
        await expectStillEditing(page);await expect(savedNotice(page)).toHaveCount(0);
        expectNoWrites(api, since);
        // Once it can be read, Config is found saved and only the new text is sent.
        api.failures.delete(`GET ${wirePaths.specialist}`);
        since = mark(api);
        await saveAll(page).click();
        await expectEditEnded(page);
        expect(writeSequence(api, since)).toEqual([putPrompt]);
        expect(savedState(api)).toEqual({ blocks: saved.blocks, text: "Edited after the unconfirmed save.", description: draft.description });
        expect(warnings).toEqual([]);await context?.close();
      }
      if ("item" in variant) {
        const item = variant.item;
        const { page, api, warnings, context } = await startSession();
        await change(page, item.dirty);
        api.failAfter({ write: step[item.unconfirmed], read: step.promptRead });
        let since = mark(api);
        await saveAll(page).click();
        await expect(alerts(page), item.unconfirmed).toHaveText([item.message]);
        await expectStillEditing(page);await expect(savedNotice(page), item.unconfirmed).toHaveCount(0);
        expect(writeSequence(api, since), item.unconfirmed).toEqual(item.first);
        since = mark(api);
        await saveAll(page).click();
        await expectEditEnded(page);await expect(savedNotice(page), item.unconfirmed).toBeVisible();
        expect(writeSequence(api, since), item.unconfirmed).toEqual(item.retry);
        // The retried text save is the text on top of what the builder saved; the builder's own save is never repeated.
        for (const call of callsTo(api, putPrompt, since)) expect(call.body.block_mutations, item.unconfirmed).toMatchObject([{ action: "update", block_id: "instructions", body: draft.text }]);
        expect(savedState(api), item.unconfirmed).toEqual({ blocks: item.dirty.includes("builder") ? draft.blocks : saved.blocks, text: draft.text, description: draft.description });
        expect(await readBack(page, api), item.unconfirmed).toEqual({ description: draft.description, text: draft.text, blocks: item.dirty.includes("builder") ? blockNames.draft : blockNames.saved });
        expect(warnings).toEqual([]);await context?.close();
      }
    });
  }
}

{
  const cases: { fail: "text" | "config"; status: number; first: string[]; retry: string[]; revise?: string }[] = [
    // The builder committed; the text was refused.
    { fail: "text", status: 422, first: [putPrompt, putPrompt], retry: [putPrompt, patch] },
    // The same, and the text is edited again before the retry.
    { fail: "text", status: 422, first: [putPrompt, putPrompt], retry: [putPrompt, patch], revise: "Answer in one paragraph." },
    // The builder and the text committed; Config was refused.
    { fail: "config", status: 422, first: [putPrompt, putPrompt, patch], retry: [patch] },
    // Config got no definite answer: the retry reads first, finds it was not applied, and sends it once.
    { fail: "config", status: 500, first: [putPrompt, putPrompt, patch], retry: [patch] },
  ];
  for (const [index, scenario] of cases.entries()) {
    test(index === 0 ? "sdk/config.agents.edit.partial-retry" : `p15/partial-retry/${scenario.fail} ${scenario.status}${scenario.revise ? " revised" : ""}`, async ({ page, context, browser }) => {
      await eachCase([scenario], { page, context }, browser, async (item, { page, api }) => {
        const name = `${item.fail} ${item.status}${item.revise ? " revised" : ""}`;
        await change(page, ["builder", "text", "config"]);
        api.failNth(step[item.fail], 1, item.status);
        let since = mark(api);
        await saveAll(page).click();
        await expect(alerts(page), name).toHaveCount(1);await expect(alerts(page), name).toContainText(item.fail === "text" ? "Saved Prompt Builder." : "Saved Prompt Builder and Instructions.");
        await expectStillEditing(page);
        expect(writeSequence(api, since), name).toEqual(item.first);
        const builderSave = callsTo(api, step.builder, since)[0].body;
        expect(builderSave, name).toMatchObject({ prompt_block_ids: draft.blocks, expected_revision: 7 });
        const text = item.revise ?? draft.text;
        if (item.revise) { await goSection(page, "instructions");await box(page).fill(item.revise);await goSection(page, "config"); }
        // The retry sends only what is not yet saved, on top of what was: the builder's save is never repeated.
        since = mark(api);
        await saveAll(page).click();
        await expectEditEnded(page);await expect(savedNotice(page), name).toBeVisible();await expect(alerts(page), name).toHaveCount(0);
        expect(writeSequence(api, since), name).toEqual(item.retry);
        expect(callsTo(api, step.builder, since), name).toEqual([]);
        if (item.fail === "text") expect(callsTo(api, step.text, since)[0].body, name).toMatchObject({ prompt_block_ids: draft.blocks, expected_revision: 8, block_mutations: [{ action: "update", block_id: "instructions", body: text }] });
        else expect(callsTo(api, step.text, since), name).toEqual([]);
        expect(callsTo(api, step.config, since)[0].body, name).toEqual({ description: draft.description });
        expect(savedState(api), name).toEqual({ blocks: draft.blocks, text: item.fail === "text" ? text : draft.text, description: draft.description });
        expect(await readBack(page, api), name).toEqual({ description: draft.description, text: item.fail === "text" ? text : draft.text, blocks: blockNames.draft });
      });
    });
  }
}

test("sdk/config.agents.edit.permission-changed", async ({ page, context, browser }) => {
  // Access is lost after Edit began: the agent was editable when it was opened, and the write is refused.
  const cases: { dirty: Domain[]; denied: Domain; message: string; writes: string[]; kept: ReturnType<typeof savedState> }[] = [
    { dirty: ["config"], denied: "config", message: copy.configForbidden, writes: [patch], kept: { blocks: saved.blocks, text: saved.text, description: saved.description } },
    { dirty: ["text"], denied: "text", message: copy.textForbidden, writes: [putPrompt], kept: { blocks: saved.blocks, text: saved.text, description: saved.description } },
    { dirty: ["builder"], denied: "builder", message: copy.builderForbidden, writes: [putPrompt], kept: { blocks: saved.blocks, text: saved.text, description: saved.description } },
    { dirty: ["text", "config"], denied: "config", message: copy.partialConfigForbidden, writes: [putPrompt, patch], kept: { blocks: saved.blocks, text: draft.text, description: saved.description } },
  ];
  await eachCase(cases, { page, context }, browser, async (item, { page, api }) => {
    const name = `${item.dirty.join("+")} denied ${item.denied}`;
    await change(page, item.dirty);
    // The step's next write answers 403; `deny()` arms it again for the next attempt.
    const deny = () => api.failNth(step[item.denied], 1, 403);
    deny();
    let since = mark(api);
    await saveAll(page).click();
    // An access error, where Save was pressed; the draft stays and nothing reads as saved.
    await expect(alerts(page), name).toHaveText([item.message]);await expect(alerts(page), name).toBeInViewport();
    await expect(saveAll(page), name).toBeEnabled();await expect(saveAll(page), name).toBeFocused();
    await expectStillEditing(page);await expect(savedNotice(page), name).toHaveCount(0);
    expect(writeSequence(api, since), name).toEqual(item.writes);
    expect(savedState(api), name).toEqual(item.kept);
    // Still denied: the same error again, from one more request for the refused step only.
    deny();
    since = mark(api);
    await saveAll(page).click();
    await expect(alerts(page), name).toHaveCount(1);await expect(alerts(page), name).toContainText("permission");
    await expectStillEditing(page);
    expect(writeSequence(api, since), name).toEqual([wireOf[item.denied]]);
    expect(savedState(api), name).toEqual(item.kept);
    // Access is back: the retained draft saves.
    since = mark(api);
    await saveAll(page).click();
    await expectEditEnded(page);await expect(alerts(page), name).toHaveCount(0);
    expect(writeSequence(api, since), name).toEqual([wireOf[item.denied]]);
    const expected = { blocks: item.dirty.includes("builder") ? draft.blocks : saved.blocks, text: item.dirty.includes("text") ? draft.text : saved.text, description: item.dirty.includes("config") ? draft.description : saved.description };
    expect(savedState(api), name).toEqual(expected);
  });
});

test("sdk/config.agents.edit.save-order", async ({ page, context, browser }) => {
  {
    const { api, warnings } = await begin(context, page);
    await change(page, ["builder", "text", "config"]);
    const since = mark(api);
    await saveAll(page).click();
    await expectEditEnded(page);
    // Builder, then a fresh read of the prompt, then the text on top of what the builder saved, then Config.
    expect(writeSequence(api, since)).toEqual([putPrompt, putPrompt, patch]);
    const sent = api.calls.slice(since), index = (match: WireMatch, from = 0) => sent.findIndex((call, at) => at >= from && matches(match, call));
    const builderAt = index(step.builder), readAt = index(step.promptRead, builderAt + 1), textAt = index(step.text), configAt = index(step.config);
    expect(builderAt).toBeGreaterThanOrEqual(0);
    expect(readAt).toBeGreaterThan(builderAt);expect(textAt).toBeGreaterThan(readAt);expect(configAt).toBeGreaterThan(textAt);
    expect(sent[builderAt].body).toMatchObject({ prompt_block_ids: draft.blocks, expected_revision: 7 });
    expect(sent[builderAt].body.block_mutations).toBeUndefined();
    expect(sent[textAt].body).toMatchObject({ prompt_block_ids: draft.blocks, expected_revision: 8, block_mutations: [{ action: "update", block_id: "instructions", body: draft.text }] });
    expect(sent[configAt].body).toEqual({ description: draft.description });
    expect(await readBack(page, api)).toEqual({ description: draft.description, text: draft.text, blocks: blockNames.draft });
    expect(warnings).toEqual([]);
  }
  // Each completed step is its own baseline, and a failing step stops the ones after it.
  const cases: { fail: Domain; writes: string[]; builderSaved: boolean; textSaved: boolean }[] = [
    { fail: "builder", writes: [putPrompt], builderSaved: false, textSaved: false },
    { fail: "text", writes: [putPrompt, putPrompt], builderSaved: true, textSaved: false },
    { fail: "config", writes: [putPrompt, putPrompt, patch], builderSaved: true, textSaved: true },
  ];
  for (const item of cases) {
    const { page, api, warnings, context } = await fresh(browser);
    await change(page, ["builder", "text", "config"]);
    api.failNth(step[item.fail], 1, 422);
    const since = mark(api);
    await saveAll(page).click();
    await expect(alerts(page), item.fail).toHaveCount(1);await expectStillEditing(page);
    expect(writeSequence(api, since), item.fail).toEqual(item.writes);
    expect(savedState(api), item.fail).toEqual({ blocks: item.builderSaved ? draft.blocks : saved.blocks, text: item.textSaved ? draft.text : saved.text, description: saved.description });
    // Per domain: saved means nothing left to save there; not saved means the draft is still there.
    await goSection(page, "instructions");
    await expect(hiddenDirty(page), item.fail).toHaveCount(item.builderSaved ? 0 : 1);
    await expect(box(page), item.fail).toHaveValue(draft.text);
    await expect(saveSection(page, "instructions"), item.fail)[item.textSaved ? "toBeDisabled" : "toBeEnabled"]();
    await goSection(page, "config");
    await expect(description(page), item.fail).toHaveValue(draft.description);await expect(saveSection(page, "config"), item.fail).toBeEnabled();
    expect(writeSequence(api, since), item.fail).toEqual(item.writes);
    expect(warnings).toEqual([]);await context?.close();
  }
});

test("sdk/config.agents.edit.builder-text-conflict", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  await change(page, ["builder", "text", "config"]);
  // The builder's save goes through, and with it the saved instruction text changes, while this text draft is unsaved too.
  const changed = instructionsChangeWithBuilderSave(api, specialistId, wirePaths.specialist, "Instructions saved with the builder.");
  let since = mark(api);
  await saveAll(page).click();
  // The builder is saved. The text is not written over what changed, and Config is not attempted.
  await expect(alerts(page)).toHaveText([copy.conflictElsewhere]);await expect(alerts(page)).toBeInViewport();
  expect(changed()).toBe(true);
  expect(writeSequence(api, since)).toEqual([putPrompt]);
  expect(callsTo(api, step.text, since)).toEqual([]);expect(callsTo(api, step.config, since)).toEqual([]);
  expect(savedState(api)).toEqual({ blocks: draft.blocks, text: "Instructions saved with the builder.", description: saved.description });
  await expectStillEditing(page);await expect(savedNotice(page)).toHaveCount(0);
  await expect(description(page)).toHaveValue(draft.description);
  api.setBeforeRequest(null);
  // The alert leads to the conflict: the text draft is kept, marked, beside the explicit reload.
  await main(page).getByRole("button", { name: "Go to Instructions", exact: true }).click();
  await expect(reloadInstructions(page)).toBeFocused();
  await expect(box(page)).toHaveValue(draft.text);
  // Prompt Builder was saved by this Save, so the conflict's own message does not say nothing was saved; the page's alert says what was and was not.
  await expect(custom(page).getByRole("alert")).toContainText(copy.conflictNotePartial);
  await expect(main(page).getByText("Nothing was saved", { exact: false })).toHaveCount(0);
  // One owner for the conflict on this section: the page's alert says what was and was not saved, and the conflict is stated once, beside its action.
  await expect(alerts(page)).toHaveCount(2);await expect(alerts(page).first()).toHaveText(copy.conflictHere);
  await expect(main(page).getByText(copy.conflictNote, { exact: false })).toHaveCount(1);
  await expect(main(page).getByRole("button", { name: /^Go to /, exact: false })).toHaveCount(0);
  await expect(hiddenDirty(page)).toHaveCount(0);
  // The rest of the aggregate Save stays stopped: Save changes is not offered, on any section, for as long as the conflict
  // stands (row config.agents.instructions.save-confirmation: available when "dirty and not busy/conflicted"), and the page keeps saying why.
  // (A section Save is its own command, `save-tab`; what each does meanwhile is pinned in the p15/ test below.)
  await expect(saveAll(page)).toBeDisabled();
  await goSection(page, "config");
  await expect(alerts(page)).toHaveText([copy.conflictElsewhere]);
  await expect(saveAll(page)).toBeDisabled();
  await goSection(page, "tools");
  await expect(alerts(page)).toHaveText([copy.conflictElsewhere]);await expect(saveAll(page)).toBeDisabled();
  await expect(main(page).getByRole("button", { name: "Go to Instructions", exact: true })).toBeVisible();
  since = mark(api);
  await saveAll(page).click({ force: true });
  await expect(alerts(page)).toHaveText([copy.conflictElsewhere]);
  expectNoWrites(api, since);
  await expectStillEditing(page);
  await goSection(page, "instructions");
  await expect(box(page)).toHaveValue(draft.text);
  // Reload instructions resolves it: the saved text replaces the draft, and the rest of the Save can go on.
  await reloadInstructions(page).click();
  await expect(box(page)).toHaveValue("Instructions saved with the builder.");
  await expect(custom(page).getByRole("alert")).toHaveCount(0);
  await expectStillEditing(page);
  since = mark(api);
  await saveAll(page).click();
  await expectEditEnded(page);
  expect(writeSequence(api, since)).toEqual([patch]);
  expect(savedState(api)).toEqual({ blocks: draft.blocks, text: "Instructions saved with the builder.", description: draft.description });
  expect(await readBack(page, api)).toEqual({ description: draft.description, text: "Instructions saved with the builder.", blocks: blockNames.draft });
  expect(warnings).toEqual([]);
});

// ---- Beyond the rows: what the review lessons ask of this scene ---------------------------------

test("p15/a Save that fails in the leave dialog keeps focus on its Save changes, and the retry goes on to the destination", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  await change(page, ["text", "config"]);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const dialog = leaveDialog(page), dialogSave = dialog.getByRole("button", { name: "Save changes", exact: true });
  await expect(dialog).toBeVisible();
  api.failNth(step.config, 1, 422);
  let since = mark(api);
  await dialogSave.click();
  // The failure is said in the dialog, where Save was pressed, and focus is on the action that retries it: not on the page behind.
  await expect(dialog.getByRole("alert")).toHaveText(copy.partialConfig);
  await expect(dialogSave).toBeEnabled();await expect(dialogSave).toBeFocused();
  expect(writeSequence(api, since)).toEqual([putPrompt, patch]);
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
  // The retry sends only Config and then leaves, as the dialog was asked to; Edit is over and nothing is unsaved.
  since = mark(api);
  await dialogSave.click();
  await expect(page).toHaveURL(/\/configuration\/agents(\?|$)/);
  await expect(page.locator("#agents-page-heading")).toBeFocused();
  expect(writeSequence(api, since)).toEqual([patch]);
  expect(savedState(api)).toEqual({ blocks: saved.blocks, text: draft.text, description: draft.description });
  expect(warnings).toEqual([]);
});

const nameBox = (page: Page) => page.getByRole("textbox", { name: "Name (required)", exact: true });

test("p15/a Save that Config's validation refuses is said where Save was pressed, and leads to the field", async ({ page, context, browser }) => {
  // The required Name is blank in Config; Save changes is pressed from another section. (Review F1.)
  await eachCase(["instructions", "tools"] as const, { page, context }, browser, async (from, { page, api }) => {
    await nameBox(page).fill("");
    if (from === "instructions") { await goSection(page, "instructions");await box(page).fill(draft.text); } else await goSection(page, "tools");
    const since = mark(api);
    await saveAll(page).click();
    // Refused before anything is sent, said here with the field's section named, and announced.
    await expect(alerts(page), from).toHaveText([copy.nameRequired]);
    await expect(alerts(page).first(), from).toBeInViewport();
    expectNoWrites(api, since);
    await expectStillEditing(page);await expect(saveAll(page), from).toBeFocused();
    // The alert leads to the field, which states the reason itself; the alert stays with the section it was said on.
    await main(page).getByRole("button", { name: "Go to Name", exact: true }).click();
    await expect(page, from).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
    await expect(nameBox(page), from).toBeFocused();
    await expect(main(page).getByText("Enter an agent name.", { exact: true }), from).toBeVisible();
    await expect(alerts(page), from).toHaveCount(0);
    // Filled in, the same Save goes through.
    await nameBox(page).fill("SDK Specialist");await description(page).fill(draft.description);
    await saveAll(page).click();
    await expectEditEnded(page);await expect(alerts(page), from).toHaveCount(0);
    expect(writeSequence(api, since), from).toEqual(from === "instructions" ? [putPrompt, patch] : [patch]);
  });
});

test("p15/a validation refusal replaces the alert of an earlier Save", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  // An earlier Save left its alert on Instructions and Config.
  await change(page, ["text", "config"]);
  api.failNth(step.config, 1, 422);
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText([copy.partialConfig]);
  // Then the Name is blanked and Save changes is pressed from Instructions: the old alert must not stay.
  await nameBox(page).fill("");
  await goSection(page, "instructions");
  await expect(alerts(page)).toHaveText([copy.partialConfig]);
  let since = mark(api);
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText([copy.nameRequired]);
  expectNoWrites(api, since);
  // Pressed on Config itself, the field takes focus and says why, and no stale alert stays above it.
  await goSection(page, "config");
  since = mark(api);
  await saveAll(page).click();
  await expect(nameBox(page)).toBeFocused();
  await expect(main(page).getByText("Enter an agent name.", { exact: true })).toBeVisible();
  await expect(alerts(page)).toHaveCount(0);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("p15/while the instructions conflict stands, Save instructions is refused and Save config saves Config alone", async ({ page, context }) => {
  // `builder-text-conflict` stops the rest of the aggregate Save. A section Save is its own command (`save-tab`).
  const { api, warnings } = await begin(context, page);
  await change(page, ["builder", "text", "config"]);
  instructionsChangeWithBuilderSave(api, specialistId, wirePaths.specialist, "Instructions saved with the builder.");
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText([copy.conflictElsewhere]);
  // Save instructions cannot save a text that is in conflict: refused before anything is sent.
  await goSection(page, "instructions");
  let since = mark(api);
  await saveSection(page, "instructions").click();
  await expect(alerts(page).first()).toContainText("Nothing was saved.");
  expectNoWrites(api, since);
  await expect(box(page)).toHaveValue(draft.text);await expect(reloadInstructions(page)).toBeVisible();
  // Save config saves Config and nothing else; the text draft and its conflict are as they were.
  await goSection(page, "config");
  since = mark(api);
  await saveSection(page, "config").click();
  await sectionSaved(page, api, since, [patch]);
  expect(savedState(api)).toEqual({ blocks: draft.blocks, text: "Instructions saved with the builder.", description: draft.description });
  await expectStillEditing(page);
  await goSection(page, "instructions");
  await expect(box(page)).toHaveValue(draft.text);await expect(reloadInstructions(page)).toBeVisible();
  expect(warnings).toEqual([]);
});

test("p15/a conflict found by a Save pressed on Instructions offers no way to Instructions", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  await change(page, ["builder", "text"]);
  instructionsChangeWithBuilderSave(api, specialistId, wirePaths.specialist, "Instructions saved with the builder.");
  await saveAll(page).click();
  await expect(alerts(page).first()).toHaveText("Saved Prompt Builder. Couldn’t save Instructions.");
  await expect(custom(page).getByRole("alert")).toContainText(copy.conflictNotePartial);
  await expect(main(page).getByRole("button", { name: /^Go to /, exact: false })).toHaveCount(0);
  // Save changes is not offered while the conflict stands, so focus does not stay on it or fall to the page:
  // it goes to Reload instructions, the way out, beside the conflict and in view.
  await expect(saveAll(page)).toBeDisabled();
  await expect(reloadInstructions(page)).toBeFocused();await expect(reloadInstructions(page)).toBeInViewport();
  expect(warnings).toEqual([]);
});

test("p15/what a Save or a Cancel said does not outlive the next one, and what was saved is named for its own Edit only", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  const cancelNotice = (text: string) => main(page).getByText(text, { exact: true });
  // A section Save, then a further draft: Cancel names what this Edit saved, and the saved notice goes with Edit.
  await change(page, ["config"]);
  let since = mark(api);
  await saveSection(page, "config").click();await sectionSaved(page, api, since, [patch]);
  await expect(savedNotice(page)).toBeVisible();
  await description(page).fill("A draft that is dropped");
  await cancelButton(page).click();
  await expect(cancelNotice(copy.cancelAfterConfig)).toBeVisible();await expect(savedNotice(page)).toHaveCount(0);
  // The next Edit saved nothing: its Cancel does not repeat the earlier Edit's saves.
  await enterAgentEdit(page);await description(page).fill("Another draft that is dropped");
  await cancelButton(page).click();
  await expect(cancelNotice("Changes discarded.")).toBeVisible();await expect(cancelNotice(copy.cancelAfterConfig)).toHaveCount(0);
  // A Save takes down what Cancel said; a failed Save's alert goes when Edit is cancelled.
  await enterAgentEdit(page);await description(page).fill("Refused once");
  api.failNth(step.config, 1, 422);
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText([copy.rejected]);await expect(cancelNotice("Changes discarded.")).toHaveCount(0);
  await cancelButton(page).click();
  await expect(alerts(page)).toHaveCount(0);await expect(cancelNotice("Changes discarded.")).toBeVisible();
  expect(savedState(api).description).toBe(draft.description);
  expect(warnings).toEqual([]);
});

test("p15/Cancel after an unconfirmed step says the other drafts were discarded, and names what was saved", async ({ page, context }) => {
  // Prompt Builder saved, Instructions accepted but not confirmed, Config never sent. (Review F7.)
  const { api, warnings } = await begin(context, page);
  await change(page, ["builder", "text", "config"]);
  api.failAfter({ write: step.text, read: step.promptRead });
  const since = mark(api);
  await saveAll(page).click();
  await expect(alerts(page)).toHaveCount(1);
  expect(writeSequence(api, since)).toEqual([putPrompt, putPrompt]);
  await cancelButton(page).click();
  await expectEditEnded(page, false);
  // The read-back's finding, the dropped Config draft, and what this Edit had already saved: each said once.
  await expect(main(page).getByText("Your earlier save was applied. Your other draft changes were discarded. Prompt Builder changes were already saved.", { exact: true })).toBeVisible();
  expect(writeSequence(api, since)).toEqual([putPrompt, putPrompt]);
  expect(savedState(api)).toEqual({ blocks: draft.blocks, text: draft.text, description: saved.description });
  await expect(description(page)).toHaveValue(saved.description);
  expect(warnings).toEqual([]);
});

test("p15/the workspace cannot be changed while a Save is pending, and the Save finishes once", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  await change(page, ["text", "config"]);
  const held = api.hold(step.config), since = mark(api);
  // The workspace controls live in the expanded navigation; collapsed, only the scope switcher's icon is there.
  await page.getByRole("button", { name: "Expand navigation", exact: true }).click();
  const changeWorkspace = page.getByRole("button", { name: "Change workspace", exact: true }), signOut = page.getByRole("button", { name: "Sign out", exact: true }), scopeSwitcher = page.getByRole("button", { name: /^Switch scope\./ });
  for (const control of [changeWorkspace, signOut, scopeSwitcher]) { await expect(control).toBeVisible();await expect(control).toBeEnabled(); }
  await saveAll(page).click();await held.held;
  // A scope change would answer the Save for another workspace: none can be started while the Save is out.
  for (const control of [changeWorkspace, signOut, scopeSwitcher]) await expect(control).toBeDisabled();
  // While it is pending, focus stays on the pressed Save changes, which is marked busy and unavailable. (Review F4.)
  await expect(saveAll(page)).toBeFocused();
  await expect(saveAll(page)).toHaveAttribute("aria-busy", "true");await expect(saveAll(page)).toHaveAttribute("aria-disabled", "true");
  // Pressing the workspace controls anyway does nothing: no picker, no sign-in page, no dialog, no navigation.
  for (const control of [changeWorkspace, signOut, scopeSwitcher]) await control.click({ force: true });
  await expect(page.getByRole("heading", { name: "Choose your workspace", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toHaveCount(0);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(leaveDialog(page)).toHaveCount(0);
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
  held.release();
  await expectEditEnded(page);
  // Once the Save has finished they can be used again.
  for (const control of [changeWorkspace, signOut, scopeSwitcher]) await expect(control).toBeEnabled();
  expect(writeSequence(api, since)).toEqual([putPrompt, patch]);
  expect(savedState(api)).toEqual({ blocks: saved.blocks, text: draft.text, description: draft.description });
  expect(warnings).toEqual([]);
});

// ---- Fix A: gaps the review of this scene left (surviving mutants) ------------------------------

test("p15/a Cancel message goes when Edit starts again or another agent is opened", async ({ page, context }) => {
  const { warnings } = await begin(context, page);
  const cancelNotice = (text: string) => main(page).getByText(text, { exact: true });
  // Starting Edit again takes down what the last Cancel said, before anything is saved.
  await description(page).fill(draft.description);await cancelButton(page).click();
  await expect(cancelNotice("Changes discarded.")).toBeVisible();
  await enterAgentEdit(page);await expect(cancelButton(page)).toBeVisible();
  await expect(cancelNotice("Changes discarded.")).toHaveCount(0);
  // So does opening another agent: the message was about this one.
  await description(page).fill(draft.description);await cancelButton(page).click();
  await expect(cancelNotice("Changes discarded.")).toBeVisible();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
  await expect(cancelNotice("Changes discarded.")).toHaveCount(0);
  await page.goBack();await page.goBack();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
  await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
  await expect(cancelNotice("Changes discarded.")).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("p15/a Save refused on Config for a blank Name takes down the earlier alert and says it on the field", async ({ page, context }) => {
  const { api, warnings } = await begin(context, page);
  await description(page).fill(draft.description);
  api.failNth(step.config, 1, 422);
  await saveAll(page).click();
  await expect(alerts(page)).toHaveText([copy.rejected]);
  // The next Save is refused before any request, on the section that shows the field: the earlier alert must not stay as if it were this Save's.
  const name = page.getByRole("textbox", { name: "Name (required)", exact: true }), since = mark(api);
  await name.fill("  ");
  await saveAll(page).click();
  await expect(alerts(page)).toHaveCount(0);
  await expect(main(page).getByText("Enter an agent name.", { exact: true })).toBeVisible();
  await expect(name).toBeFocused();await expect(name).toHaveAttribute("aria-invalid", "true");
  await expect(main(page).getByRole("button", { name: /^Go to / })).toHaveCount(0);
  await expectStillEditing(page);
  expectNoWrites(api, since);
  // The section Save is refused the same way.
  await saveSection(page, "config").click();
  await expect(alerts(page)).toHaveCount(0);await expect(name).toBeFocused();
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});
