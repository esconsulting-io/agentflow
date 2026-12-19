import { responsiveCoverage } from '../viewport-lanes';
import { enterAgentEdit } from "../agent-edit-actions";
import type { Browser, BrowserContext, Page } from "@playwright/test";
import { agentsReady, callsTo, connect, expect, expectBody, expectCalls, expectNoWrites, expectSavedAndRead, mark, openSpecialist, reloadAndReadBack, rootId, specialistId, test, wirePaths, writeSequence } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { instructionsChangeWithBuilderSave } from "../../fixtures/sdk/aggregate-save";
import { builderSaved, instructionsBlock, instructionsSavedElsewhere, managedBlock, nextCatalogRevision, runtimeBlock, seedPrompt, seedPublishedPrompt, wireBlock } from "../../fixtures/sdk/instructions";
import { builderBlock, seedBuilderPrompt } from "../../fixtures/sdk/prompt-builder";
import { catalogRevision, config } from "../../fixtures/sdk/state";
import type { WirePromptBlock } from "../../fixtures/sdk/state";

// P09 · Instructions and published prompt — 24 behaviors, listed in docs/workflows/scenes/p09.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// The published prompt is read with `prompts.full_preview` (prompt_config: null); instruction text is
// saved with `prompts.save` (ordered block IDs, one block mutation, both expected revisions).
// Prompt Builder (P10) is not built yet: where a row needs "Prompt Builder saved other blocks", the
// fixture leaves behind what that save leaves on the server (`builderSaved`).

type Api = SdkApiFixture;
/** Console warnings a test must not produce: Acorn diagnostics, and Vue warnings (duplicate keys, bad props) from the page. */
function acornWarnings(page: Page) {
  const warnings: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && (message.text().includes("acorn-") || message.text().includes("[Vue warn]"))) warnings.push(message.text()); });
  return warnings;
}
const prompts = `${wirePaths.specialist}/prompt-blocks`;
const putConfig = `PUT ${prompts}`, getConfig = `GET ${prompts}`, getBlocks = `GET ${prompts}`, fullPreview = `POST ${prompts}/preview`;
const patch = `PATCH ${wirePaths.specialist}`;
const anyPrompt = /\/prompt-blocks(?:\/|$)/;

const savedText = "Authoritative saved instructions.";
// Tone is a second block in the agent_instructions lane (the SDK's default lane for a block that names
// none): the agent's instructions are the dedicated block only, never every block in that lane.
const tone = () => wireBlock("tone", { label: "Tone", description: "How the agent sounds", body: "Be concise and warm.", lane: "agent_instructions" });
const safety = () => managedBlock("safety_rules", { label: "Safety rules", description: "Rules every agent follows", body: "Never share secrets." });
const today = () => runtimeBlock("current_date", { label: "Current date", description: "Today’s date, added when the agent runs" });
const context = () => wireBlock("account_context", { label: "Account context", description: "Facts about the account", body: "The account is on the Pro plan." });
/** Custom instructions followed by an editable, a managed and a runtime block, in that saved order. */
const standardBlocks = () => [instructionsBlock(savedText), tone(), safety(), today()];
const seed = (blocks: WirePromptBlock[] = standardBlocks(), blockIds?: string[]) => (api: Api) => { seedPrompt(api.state, specialistId, { blocks, blockIds }); };
const promptOf = (api: Api) => api.state.prompts.get(specialistId)!;

const copy = {
  loading: "Loading the published prompt…",
  empty: "No published prompt preview",
  failed: "Couldn’t load the published prompt.",
  savedOnly: "The published prompt doesn’t include unsaved changes.",
  noCustom: "No agent instructions.",
  noBlocks: "No additional prompt blocks are configured.",
  noSource: "No source text. This block is filled in when the agent runs.",
  managed: "Managed block. Its source can’t be edited.",
  conflict: "The saved instructions changed after you started editing.",
  /** Block Preview's one statement of the conflict, beside Reload instructions. */
  conflictOwn: "The saved instructions changed after you started editing. Nothing was saved. Reloading replaces your draft.",
  /** Said by the conflict's own alert, in place of its usual text, until the next attempt. */
  reloadFailed: "Couldn’t reload instructions. The saved instructions changed after you started editing, and your draft is unchanged.",
  refreshFailed: "Couldn’t check the saved instructions, so nothing was written over them. Save again to retry.",
  refused: "Couldn’t save changes. AgentFlow didn’t accept the instructions, so nothing was saved. Your unsaved changes are still available.",
};

// ---- Landmarks ---------------------------------------------------------------------------------
const tab = (page: Page, name: "Full Preview" | "Block Preview") => page.getByRole("tablist", { name: "Instruction views", exact: true }).getByRole("tab", { name, exact: true });
const mode = (page: Page) => page.getByRole("combobox", { name: "Preview as", exact: true });
async function selectMode(page: Page, name: "Agent Direct" | "Agent Delegated") {
  await mode(page).click();
  await page.getByRole("listbox", { name: "Preview as", exact: true }).getByRole("option", { name, exact: true }).click();
  await expect(mode(page)).toHaveAttribute("aria-expanded", "false");
}
const published = (page: Page) => page.getByRole("group", { name: "Published prompt", exact: true });
const fullPanel = (page: Page) => page.getByRole("tabpanel", { name: "Full Preview", exact: true });
/** The custom instruction text. The app's name for it is "Agent instructions", as before P09. */
const custom = (page: Page) => page.getByRole("region", { name: "Agent instructions", exact: true });
const others = (page: Page) => page.getByRole("region", { name: "Other prompt blocks", exact: true });
const box = (page: Page) => page.getByRole("textbox", { name: "Agent instructions", exact: true });
const blockItems = (page: Page) => others(page).getByRole("list", { name: "Included prompt blocks", exact: true }).getByRole("listitem");
const blockItem = (page: Page, label: string) => blockItems(page).filter({ has: page.locator("summary", { hasText: label }) });
const toggle = (page: Page, label: string) => blockItem(page, label).locator("summary");
/** The included blocks' names, in order. A block's name is its disclosure summary; its description and source follow only when expanded. */
const blockLabels = (page: Page) => blockItems(page).locator("summary");
/** The conflict's one message in Block Preview: the statement, Reload instructions, and a failed reload. */
const conflictNote = (page: Page) => custom(page).getByRole("alert");
/** The saved text a conflict was found against, shown on demand before Reload replaces the draft. */
const savedNow = (page: Page) => custom(page).getByRole("group", { name: "Saved instructions", exact: true });
const leaveDialog = (page: Page) => page.getByRole("dialog", { name: "Unsaved changes", exact: true });
const reloadButton = (page: Page) => page.getByRole("button", { name: "Reload instructions", exact: true });
const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const saveAll = (page: Page) => page.getByRole("button", { name: "Save changes", exact: true });
const saveSection = (page: Page) => page.getByRole("button", { name: "Save instructions", exact: true });
const status = (page: Page, text: "Unsaved changes" | "No unsaved changes") => page.getByRole("main").getByText(text, { exact: true });
const alerts = (page: Page) => page.getByRole("main").getByRole("alert");
const goSection = (page: Page, section: "config" | "instructions") => page.getByRole("navigation", { name: "Agent sections", exact: true }).locator(`a[href$="/${section}"], a[href*="/${section}?"]`).click();

/** Opens the seeded specialist's Instructions and waits for the view switch (asserts in callers too). */
async function open(browserContext: BrowserContext, page: Page, prepare: (api: Api) => void = seed()) {
  const { api } = await connect(browserContext, page, undefined, prepare);await openSpecialist(page, "instructions");
  await expect(tab(page, "Full Preview")).toBeVisible();
  return api;
}
/** A second signed-in page with its own fixture, for the next case of a matrix. */
async function another(browser: Browser, prepare?: (api: Api) => void) {
  const browserContext = await browser.newContext({ baseURL: test.info().project.use.baseURL }), page = await browserContext.newPage();
  const warnings = acornWarnings(page);
  return { context: browserContext, page, warnings, api: await open(browserContext, page, prepare) };
}
async function showBlocks(page: Page) { await tab(page, "Block Preview").click();await expect(custom(page)).toBeVisible(); }
/** Enter Edit; Block Preview is selected and the instructions field is ready. */
async function edit(page: Page) { await enterAgentEdit(page);await expect(box(page)).toBeVisible(); }
/** Leave Edit with nothing unsaved: Cancel, back to the saved view. For a section Save, which stays in Edit; Save changes ends Edit itself (P15, `config.agents.edit.save-done`). */
async function leaveEdit(page: Page) { await expect(status(page, "No unsaved changes")).toBeVisible();await page.getByRole("button", { name: "Cancel", exact: true }).first().click();await expect(editButton(page)).toBeVisible(); }
const blockNames = [/^\s*Tone/, /^\s*Safety rules/, /^\s*Current date/];
/** The body of the one instruction save sent since `since`. */
async function savedBody(api: Api, since: number) { await expectCalls(api, putConfig, 1, since);return callsTo(api, putConfig, since)[0].body; }

// ---- W15 · Inspect instructions and the assembled prompt --------------------------------------

test("sdk/config.agents.instructions.view", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, api => { seed()(api);seedPublishedPrompt(api.state, specialistId, { direct: "PUBLISHED DIRECT PROMPT" }); });
  // Full Preview with Direct invocation is shown first, read from the saved prompt.
  await expect(tab(page, "Full Preview")).toHaveAttribute("aria-selected", "true");
  await expect(mode(page)).toHaveText("Agent Direct");
  await expect(mode(page)).toHaveAccessibleDescription("The prompt used when a person chats with this agent.");
  await expect(published(page)).toContainText("PUBLISHED DIRECT PROMPT");
  expect(await expectBody(api, fullPreview)).toMatchObject({ prompt_config: null, invocation_mode: "direct" });
  // Block Preview shows the custom text apart from the other included blocks, in saved order.
  await showBlocks(page);
  await expect(tab(page, "Block Preview")).toHaveAttribute("aria-selected", "true");
  await expect(mode(page)).toHaveCount(0);
  await expect(custom(page)).toContainText(savedText);await expect(others(page)).not.toContainText(savedText);
  await expect(blockLabels(page)).toHaveText(blockNames);
  await expect(box(page)).toHaveCount(0);
  // Entering Edit selects Block Preview, from wherever the view was.
  await tab(page, "Full Preview").click();await expect(tab(page, "Full Preview")).toHaveAttribute("aria-selected", "true");
  await edit(page);
  await expect(tab(page, "Block Preview")).toHaveAttribute("aria-selected", "true");
  await expect(box(page)).toHaveValue(savedText);await expect(box(page)).toBeFocused();
  expectNoWrites(api);expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.empty", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed([], []));
  await showBlocks(page);
  // Two separate messages, each in its own section.
  await expect(custom(page).getByText(copy.noCustom, { exact: true })).toBeVisible();
  await expect(others(page).getByText(copy.noBlocks, { exact: true })).toBeVisible();
  await expect(custom(page)).not.toContainText(copy.noBlocks);await expect(others(page)).not.toContainText(copy.noCustom);
  await expect(blockItems(page)).toHaveCount(0);
  // In Edit the text can be written; the blocks message stays.
  await edit(page);
  await expect(box(page)).toHaveValue("");await expect(others(page).getByText(copy.noBlocks, { exact: true })).toBeVisible();
  const heading = custom(page).getByRole("heading", { name: "Agent instructions", exact: true });
  await expect(heading).toBeVisible();
  await expect(box(page)).toHaveAttribute("aria-labelledby", (await heading.getAttribute("id"))!);
  await expect(box(page)).toHaveAttribute("placeholder", "Describe how this agent should respond.");
  expectNoWrites(api);expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.expand", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);await showBlocks(page);
  // Collapsed: only the block's name.
  await expect(others(page).getByText("How the agent sounds", { exact: true })).toBeHidden();
  await expect(others(page).getByText("Be concise and warm.", { exact: true })).toBeHidden();
  const since = mark(api);
  // A block with source: its description and source text.
  await toggle(page, "Tone").click();
  await expect(blockItem(page, "Tone").getByText("How the agent sounds", { exact: true })).toBeVisible();
  await expect(blockItem(page, "Tone").getByRole("group", { name: "Tone source", exact: true })).toContainText("Be concise and warm.");
  // A block without source: its description, a statement that there is none, and nothing to edit.
  await toggle(page, "Current date").click();
  await expect(blockItem(page, "Current date").getByText("Today’s date, added when the agent runs", { exact: true })).toBeVisible();
  await expect(blockItem(page, "Current date").getByText(copy.noSource, { exact: true })).toBeVisible();
  await expect(blockItem(page, "Current date").getByRole("group", { name: "Current date source", exact: true })).toHaveCount(0);
  await expect(others(page).getByRole("textbox")).toHaveCount(0);
  // The other block stays as it was; expanding requests and changes nothing.
  await expect(others(page).getByText("Never share secrets.", { exact: true })).toBeHidden();
  expect(callsTo(api, () => true, since)).toEqual([]);
  // The selection names the blocks that can be left out; Safety rules and Current date are in every prompt (Core refuses their IDs in a selection).
  expect(promptOf(api).config.prompt_block_ids).toEqual(["instructions", "tone"]);
  expect(promptOf(api).config.effective_prompt_block_ids).toEqual(["instructions", "tone", "safety_rules", "current_date"]);
  await reloadAndReadBack(page, api, async reloaded => { await showBlocks(reloaded);await expect(blockLabels(reloaded)).toHaveText(blockNames); });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.full-preview", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, api => { seed()(api);seedPublishedPrompt(api.state, specialistId, { direct: "DIRECT: a person chats with this agent.", delegated: "DELEGATED: another agent hands over a task." }); });
  await showBlocks(page);
  // Switching to Full Preview shows the Direct prompt (the default).
  await tab(page, "Full Preview").click();
  await expect(published(page)).toContainText("DIRECT: a person chats with this agent.");
  // Choosing Delegated requests and shows that mode's complete prompt.
  let since = mark(api);
  await selectMode(page, "Agent Delegated");
  await expect(published(page)).toContainText("DELEGATED: another agent hands over a task.");
  await expect(published(page)).not.toContainText("DIRECT:");
  await expectCalls(api, fullPreview, 1, since);
  expect(callsTo(api, fullPreview, since)[0].body).toMatchObject({ prompt_config: null, invocation_mode: "delegated" });
  // And back to Direct.
  since = mark(api);
  await selectMode(page, "Agent Direct");
  await expect(published(page)).toContainText("DIRECT: a person chats with this agent.");
  await expectCalls(api, fullPreview, 1, since);
  expect(callsTo(api, fullPreview, since)[0].body).toMatchObject({ prompt_config: null, invocation_mode: "direct" });
  // Every published-prompt request asks for the saved prompt.
  expect(callsTo(api, fullPreview).every(call => call.body.prompt_config === null)).toBe(true);
  expectNoWrites(api);expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.preview-empty", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  // Empty for Direct (whitespace only counts as empty), text for Delegated.
  await open(browserContext, page, api => { seed()(api);seedPublishedPrompt(api.state, specialistId, { direct: "  \n", delegated: "DELEGATED PROMPT" }); });
  await expect(fullPanel(page).getByText(copy.empty, { exact: true })).toBeVisible();
  await expect(published(page)).toHaveCount(0);await expect(alerts(page)).toHaveCount(0);
  // The message belongs to the mode that returned nothing.
  await selectMode(page, "Agent Delegated");
  await expect(published(page)).toContainText("DELEGATED PROMPT");
  await expect(fullPanel(page).getByText(copy.empty, { exact: true })).toHaveCount(0);
  await selectMode(page, "Agent Direct");
  await expect(fullPanel(page).getByText(copy.empty, { exact: true })).toBeVisible();
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.preview-error", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const cases: [number, string][] = [[503, "AgentFlow didn’t respond."], [403, "You don’t have access to this agent’s prompt."], [404, "This agent’s prompt wasn’t found."]];
  for (const [index, [statusCode, reason]] of cases.entries()) {
    const prepare = (api: Api) => { seed()(api);api.failures.set(fullPreview, statusCode); };
    const tabPage = index === 0 ? { page, warnings, context: null, api: await open(browserContext, page, prepare) } : await another(browser, prepare);
    const current = tabPage.page;
    // The error says the prompt could not load and why, and offers Retry. It is not shown as an empty prompt.
    const alert = fullPanel(current).getByRole("alert");
    await expect(alert).toContainText(`${copy.failed} ${reason}`);
    await expect(fullPanel(current).getByRole("button", { name: "Retry", exact: true })).toBeVisible();
    await expect(published(current)).toHaveCount(0);await expect(fullPanel(current).getByText(copy.empty, { exact: true })).toHaveCount(0);
    await expect(fullPanel(current).getByText(copy.loading, { exact: true })).toHaveCount(0);
    // What did load stays available.
    await showBlocks(current);await expect(custom(current)).toContainText(savedText);
    expectNoWrites(tabPage.api);expect(tabPage.warnings).toEqual([]);
    await tabPage.context?.close();
  }
});

test("sdk/config.agents.instructions.preview-retry", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, api => { seed()(api);seedPublishedPrompt(api.state, specialistId, { direct: "DIRECT PROMPT", delegated: "DELEGATED PROMPT" }); });
  await expect(published(page)).toContainText("DIRECT PROMPT");
  // Delegated fails once.
  api.failNth(call => call.method === "POST" && call.path === `${prompts}/preview` && call.body.invocation_mode === "delegated", 1, 503);
  await selectMode(page, "Agent Delegated");
  await expect(fullPanel(page).getByRole("alert")).toContainText(copy.failed);
  // Retry asks again for the same agent and the same mode. A second press while it is pending sends nothing more.
  const since = mark(api), held = api.hold(fullPreview);
  const retry = fullPanel(page).getByRole("button", { name: "Retry", exact: true });
  await retry.click();await held.held;
  await expect(fullPanel(page).getByText(copy.loading, { exact: true })).toBeVisible();
  // While it is pending there is no Retry to press a second time.
  await expect(retry).toHaveCount(0);
  held.release();
  await expect(published(page)).toContainText("DELEGATED PROMPT");
  await expect(fullPanel(page).getByRole("alert")).toHaveCount(0);
  await expectCalls(api, fullPreview, 1, since);
  expect(callsTo(api, fullPreview, since)[0].body).toMatchObject({ prompt_config: null, invocation_mode: "delegated" });
  await expect(mode(page)).toHaveText("Agent Delegated");
  // Retry is gone with the error; focus is on the mode the prompt is for, not lost.
  await expect(mode(page)).toBeFocused();
  expectNoWrites(api);expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.preview-mode-switch", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(browserContext, page, undefined, api => { seed()(api);seedPublishedPrompt(api.state, specialistId, { direct: "DIRECT PROMPT", delegated: "DELEGATED PROMPT" }); });
  await openSpecialist(page);
  // The Direct request is still pending when the mode changes.
  const direct = api.hold(call => call.path === `${prompts}/preview` && call.body.invocation_mode === "direct");
  await goSection(page, "instructions");await direct.held;
  await expect(fullPanel(page).getByText(copy.loading, { exact: true })).toBeVisible();
  const since = mark(api);
  await selectMode(page, "Agent Delegated");
  await expect(published(page)).toContainText("DELEGATED PROMPT");
  // The late Direct answer cannot replace the Delegated preview.
  direct.release();
  await page.waitForTimeout(300);
  await expect(published(page)).toContainText("DELEGATED PROMPT");await expect(published(page)).not.toContainText("DIRECT PROMPT");
  await expect(mode(page)).toHaveText("Agent Delegated");
  // The same holds in the other direction.
  const delegated = api.hold(call => call.path === `${prompts}/preview` && call.body.invocation_mode === "delegated");
  await selectMode(page, "Agent Direct");await expect(published(page)).toContainText("DIRECT PROMPT");
  await selectMode(page, "Agent Delegated");await delegated.held;
  await selectMode(page, "Agent Direct");await expect(published(page)).toContainText("DIRECT PROMPT");
  delegated.release();
  await page.waitForTimeout(300);
  await expect(published(page)).toContainText("DIRECT PROMPT");await expect(published(page)).not.toContainText("DELEGATED PROMPT");
  // Changing the mode only reads.
  expectNoWrites(api, since);
  expect(callsTo(api, call => call.method !== "GET" && !call.path.endsWith("/prompt-blocks/preview"), since)).toEqual([]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.managed-read-only", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);
  // In Edit, a managed block's source is shown but cannot be edited.
  await toggle(page, "Safety rules").click();
  await expect(blockItem(page, "Safety rules").getByRole("group", { name: "Safety rules source", exact: true })).toContainText("Never share secrets.");
  await expect(blockItem(page, "Safety rules").getByText(copy.managed, { exact: true })).toBeVisible();
  // A runtime-provided block has no source at all.
  await toggle(page, "Current date").click();
  await expect(blockItem(page, "Current date").getByText(copy.noSource, { exact: true })).toBeVisible();
  // An editable block is still read-only here: Block Preview edits only the custom instructions.
  await toggle(page, "Tone").click();
  await expect(blockItem(page, "Tone").getByRole("group", { name: "Tone source", exact: true })).toContainText("Be concise and warm.");
  await expect(blockItem(page, "Tone").getByText(copy.managed, { exact: true })).toHaveCount(0);
  await expect(others(page).getByRole("textbox")).toHaveCount(0);
  await expect(others(page).getByRole("button", { name: /edit|remove|save/i })).toHaveCount(0);
  // The custom instructions are their own editable block.
  await expect(box(page)).toBeEditable();
  await box(page).fill("Edited beside managed blocks.");
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api);expect(warnings).toEqual([]);

  // Instructions that are themselves managed are shown, not offered for editing.
  const locked = await another(browser, seed([instructionsBlock("Managed guidance.", { ownership: "framework", capabilities: { can_edit: false, can_remove: true, can_reorder: false, can_duplicate: false, can_change_placement: false } }), tone()]));
  // Read mode says so too, before anyone tries to edit.
  await showBlocks(locked.page);
  await expect(custom(locked.page).getByText("These instructions are managed and can’t be edited here.", { exact: true })).toBeVisible();
  await enterAgentEdit(locked.page);
  await expect(tab(locked.page, "Block Preview")).toHaveAttribute("aria-selected", "true");
  await expect(custom(locked.page)).toContainText("Managed guidance.");
  await expect(custom(locked.page).getByText("These instructions are managed and can’t be edited here.", { exact: true })).toBeVisible();
  await expect(box(locked.page)).toHaveCount(0);
  expectNoWrites(locked.api);expect(locked.warnings).toEqual([]);
  await locked.context.close();
});

test("sdk/config.agents.instructions.view.full", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // With no pinned text the fixture publishes the saved blocks, so the saved instruction text is in the prompt.
  await expect(published(page)).toContainText(savedText);
  await expect(fullPanel(page).getByText(copy.savedOnly, { exact: true })).toHaveCount(0);
  await edit(page);
  await box(page).fill("UNSAVED DRAFT TEXT");await expect(status(page, "Unsaved changes")).toBeVisible();
  const since = mark(api);
  // Full Preview still shows the published prompt, for the selected mode, and says the draft is not in it.
  await tab(page, "Full Preview").click();
  await expect(published(page)).toContainText(savedText);await expect(published(page)).not.toContainText("UNSAVED DRAFT TEXT");
  await expect(fullPanel(page).getByText(copy.savedOnly, { exact: true })).toBeVisible();
  await selectMode(page, "Agent Delegated");
  await expectCalls(api, fullPreview, 1, since);
  expect(callsTo(api, fullPreview, since)[0].body).toEqual({ prompt_config: null, invocation_mode: "delegated" });
  await expect(published(page)).toContainText(savedText);await expect(published(page)).not.toContainText("UNSAVED DRAFT TEXT");
  // The draft stays unsaved and separate.
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await tab(page, "Block Preview").click();await expect(box(page)).toHaveValue("UNSAVED DRAFT TEXT");
  expectNoWrites(api);expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.view.blocks", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, api => { seed()(api);seedPublishedPrompt(api.state, specialistId, { direct: "DIRECT PROMPT", delegated: "DELEGATED PROMPT" }); });
  await expect(published(page)).toContainText("DIRECT PROMPT");
  // Block Preview: the custom text, then the other blocks' names in saved order.
  await showBlocks(page);
  await expect(custom(page)).toContainText(savedText);await expect(blockLabels(page)).toHaveText(blockNames);
  await toggle(page, "Tone").click();await expect(blockItem(page, "Tone").getByText("How the agent sounds", { exact: true })).toBeVisible();
  // Switching views keeps what each view had set up, and asks the server for nothing.
  await tab(page, "Full Preview").click();await selectMode(page, "Agent Delegated");
  await expect(published(page)).toContainText("DELEGATED PROMPT");
  const since = mark(api);
  await tab(page, "Block Preview").click();
  await expect(blockItem(page, "Tone").getByText("How the agent sounds", { exact: true })).toBeVisible();
  await expect(blockLabels(page)).toHaveText(blockNames);
  await tab(page, "Full Preview").click();
  await expect(mode(page)).toHaveText("Agent Delegated");await expect(published(page)).toContainText("DELEGATED PROMPT");
  await tab(page, "Block Preview").click();await expect(custom(page)).toContainText(savedText);
  expect(callsTo(api, anyPrompt, since)).toEqual([]);
  // The same while editing: a draft survives the switch and nothing is saved.
  await edit(page);await box(page).fill("Draft kept across views.");
  await tab(page, "Full Preview").click();await tab(page, "Block Preview").click();
  await expect(box(page)).toHaveValue("Draft kept across views.");
  // Leaving the section and returning keeps the chosen view too.
  await goSection(page, "config");await goSection(page, "instructions");
  await expect(tab(page, "Block Preview")).toHaveAttribute("aria-selected", "true");await expect(box(page)).toHaveValue("Draft kept across views.");
  expectNoWrites(api);expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.block-collapse", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("Draft typed before collapsing.");
  await toggle(page, "Tone").click();
  await expect(blockItem(page, "Tone").getByText("How the agent sounds", { exact: true })).toBeVisible();
  await expect(blockItem(page, "Tone").getByRole("group", { name: "Tone source", exact: true })).toBeVisible();
  // Collapsing hides the description and source.
  await toggle(page, "Tone").click();
  await expect(blockItem(page, "Tone").getByText("How the agent sounds", { exact: true })).toBeHidden();
  await expect(blockItem(page, "Tone").getByRole("group", { name: "Tone source", exact: true })).toBeHidden();
  // The block is still included, the editor still holds its draft, and nothing was requested.
  await expect(blockLabels(page)).toHaveText(blockNames);
  await expect(box(page)).toHaveValue("Draft typed before collapsing.");await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api);
  // Saving the text sends the same inclusion, in the same order.
  const since = mark(api);
  await saveAll(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions", "tone"]);
  await expectSavedAndRead(page);
  expect(promptOf(api).config.prompt_block_ids).toEqual(["instructions", "tone"]);
  expect(promptOf(api).config.effective_prompt_block_ids).toEqual(["instructions", "tone", "safety_rules", "current_date"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.empty.custom", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  // The instructions block exists in the catalog but is not included in this prompt.
  const api = await open(browserContext, page, seed(standardBlocks(), ["tone", "safety_rules", "current_date"]));
  await showBlocks(page);
  await expect(custom(page).getByText(copy.noCustom, { exact: true })).toBeVisible();
  await expect(custom(page)).not.toContainText(savedText);
  // The other included blocks are listed apart from that message.
  await expect(blockLabels(page)).toHaveText(blockNames);
  await expect(others(page)).not.toContainText(copy.noCustom);await expect(others(page).getByText(copy.noBlocks, { exact: true })).toHaveCount(0);
  expectNoWrites(api);expect(warnings).toEqual([]);

  // Included, but blank.
  const blank = await another(browser, seed([instructionsBlock("  \n "), tone()]));
  await showBlocks(blank.page);
  await expect(custom(blank.page).getByText(copy.noCustom, { exact: true })).toBeVisible();
  await expect(blockLabels(blank.page)).toHaveText([/^\s*Tone/]);
  expect(blank.warnings).toEqual([]);
  await blank.context.close();
});

test("sdk/config.agents.instructions.empty.blocks", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  // Custom text present, no other block included.
  const api = await open(browserContext, page, seed([instructionsBlock(savedText), tone()], ["instructions"]));
  await showBlocks(page);
  await expect(others(page).getByText(copy.noBlocks, { exact: true })).toBeVisible();
  await expect(blockItems(page)).toHaveCount(0);
  await expect(custom(page)).toContainText(savedText);await expect(custom(page).getByText(copy.noCustom, { exact: true })).toHaveCount(0);
  expectNoWrites(api);expect(warnings).toEqual([]);

  // No custom text either: the blocks message is the same.
  const none = await another(browser, seed([tone()], []));
  await showBlocks(none.page);
  await expect(others(none.page).getByText(copy.noBlocks, { exact: true })).toBeVisible();
  await expect(custom(none.page).getByText(copy.noCustom, { exact: true })).toBeVisible();
  expect(none.warnings).toEqual([]);
  await none.context.close();
});

// ---- W16 · Update plain-text instructions ---------------------------------------------------------

test("sdk/config.agents.instructions.draft", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(saveAll(page)).toBeDisabled();await expect(saveSection(page)).toBeDisabled();
  // Typing changes only the local Instructions draft.
  await box(page).fill("Draft instructions, not yet saved.");
  await expect(status(page, "Unsaved changes")).toBeVisible();await expect(saveAll(page)).toBeEnabled();await expect(saveSection(page)).toBeEnabled();
  expectNoWrites(api);
  // Config has nothing to save, and coming back finds the draft.
  await goSection(page, "config");
  await expect(page.getByRole("button", { name: "Save config", exact: true })).toHaveCount(0);
  await goSection(page, "instructions");
  await expect(box(page)).toHaveValue("Draft instructions, not yet saved.");
  // Typing the saved text back is no change.
  await box(page).fill(savedText);
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(saveAll(page)).toBeDisabled();
  // Cancel drops a draft without asking the server to change anything.
  await box(page).fill("Dropped draft.");await expect(status(page, "Unsaved changes")).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).first().click();
  await expect(editButton(page)).toBeVisible();await expect(custom(page)).toContainText(savedText);await expect(custom(page)).not.toContainText("Dropped draft.");
  expectNoWrites(api);
  expect(promptOf(api).blocks[0].body).toBe(savedText);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.clear", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const cases = ["", "   \n "];
  for (const [index, typed] of cases.entries()) {
    const tabPage = index === 0 ? { page, warnings, context: null, api: await open(browserContext, page) } : await another(browser, seed());
    const current = tabPage.page, api = tabPage.api;
    await edit(current);await box(current).fill(typed);
    if (typed) await box(current).blur();
    await expect(status(current, "Unsaved changes")).toBeVisible();
    const since = mark(api);
    await saveAll(current).click();
    // One request: the instructions block leaves the prompt, every other block stays in order, nothing is rewritten.
    const body = await savedBody(api, since);
    expect(body.prompt_block_ids).toEqual(["tone"]);
    expect(body.block_mutations ?? []).toEqual([]);
    expect(body).toMatchObject({ expected_revision: 7, expected_catalog_revision: catalogRevision });
    expect(writeSequence(api, since)).toEqual([putConfig]);
    // Saved: nothing is left unsaved, the text is gone and the other blocks are as they were.
    await expectSavedAndRead(current);await expect(box(current)).toHaveCount(0);
    // Edit has ended with the Save (P15, config.agents.edit.save-done): the saved view shows it.
    await expect(custom(current).getByText(copy.noCustom, { exact: true })).toBeVisible();
    await expect(blockLabels(current)).toHaveText(blockNames);
    expect(promptOf(api).config.prompt_block_ids).toEqual(["tone"]);
    await reloadAndReadBack(current, api, async reloaded => {
      await showBlocks(reloaded);
      await expect(custom(reloaded).getByText(copy.noCustom, { exact: true })).toBeVisible();await expect(blockLabels(reloaded)).toHaveText(blockNames);
    });
    expect(tabPage.warnings).toEqual([]);
    await tabPage.context?.close();
  }
});

test("sdk/config.agents.instructions.save-confirmation", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);
  // The shared Save changes is available only while something is unsaved.
  await expect(saveAll(page)).toBeDisabled();
  await box(page).fill("Instructions saved through the shared Save.");
  await expect(saveAll(page)).toBeEnabled();
  // There is no separate prompt Save inside the section.
  await expect(page.getByRole("tabpanel", { name: "Block Preview", exact: true }).getByRole("button", { name: /save/i })).toHaveCount(0);
  // While the save is pending it is busy: the text cannot change and a second press sends nothing.
  const since = mark(api), held = api.hold(putConfig);
  await saveAll(page).click();await held.held;
  await expect(page.locator('button[aria-busy="true"]:visible')).toHaveText("Save changes");
  await expect(saveAll(page)).toBeDisabled();await expect(box(page)).toBeDisabled();
  await saveAll(page).click({ force: true, timeout: 1000 }).catch(() => {});
  held.release();
  // A confirmed save says so once, in the page's own notice, and successful host completion leaves
  // Edit mode (this row, and P15's config.agents.edit.save-done): the saved view is back.
  await expect(page.getByRole("main").getByText("Changes saved.", { exact: true })).toBeVisible();
  await expectSavedAndRead(page);
  await expect(editButton(page)).toBeFocused();
  await expect(page.getByRole("main").getByText("Changes saved.", { exact: true })).toBeVisible();
  await expect(box(page)).toHaveCount(0);
  await expect(custom(page)).toContainText("Instructions saved through the shared Save.");
  await expectCalls(api, putConfig, 1, since);
  expect(writeSequence(api, since)).toEqual([putConfig]);
  await expect(page.getByText(/prompt saved/i)).toHaveCount(0);
  // The published prompt is read again after the save, and now carries the saved text.
  const afterSave = mark(api);
  await tab(page, "Full Preview").click();
  await expect(published(page)).toContainText("Instructions saved through the shared Save.");
  await expectCalls(api, fullPreview, 1, afterSave);
  await reloadAndReadBack(page, api, async reloaded => { await showBlocks(reloaded);await expect(custom(reloaded)).toContainText("Instructions saved through the shared Save."); });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.rebase", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed([...standardBlocks(), context()], ["instructions", "tone", "safety_rules", "current_date"]));
  await edit(page);await box(page).fill("Text draft kept through a Prompt Builder save.");
  // Prompt Builder saves other blocks: a new selection and order, and the next prompt revision.
  builderSaved(promptOf(api), { blockIds: ["tone", "instructions", "account_context"] });
  expect(promptOf(api).config.revision).toBe(8);
  await expect(box(page)).toHaveValue("Text draft kept through a Prompt Builder save.");
  const since = mark(api);
  await saveSection(page).click();
  // The text is saved against the builder's selection and revision; the instructions keep their place in it.
  const body = await savedBody(api, since);
  expect(body.prompt_block_ids).toEqual(["tone", "instructions", "account_context"]);
  expect(body.expected_revision).toBe(8);expect(body.expected_catalog_revision).toBe(catalogRevision);
  expect(body.block_mutations).toEqual([{ action: "update", block_id: "instructions", expected_revision: 4, body: "Text draft kept through a Prompt Builder save." }]);
  expect(writeSequence(api, since)).toEqual([putConfig]);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await expect(alerts(page)).toHaveCount(0);
  // The page now shows the builder's blocks with the saved text.
  await expect(box(page)).toHaveValue("Text draft kept through a Prompt Builder save.");
  await expect(blockLabels(page)).toHaveText([/^\s*Tone/, /^\s*Safety rules/, /^\s*Account context/, /^\s*Current date/]);
  expect(promptOf(api).config.prompt_block_ids).toEqual(["tone", "instructions", "account_context"]);
  await reloadAndReadBack(page, api, async reloaded => {
    await showBlocks(reloaded);
    await expect(custom(reloaded)).toContainText("Text draft kept through a Prompt Builder save.");
    await expect(blockLabels(reloaded)).toHaveText([/^\s*Tone/, /^\s*Safety rules/, /^\s*Account context/, /^\s*Current date/]);
  });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.reload", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("My conflicting draft.");
  // The saved text changes elsewhere; saving finds the conflict and writes nothing.
  instructionsSavedElsewhere(promptOf(api), "Text saved by someone else.");
  let since = mark(api);
  await saveSection(page).click();
  await expect(conflictNote(page)).toContainText(copy.conflictOwn);
  // One owner: on Instructions the conflict is stated once, here, and the draft is not marked invalid.
  await expect(alerts(page)).toHaveCount(1);await expect(page.getByRole("main").getByText(copy.conflict, { exact: false })).toHaveCount(1);await expect(page.getByRole("main").getByText("Reload instructions before saving.", { exact: false })).toHaveCount(0);
  await expect(box(page)).not.toHaveAttribute("aria-invalid", "true");
  expectNoWrites(api, since);
  await expect(box(page)).toHaveValue("My conflicting draft.");
  // The newer saved text can be read, and copied from, before anything replaces the draft.
  await expect(savedNow(page)).toBeHidden();
  await custom(page).locator("summary", { hasText: "Saved text" }).click();
  await expect(savedNow(page)).toContainText("Text saved by someone else.");
  await expect(box(page)).toHaveValue("My conflicting draft.");await expect(box(page)).toBeEditable();
  // While the conflict stands Save changes is not offered (row save-confirmation: available when "not busy/conflicted").
  // The section Save pressed again here is not silent: nothing is sent, the conflict is announced again (the alert is a
  // new node) and focus goes to Reload instructions.
  await expect(saveAll(page)).toBeDisabled();
  await conflictNote(page).evaluate(element => { (element as HTMLElement).dataset.seen = "before"; });
  since = mark(api);
  await saveSection(page).click();
  await expect(reloadButton(page)).toBeFocused();
  await expect(conflictNote(page)).toContainText(copy.conflictOwn);await expect(conflictNote(page)).not.toHaveAttribute("data-seen", "before");
  await expect(alerts(page)).toHaveCount(1);
  expectNoWrites(api, since);
  // Reload fails first: the conflict and the draft both stay.
  api.failures.set(getBlocks, 503);
  await reloadButton(page).click();
  // The failed reload is said by the same message; there is no second alert.
  await expect(conflictNote(page)).toHaveText(copy.reloadFailed);await expect(alerts(page)).toHaveCount(1);
  await expect(box(page)).toHaveValue("My conflicting draft.");
  // The conflict is still stated, by that same alert, and Reload is still offered.
  await expect(conflictNote(page)).toContainText("The saved instructions changed after you started editing");await expect(reloadButton(page)).toBeVisible();await expect(reloadButton(page)).toBeEnabled();
  // A Save refused now states the conflict in full again, not only the failed reload.
  since = mark(api);
  await expect(saveAll(page)).toBeDisabled();
  await saveSection(page).click();
  await expect(conflictNote(page)).toHaveText(copy.conflictOwn);await expect(reloadButton(page)).toBeFocused();
  expectNoWrites(api, since);
  // Reload succeeds: the latest saved text replaces the draft and the conflict is gone.
  api.failures.delete(getBlocks);
  since = mark(api);
  await reloadButton(page).click();
  await expect(box(page)).toHaveValue("Text saved by someone else.");
  await expect(conflictNote(page)).toHaveCount(0);await expect(reloadButton(page)).toHaveCount(0);
  await expect(custom(page).getByRole("alert")).toHaveCount(0);
  await expect(box(page)).not.toHaveAttribute("aria-invalid", "true");
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(alerts(page)).toHaveCount(0);
  await expectCalls(api, getBlocks, { atLeast: 1 }, since);expectNoWrites(api, since);
  // Editing from the reloaded text saves against the reloaded revisions.
  await box(page).fill("Written after the reload.");
  since = mark(api);
  await saveSection(page).click();
  const body = await savedBody(api, since);
  expect(body).toMatchObject({ expected_revision: 8, block_mutations: [{ action: "update", block_id: "instructions", expected_revision: 5, body: "Written after the reload." }] });
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(promptOf(api).blocks[0].body).toBe("Written after the reload.");
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.refresh-error", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed([...standardBlocks(), context()], ["instructions", "tone", "safety_rules", "current_date"]));
  await edit(page);await box(page).fill("Draft that must not overwrite blindly.");
  // Prompt Builder saved other blocks, and Instructions cannot be read again.
  builderSaved(promptOf(api), { blockIds: ["instructions", "account_context"] });
  api.failures.set(getConfig, 503);
  let since = mark(api);
  await saveSection(page).click();
  // The error says Instructions could not be refreshed. Nothing is written over the unknown state.
  await expect(alerts(page)).toContainText(copy.refreshFailed);
  await expect(alerts(page)).toContainText("Nothing was saved. Your unsaved changes are still available.");
  // The action the message names is there: Save is still available, and it is the retry.
  await expect(saveSection(page)).toBeEnabled();await expect(saveAll(page)).toBeEnabled();
  expectNoWrites(api, since);
  await expect(box(page)).toHaveValue("Draft that must not overwrite blindly.");await expect(status(page, "Unsaved changes")).toBeVisible();
  // The builder's accepted change is untouched.
  expect(promptOf(api).config.prompt_block_ids).toEqual(["instructions", "account_context"]);expect(promptOf(api).config.revision).toBe(8);
  // The read that fails only at the moment of writing (after the pre-save check passed) stops the write as well.
  api.failures.delete(getConfig);
  api.failNth(getConfig, 2, 503);
  since = mark(api);
  await saveSection(page).click();
  await expect(alerts(page)).toContainText(copy.refreshFailed);
  // Save was the retry: it ran the check again (which read the prompt and passed) before the write's own read failed.
  await expectCalls(api, getConfig, 2, since);await expectCalls(api, getBlocks, { atLeast: 2 }, since);
  expectNoWrites(api, since);
  await expect(box(page)).toHaveValue("Draft that must not overwrite blindly.");
  // That check found the builder's newer prompt revision. No detail was read, yet the published prompt loaded
  // at the start is no longer current: Full Preview reads it again.
  const preview = mark(api);
  await tab(page, "Full Preview").click();await expect(published(page)).toBeVisible();
  await expectCalls(api, fullPreview, 1, preview);
  await tab(page, "Block Preview").click();
  // Once Instructions can be read, the same draft saves against the builder's selection and revision.
  since = mark(api);
  await saveSection(page).click();
  const body = await savedBody(api, since);
  expect(body).toMatchObject({ prompt_block_ids: ["instructions", "account_context"], expected_revision: 8, block_mutations: [{ action: "update", block_id: "instructions", expected_revision: 4, body: "Draft that must not overwrite blindly." }] });
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(alerts(page)).toHaveCount(0);
  await expect(blockLabels(page)).toHaveText([/^\s*Safety rules/, /^\s*Account context/, /^\s*Current date/]);
  expect(warnings).toEqual([]);
});

test("sdk/config.instructions.save", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const text = "Answer in two short paragraphs.\nCite the policy you used.";
  const created = { action: "create", block_id: "instructions", block_type: "static", body: text, description: "User-authored guidance for this agent", message: "system", mode: "cached", scope: "conversation", tags: [] };
  const updated = { action: "update", block_id: "instructions", expected_revision: 4, body: text };
  const cases: { name: string; prepare: (api: Api) => void; blockIds: string[]; mutation: Record<string, unknown>; others: RegExp[]; via: (page: Page) => ReturnType<typeof saveAll> }[] = [
    // The block exists and is included: it is updated in place, at its own revision.
    { name: "update", prepare: seed([tone(), instructionsBlock(savedText), safety()]), blockIds: ["tone", "instructions"], mutation: updated, others: [/^\s*Tone/, /^\s*Safety rules/], via: saveAll },
    // No instructions block yet: it is created, and placed where Core will list it. A new block has no order, so it comes after
    // Safety rules, which is fixed in place: a selection that named it before Tone would cross that block, and Core refuses one.
    { name: "create", prepare: seed([tone(), safety()]), blockIds: ["tone", "instructions"], mutation: created, others: [/^\s*Tone/, /^\s*Safety rules/], via: saveSection },
    // The block exists but is not included: it is updated and included again, first.
    { name: "include", prepare: seed([instructionsBlock("Old text, not included."), tone(), safety()], ["tone", "safety_rules"]), blockIds: ["instructions", "tone"], mutation: updated, others: [/^\s*Tone/, /^\s*Safety rules/], via: saveSection },
  ];
  for (const [index, item] of cases.entries()) {
    const tabPage = index === 0 ? { page, warnings, context: null, api: await open(browserContext, page, item.prepare) } : await another(browser, item.prepare);
    const current = tabPage.page, api = tabPage.api;
    await edit(current);await box(current).fill(text);
    const since = mark(api);
    await item.via(current).click();
    // One versioned request, checked against the prompt, catalog and block revisions that were read.
    const body = await savedBody(api, since);
    expect(body, item.name).toEqual({ prompt_block_ids: item.blockIds, expected_revision: 7, expected_catalog_revision: catalogRevision, block_mutations: [item.mutation] });
    expect(writeSequence(api, since), item.name).toEqual([putConfig]);
    // Confirmed by a read, not by the write's answer.
    await expectCalls(api, getBlocks, { atLeast: 1 }, since);
    await expect(alerts(current)).toHaveCount(0);
    // Save changes ends Edit (P15, config.agents.edit.save-done); the section Save stays in it.
    if (item.via === saveAll) await expectSavedAndRead(current);else { await expect(box(current)).toHaveValue(text);await leaveEdit(current); }
    await expect(custom(current)).toContainText("Answer in two short paragraphs.");await expect(custom(current)).toContainText("Cite the policy you used.");
    // The other included blocks are unchanged.
    await expect(blockLabels(current)).toHaveText(item.others);
    const saved = promptOf(api);
    expect(saved.config.prompt_block_ids, item.name).toEqual(item.blockIds);
    expect(saved.blocks.find(block => block.id === "tone")?.body).toBe("Be concise and warm.");expect(saved.blocks.find(block => block.id === "tone")?.revision).toBe(1);
    await reloadAndReadBack(current, api, async reloaded => {
      await showBlocks(reloaded);
      await expect(custom(reloaded)).toContainText("Cite the policy you used.");await expect(blockLabels(reloaded)).toHaveText(item.others);
    });
    expect(tabPage.warnings, item.name).toEqual([]);
    await tabPage.context?.close();
  }
});

test("sdk/config.instructions.conflict-recover", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // Config and Instructions are both unsaved.
  await goSection(page, "config");await enterAgentEdit(page);
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  await description.fill("Description drafted beside conflicting instructions.");
  await goSection(page, "instructions");await box(page).fill("Draft that loses a revision race.");
  // Someone else's save lands between this Save's check and its write, so the versioned write is rejected.
  let raced = false;
  api.setBeforeRequest(async call => { if (!raced && call.method === "PUT" && call.path === `${prompts}`) { raced = true;instructionsSavedElsewhere(promptOf(api), "Winner of the race."); } });
  let since = mark(api);
  await saveAll(page).click();
  // The conflict and the draft stay, Edit stays, and the aggregate save does not go on to Config.
  await expect(conflictNote(page)).toContainText(copy.conflictOwn);await expect(alerts(page)).toHaveCount(1);
  await expect(box(page)).toHaveValue("Draft that loses a revision race.");await expect(box(page)).not.toHaveAttribute("aria-invalid", "true");
  await expect(status(page, "Unsaved changes")).toBeVisible();await expect(editButton(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([putConfig]);
  expect(callsTo(api, patch, since)).toEqual([]);
  expect(promptOf(api).blocks[0].body).toBe("Winner of the race.");
  api.setBeforeRequest(null);
  // What won the race can be read before the draft is replaced.
  await custom(page).locator("summary", { hasText: "Saved text" }).click();
  await expect(savedNow(page)).toContainText("Winner of the race.");
  // On another section the stale write cannot be retried: Save changes is not offered while the conflict stands
  // (row save-confirmation), and the page says why where the user is, with the way to the fix.
  await goSection(page, "config");
  since = mark(api);
  const onConfig = `Couldn’t save changes. ${copy.conflict} Reload instructions before saving. Your unsaved changes are still available.`;
  await expect(saveAll(page)).toBeDisabled();
  await expect(alerts(page)).toHaveText(onConfig);
  expectNoWrites(api, since);
  // Leaving from here: the dialog says the conflict once, in its own sentence, without the page's alert.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(leaveDialog(page)).toBeVisible();
  await expect(leaveDialog(page).getByRole("alert")).toHaveCount(0);await expect(leaveDialog(page)).not.toContainText("Nothing was saved.");
  await leaveDialog(page).getByRole("button", { name: "Close dialog", exact: true }).click();
  // The conflict still stands, so the page still says so where the user is.
  await expect(alerts(page)).toHaveText(onConfig);
  await page.getByRole("main").getByRole("button", { name: "Go to Instructions", exact: true }).click();
  await expect(reloadButton(page)).toBeFocused();
  // On Instructions the conflict has one owner again: the page alert is not repeated above it.
  await expect(alerts(page)).toHaveCount(1);await expect(conflictNote(page)).toContainText(copy.conflictOwn);
  await expect(page.getByRole("main").getByRole("button", { name: /^Go to /, exact: false })).toHaveCount(0);
  await expect(box(page)).toHaveValue("Draft that loses a revision race.");
  // Back on Config the page's alert is there again, for as long as the conflict stands; on Instructions it is not doubled.
  await goSection(page, "config");
  await expect(alerts(page)).toHaveText(onConfig);
  await expect(page.getByRole("main").getByRole("button", { name: "Go to Instructions", exact: true })).toBeVisible();
  await goSection(page, "instructions");
  await expect(alerts(page)).toHaveCount(1);
  // Leaving the agent: the draft cannot be saved until it is reloaded, so the dialog does not offer Save as
  // its main action, says what to do instead, and does not repeat the page's alert.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(leaveDialog(page)).toBeVisible();
  await expect(leaveDialog(page).getByRole("button", { name: "Save changes", exact: true })).toBeDisabled();
  await expect(leaveDialog(page).locator('acorn-button[data-acorn-button-variant="primary"]')).toHaveText("Discard changes");
  await expect(leaveDialog(page)).toContainText("You have unsaved changes in Config and Instructions. The saved instructions changed after you started editing, so this draft can’t be saved from here. Discard or keep editing.");
  // Said once: no alert in the dialog, and the page's refusal is not repeated in it.
  await expect(leaveDialog(page).getByRole("alert")).toHaveCount(0);await expect(leaveDialog(page)).not.toContainText("Reload instructions before saving.");await expect(leaveDialog(page)).not.toContainText("Nothing was saved.");
  expectNoWrites(api, since);
  await leaveDialog(page).getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(leaveDialog(page)).toHaveCount(0);await expect(box(page)).toHaveValue("Draft that loses a revision race.");
  // Reload replaces the draft only once the read has succeeded.
  const read = api.hold(getBlocks);
  since = mark(api);
  await reloadButton(page).click();await read.held;
  await expect(box(page)).toHaveValue("Draft that loses a revision race.");
  await reloadButton(page).click({ force: true, timeout: 1000 }).catch(() => {});
  read.release();
  await expect(box(page)).toHaveValue("Winner of the race.");
  await expect(conflictNote(page)).toHaveCount(0);
  await expectCalls(api, getBlocks, 1, since);
  expectNoWrites(api, since);
  // The Config draft was never dropped, and can now be saved.
  await expect(status(page, "Unsaved changes")).toBeVisible();
  since = mark(api);
  await saveAll(page).click();
  await expectSavedAndRead(page);
  expect(writeSequence(api, since)).toEqual([patch]);
  expect(api.state.configs[specialistId].description).toBe("Description drafted beside conflicting instructions.");
  expect(promptOf(api).blocks[0].body).toBe("Winner of the race.");
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.save-rejected", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await goSection(page, "config");await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Config draft kept after a rejected instruction save.");
  await goSection(page, "instructions");await box(page).fill("Instruction text the server refuses.");
  // The instruction save is refused outright.
  api.failures.set(putConfig, 422);
  let since = mark(api);
  await saveAll(page).click();
  // The alert names the part that failed and why, with Config also unsaved, and leads to the field.
  await expect(alerts(page)).toHaveText(copy.refused);
  // "Go to Instructions" is for a Save pressed elsewhere: it is not offered here, and is on Config.
  await expect(page.getByRole("main").getByRole("button", { name: "Go to Instructions", exact: true })).toHaveCount(0);
  // Edit mode, the text and the other domain's draft are all kept; Config was not sent.
  await expect(editButton(page)).toHaveCount(0);
  await expect(box(page)).toHaveValue("Instruction text the server refuses.");await expect(box(page)).toBeEnabled();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expect(writeSequence(api, since)).toEqual([putConfig]);
  expect(promptOf(api).blocks[0].body).toBe(savedText);
  // A refusal is not a conflict: there is nothing to reload.
  await expect(reloadButton(page)).toHaveCount(0);await expect(conflictNote(page)).toHaveCount(0);
  await goSection(page, "config");
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Config draft kept after a rejected instruction save.");
  await expect(alerts(page)).toHaveText(copy.refused);
  await page.getByRole("main").getByRole("button", { name: "Go to Instructions", exact: true }).click();
  await expect(box(page)).toBeFocused();await expect(alerts(page)).toHaveText(copy.refused);
  // The same Save can be pressed again once the server accepts it: Instructions first, then Config.
  api.failures.delete(putConfig);
  since = mark(api);
  await saveAll(page).click();
  await expectSavedAndRead(page);
  expect(writeSequence(api, since)).toEqual([putConfig, patch]);
  expect(callsTo(api, putConfig, since)[0].body).toMatchObject({ expected_revision: 7, block_mutations: [{ action: "update", block_id: "instructions", expected_revision: 4, body: "Instruction text the server refuses." }] });
  await reloadAndReadBack(page, api, async reloaded => { await showBlocks(reloaded);await expect(custom(reloaded)).toContainText("Instruction text the server refuses."); });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.instructions.target", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  // A specialist: every prompt operation is addressed by its root agent's ID plus its own.
  const api = await open(browserContext, page);
  await expect(published(page)).toBeVisible();
  await edit(page);await box(page).fill("Specialist text, saved after its parents changed.");
  // Its delegation parents change while its instructions are open.
  const otherParent = "90000000-0000-4000-8000-0000000000aa";
  (api.state.configs[specialistId] as { parent_ids?: string[] }).parent_ids = [otherParent];
  const since = mark(api);
  await saveSection(page).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  // Prompt ownership did not move with the parent relationship.
  expect(writeSequence(api, since)).toEqual([putConfig]);
  const promptCalls = callsTo(api, anyPrompt).map(call => call.path);
  expect(promptCalls.length).toBeGreaterThan(0);
  expect(promptCalls.every(path => path.startsWith(`/api/v1/agents/${specialistId}/prompt-blocks`)), promptCalls.join("\n")).toBe(true);
  expect(warnings).toEqual([]);

  // The main agent uses the main-style prompt resource: its own ID, no specialist segment.
  const main = await browser.newContext({ baseURL: test.info().project.use.baseURL }), mainPage = await main.newPage();
  const mainWarnings = acornWarnings(mainPage);
  const { api: mainApi } = await connect(main, mainPage, undefined, api => {
    seedPrompt(api.state, rootId, { blocks: [instructionsBlock("Main agent instructions.", { owner_agent_id: rootId }), tone()] });
    seedPublishedPrompt(api.state, rootId, { direct: "MAIN DIRECT PROMPT" });
  });
  await agentsReady(mainPage);await mainPage.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(mainPage.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await goSection(mainPage, "instructions");
  await expect(published(mainPage)).toContainText("MAIN DIRECT PROMPT");
  expect(await expectBody(mainApi, `POST ${wirePaths.root}/prompt-blocks/preview`)).toMatchObject({ prompt_config: null, invocation_mode: "direct" });
  await edit(mainPage);await expect(box(mainPage)).toHaveValue("Main agent instructions.");
  await box(mainPage).fill("Main agent text.");
  const mainSince = mark(mainApi);
  await saveSection(mainPage).click();
  await expect(status(mainPage, "No unsaved changes")).toBeVisible();
  expect(writeSequence(mainApi, mainSince)).toEqual([`PUT ${wirePaths.root}/prompt-blocks`]);
  expect(callsTo(mainApi, anyPrompt).every(call => call.path.startsWith(`/api/v1/agents/${rootId}/prompt-blocks`))).toBe(true);
  expect(mainApi.state.prompts.get(rootId)!.blocks[0].body).toBe("Main agent text.");
  expect(mainWarnings).toEqual([]);
  await main.close();

  // A system agent listed beside the main agent is addressed the same way: its own ID, no specialist segment. It can be read, not edited.
  const systemId = "90000000-0000-4000-8000-0000000000c1";
  const system = await browser.newContext({ baseURL: test.info().project.use.baseURL }), systemPage = await system.newPage();
  const systemWarnings = acornWarnings(systemPage);
  const { api: systemApi } = await connect(system, systemPage, undefined, api => {
    api.state.roots.push({ id: systemId, name: "system-helper", display_name: "System helper", description: "Built in", metadata: {}, is_system: true });
    api.state.configs[systemId] = config("system-helper") as never;
    seedPrompt(api.state, systemId, { blocks: [instructionsBlock("System agent instructions.", { owner_agent_id: systemId }), tone()] });
    seedPublishedPrompt(api.state, systemId, { direct: "SYSTEM DIRECT PROMPT" });
  });
  await agentsReady(systemPage);await systemPage.getByRole("link", { name: "System helper", exact: true }).click();
  await expect(systemPage.locator("#agents-page-heading")).toContainText("System helper");
  await goSection(systemPage, "instructions");
  await expect(published(systemPage)).toContainText("SYSTEM DIRECT PROMPT");
  expect(await expectBody(systemApi, `POST /api/v1/agents/${systemId}/prompt-blocks/preview`)).toMatchObject({ prompt_config: null, invocation_mode: "direct" });
  await showBlocks(systemPage);
  await expect(custom(systemPage)).toContainText("System agent instructions.");
  await expect(blockLabels(systemPage)).toHaveText([/^\s*Tone/]);
  await expect(editButton(systemPage)).toBeDisabled();await expect(box(systemPage)).toHaveCount(0);
  const systemCalls = callsTo(systemApi, anyPrompt).filter(call => call.path.includes(systemId)).map(call => call.path);
  expect(systemCalls.length).toBeGreaterThan(0);
  expect(systemCalls.every(path => path.startsWith(`/api/v1/agents/${systemId}/prompt-blocks`)), systemCalls.join("\n")).toBe(true);
  expectNoWrites(systemApi);
  expect(systemWarnings).toEqual([]);
  await system.close();
});

// ---- Beyond the 24 rows: write outcomes the lessons from earlier scenes call for -------------------

test("p09/an unconfirmed instruction save is checked, not re-sent", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("Saved, but the confirming read failed.");
  // The write is accepted; the read that would confirm it fails.
  api.failAfter({ write: putConfig, read: getBlocks, status: 503, times: 1 });
  let since = mark(api);
  await saveSection(page).click();
  await expect(alerts(page)).toContainText("Couldn’t confirm the save.");
  expect(writeSequence(api, since)).toEqual([putConfig]);
  await expect(box(page)).toHaveValue("Saved, but the confirming read failed.");
  // Save again reads the agent back, finds the text saved, and sends nothing.
  since = mark(api);
  await saveSection(page).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(alerts(page)).toHaveCount(0);
  expectNoWrites(api, since);
  // The instruction text on the page is the dedicated block's alone (Tone shares its lane), and Full Preview
  // now shows the prompt that is saved, read again.
  await expect(box(page)).toHaveValue("Saved, but the confirming read failed.");
  await tab(page, "Full Preview").click();
  await expect(published(page)).toContainText("Saved, but the confirming read failed.");await expect(published(page)).not.toContainText(savedText);
  await expectCalls(api, fullPreview, { atLeast: 1 }, since);
  await tab(page, "Block Preview").click();
  // A later edit is saved against the revisions that first save produced, with no false conflict.
  await box(page).fill("A second edit after the unconfirmed one.");
  since = mark(api);
  await saveSection(page).click();
  expect(await savedBody(api, since)).toMatchObject({ expected_revision: 8, block_mutations: [{ action: "update", block_id: "instructions", expected_revision: 5, body: "A second edit after the unconfirmed one." }] });
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(warnings).toEqual([]);
});

test("p09/an instruction save that was answered but not applied keeps the draft and can be sent again", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("Answered, never applied.");
  api.setWritesEnabled(false);
  let since = mark(api);
  await saveSection(page).click();
  await expect(alerts(page)).toContainText("Your changes weren’t saved.");
  expect(writeSequence(api, since)).toEqual([putConfig]);
  await expect(box(page)).toHaveValue("Answered, never applied.");await expect(status(page, "Unsaved changes")).toBeVisible();
  await expect(reloadButton(page)).toHaveCount(0);
  // The read showed the old text, so this is not a conflict: the same draft is sent again, once.
  api.setWritesEnabled(true);
  since = mark(api);
  await saveSection(page).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(writeSequence(api, since)).toEqual([putConfig]);
  expect(promptOf(api).blocks[0].body).toBe("Answered, never applied.");
  expect(warnings).toEqual([]);
});

test("p09/another agent's late published prompt is not shown", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(browserContext, page, undefined, api => {
    seed()(api);seedPublishedPrompt(api.state, specialistId, { direct: "SPECIALIST PROMPT" });
    seedPrompt(api.state, rootId, { blocks: [instructionsBlock("Main agent instructions."), tone()] });seedPublishedPrompt(api.state, rootId, { direct: "MAIN PROMPT" });
  });
  await openSpecialist(page);
  const late = api.hold(fullPreview);
  await goSection(page, "instructions");await late.held;
  // Leave for the main agent while the specialist's prompt is still loading.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await agentsReady(page);await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await goSection(page, "instructions");
  await expect(published(page)).toContainText("MAIN PROMPT");
  late.release();
  await page.waitForTimeout(300);
  await expect(published(page)).toContainText("MAIN PROMPT");await expect(published(page)).not.toContainText("SPECIALIST PROMPT");
  expect(warnings).toEqual([]);
});

test("p09/cancelling during a conflict shows the latest saved text and the next edit starts from it", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("Draft that will be cancelled.");
  instructionsSavedElsewhere(promptOf(api), "Newer saved text.");
  await saveSection(page).click();
  await expect(reloadButton(page)).toBeVisible();
  // Cancel drops the draft. The page then shows what is saved now, not the text the draft started from.
  let since = mark(api);
  await page.getByRole("button", { name: "Cancel", exact: true }).first().click();
  await expect(editButton(page)).toBeVisible();
  await expect(custom(page)).toContainText("Newer saved text.");await expect(custom(page)).not.toContainText(savedText);
  expectNoWrites(api, since);
  // Editing again starts clean from that text, with no conflict left over.
  await edit(page);
  await expect(box(page)).toHaveValue("Newer saved text.");await expect(reloadButton(page)).toHaveCount(0);
  await expect(box(page)).not.toHaveAttribute("aria-invalid", "true");await expect(status(page, "No unsaved changes")).toBeVisible();
  await box(page).fill("Edited after the cancel.");
  since = mark(api);
  await saveSection(page).click();
  expect(await savedBody(api, since)).toMatchObject({ expected_revision: 8, block_mutations: [{ action: "update", block_id: "instructions", expected_revision: 5, body: "Edited after the cancel." }] });
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(warnings).toEqual([]);
});

test("p09/surrounding whitespace is not part of the instruction text", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);
  // Leaving the field removes whitespace around the text, so the draft is what a read of the saved text returns.
  await box(page).fill("  Padded text.\nSecond line.  \n\n");await box(page).blur();
  await expect(box(page)).toHaveValue("Padded text.\nSecond line.");
  const since = mark(api);
  await saveSection(page).click();
  expect((await savedBody(api, since)).block_mutations).toEqual([{ action: "update", block_id: "instructions", expected_revision: 4, body: "Padded text.\nSecond line." }]);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  // The saved text with padding typed around it is no change once the field is left.
  const afterSave = mark(api);
  await box(page).fill("  Padded text.\nSecond line. ");await expect(status(page, "Unsaved changes")).toBeVisible();
  await box(page).blur();
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(saveAll(page)).toBeDisabled();
  expectNoWrites(api, afterSave);
  expect(callsTo(api, putConfig, since)).toHaveLength(1);
  expect(warnings).toEqual([]);
});

test("p09/the instructions field grows with its text, up to 40 rows or a share of the viewport", { tag: '@viewport-matrix' }, async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // A tall window: the limit is 40 rows.
  await page.setViewportSize({ width: 1440, height: 1800 });
  await edit(page);
  // Short text: the minimum height.
  await expect(box(page)).toHaveAttribute("rows", "12");
  // Twenty-five lines fit without a scroller inside the field.
  await box(page).fill(Array.from({ length: 25 }, (_, index) => `Line ${index + 1}`).join("\n"));
  await expect(box(page)).toHaveAttribute("rows", "26");
  expect(await box(page).evaluate(element => element.scrollHeight <= element.clientHeight + 1)).toBe(true);
  // Very long text stops growing at the maximum.
  await box(page).fill(Array.from({ length: 120 }, (_, index) => `Line ${index + 1}`).join("\n"));
  await expect(box(page)).toHaveAttribute("rows", "40");
  // One long paragraph counts by the lines it wraps to, not as one line.
  await box(page).fill("word ".repeat(1200).trim());
  expect(Number(await box(page).getAttribute("rows"))).toBeGreaterThan(20);
  // An ordinary desktop window: up to about 70% of its height, well past 22 rows.
  await page.setViewportSize({ width: 1440, height: 900 });
  await box(page).fill(Array.from({ length: 120 }, (_, index) => `Line ${index + 1}`).join("\n"));
  await expect.poll(async () => Number(await box(page).getAttribute("rows"))).toBeLessThan(40);
  expect(Number(await box(page).getAttribute("rows"))).toBeGreaterThan(24);
  expect((await box(page).boundingBox())!.height).toBeLessThan(900 * 0.75);
  // On a phone the same long text does not make the field taller than about half the screen.
  if (responsiveCoverage()) {
    await page.setViewportSize({ width: 390, height: 844 });
    await box(page).fill(Array.from({ length: 120 }, (_, index) => `Line ${index + 1}`).join("\n"));
    await expect.poll(async () => Number(await box(page).getAttribute("rows"))).toBeLessThanOrEqual(22);
    expect(Number(await box(page).getAttribute("rows"))).toBeGreaterThanOrEqual(12);
    expect((await box(page).boundingBox())!.height).toBeLessThan(844 * 0.62);
  }
  expectNoWrites(api);expect(warnings).toEqual([]);
});

test("p09/cancel after an unconfirmed save shows the saved instruction text, and the next edit starts clean", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("Accepted, never confirmed.");
  api.failAfter({ write: putConfig, read: getBlocks, status: 503, times: 1 });
  let since = mark(api);
  await saveSection(page).click();
  await expect(alerts(page)).toContainText("Couldn’t confirm the save.");
  expect(writeSequence(api, since)).toEqual([putConfig]);
  // Cancel reads the agent back: the page shows what is saved, which is the accepted text and nothing from other blocks.
  since = mark(api);
  await page.getByRole("button", { name: "Cancel", exact: true }).first().click();
  await expect(editButton(page)).toBeVisible();
  await expect(custom(page)).toContainText("Accepted, never confirmed.");
  await expect(custom(page)).not.toContainText(savedText);await expect(custom(page)).not.toContainText("Be concise and warm.");
  // Editing again starts from it with nothing unsaved; nothing is sent that would revert the accepted write.
  await edit(page);
  await expect(box(page)).toHaveValue("Accepted, never confirmed.");
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(saveAll(page)).toBeDisabled();
  expectNoWrites(api, since);
  expect(promptOf(api).blocks[0].body).toBe("Accepted, never confirmed.");
  expect(warnings).toEqual([]);
});

test("p09/a write refused only because other blocks were saved at that moment is not a conflict", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed([...standardBlocks(), context()], ["instructions", "tone", "safety_rules", "current_date"]));
  await edit(page);await box(page).fill("Draft kept through a builder save.");
  // Prompt Builder saves other blocks between this Save's last read and its write: only the prompt revision is stale.
  let raced = false;
  api.setBeforeRequest(async call => { if (!raced && call.method === "PUT" && call.path === `${prompts}`) { raced = true;builderSaved(promptOf(api), { blockIds: ["instructions", "account_context"] }); } });
  let since = mark(api);
  await saveSection(page).click();
  // Nothing was saved and the reason is said, but the instructions did not change: no conflict, nothing to reload.
  await expect(alerts(page)).toHaveText("Couldn’t save changes. The prompt’s other blocks were saved at the same moment, so nothing was saved. Save again. Your unsaved changes are still available.");
  await expect(conflictNote(page)).toHaveCount(0);await expect(reloadButton(page)).toHaveCount(0);
  await expect(box(page)).toHaveValue("Draft kept through a builder save.");await expect(status(page, "Unsaved changes")).toBeVisible();
  expect(writeSequence(api, since)).toEqual([putConfig]);
  expect(promptOf(api).blocks[0].body).toBe(savedText);
  api.setBeforeRequest(null);
  // Save again: one write, against the builder's selection and revision.
  since = mark(api);
  await saveSection(page).click();
  expect(await savedBody(api, since)).toMatchObject({ prompt_block_ids: ["instructions", "account_context"], expected_revision: 8, block_mutations: [{ action: "update", block_id: "instructions", expected_revision: 4, body: "Draft kept through a builder save." }] });
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(alerts(page)).toHaveCount(0);
  await expect(blockLabels(page)).toHaveText([/^\s*Safety rules/, /^\s*Account context/, /^\s*Current date/]);
  expect(warnings).toEqual([]);
});

test("p09/instructions removed from the prompt elsewhere are a conflict, not silently put back", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("Draft that would restore the block.");
  // Another admin takes the instructions out of the prompt. The block itself, and its revision, are untouched.
  builderSaved(promptOf(api), { blockIds: ["tone", "safety_rules", "current_date"] });
  const since = mark(api);
  await saveSection(page).click();
  await expect(conflictNote(page)).toContainText(copy.conflictOwn);
  expectNoWrites(api, since);
  expect(promptOf(api).config.prompt_block_ids).toEqual(["tone"]);
  // What is saved now is no instructions at all, and it says so.
  await custom(page).locator("summary", { hasText: "Saved text" }).click();
  await expect(savedNow(page).getByText("The saved agent instructions are now empty.", { exact: true })).toBeVisible();
  await reloadButton(page).click();
  await expect(box(page)).toHaveValue("");await expect(conflictNote(page)).toHaveCount(0);await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(warnings).toEqual([]);
});

test("p09/cancel during a conflict when the saved instructions cannot be read says so and offers the read again", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("Draft that will be cancelled.");
  instructionsSavedElsewhere(promptOf(api), "Newer saved text.");
  await saveSection(page).click();
  await expect(reloadButton(page)).toBeVisible();
  // Cancel drops the draft, but the read of what is saved now fails.
  api.failures.set(getBlocks, 503);
  await page.getByRole("button", { name: "Cancel", exact: true }).first().click();
  await expect(editButton(page)).toBeVisible();
  // The older text is not presented as saved without a word: the page says it may be out of date.
  await expect(custom(page)).toContainText("Couldn’t load the latest saved instructions. The text shown may be out of date.");
  await expect(custom(page)).toContainText(savedText);
  // Reading again, once it works, shows the saved text and the message goes.
  api.failures.delete(getBlocks);
  const since = mark(api);
  await reloadButton(page).click();
  await expect(custom(page)).toContainText("Newer saved text.");await expect(custom(page)).not.toContainText(savedText);
  await expect(custom(page).getByText("Couldn’t load the latest saved instructions.", { exact: false })).toHaveCount(0);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("p09/a Config save makes Full Preview read the published prompt again", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await expect(published(page)).toContainText(savedText);
  // The agent's name and description are part of its prompt.
  await goSection(page, "config");await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("A description that feeds the prompt.");
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  const since = mark(api);
  await goSection(page, "instructions");await tab(page, "Full Preview").click();
  await expect(published(page)).toBeVisible();
  await expectCalls(api, fullPreview, 1, since);
  expect(callsTo(api, fullPreview, since)[0].body).toEqual({ prompt_config: null, invocation_mode: "direct" });
  expect(warnings).toEqual([]);
});

test("p09/a save alert from another section is not hidden because the instructions are in conflict", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("Conflicting draft.");
  instructionsSavedElsewhere(promptOf(api), "Newer elsewhere.");
  await saveSection(page).click();
  await expect(reloadButton(page)).toBeVisible();
  // While that conflict stands, a Config save fails for a reason of its own.
  await goSection(page, "config");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Config draft that fails.");
  api.failures.set(patch, 422);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(alerts(page)).toHaveText("Couldn’t save changes. Your unsaved changes are still available.");
  // Visiting Instructions, where the conflict has its own message, does not take the Config alert away.
  await goSection(page, "instructions");
  await expect(conflictNote(page)).toContainText(copy.conflictOwn);
  await goSection(page, "config");
  await expect(alerts(page)).toHaveText("Couldn’t save changes. Your unsaved changes are still available.");
  // Nor does the leave dialog opened here. It states the conflict in its own sentence and does not repeat the page's
  // alert (one owner per message, PR #46 review F7): the alert is still on the page when the dialog closes.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(leaveDialog(page)).toContainText("so this draft can’t be saved from here.");
  await expect(leaveDialog(page).getByRole("alert")).toHaveCount(0);
  await leaveDialog(page).getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(alerts(page)).toHaveText("Couldn’t save changes. Your unsaved changes are still available.");
  expect(warnings).toEqual([]);
});

test("p09/Save changes in the leave dialog that discovers the conflict says so there and stops offering Save", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("Draft, conflict not yet known.");
  instructionsSavedElsewhere(promptOf(api), "Newer elsewhere.");
  // Nothing has found the conflict yet: the dialog offers Save as usual.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(leaveDialog(page)).toBeVisible();
  await expect(leaveDialog(page).locator('acorn-button[data-acorn-button-variant="primary"]')).toHaveText("Save changes");
  const since = mark(api);
  await leaveDialog(page).getByRole("button", { name: "Save changes", exact: true }).click();
  // That Save is refused. The dialog stays, says why in its own sentence, and Save is no longer its action.
  await expect(leaveDialog(page)).toContainText("You have unsaved changes in Instructions. The saved instructions changed after you started editing, so this draft can’t be saved from here. Discard or keep editing.");
  await expect(leaveDialog(page).getByRole("button", { name: "Save changes", exact: true })).toBeDisabled();
  await expect(leaveDialog(page).locator('acorn-button[data-acorn-button-variant="primary"]')).toHaveText("Discard changes");
  expectNoWrites(api, since);
  const close = leaveDialog(page).getByRole("button", { name: "Close dialog", exact: true });
  await expect(close).toBeFocused();
  await close.click();
  await expect(conflictNote(page)).toContainText(copy.conflictOwn);await expect(reloadButton(page)).toBeVisible();
  await expect(box(page)).toHaveValue("Draft, conflict not yet known.");
  expect(warnings).toEqual([]);
});

test("p09/instruction headings retain hierarchy and block controls use native typography", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  await open(browserContext, page);
  await expect(fullPanel(page).locator('acorn-content-preview').getByRole('region', { name: 'Published prompt: rendered', exact: true })).toBeVisible();
  await showBlocks(page);
  const title = page.getByRole("heading", { name: "Instructions", level: 2, exact: true });
  await expect(page.locator('acorn-heading[size="xl"]').filter({ has: title })).toBeVisible();
  const size = (name: string, level: number) => page.getByRole("main").getByRole("heading", { name, level, exact: true }).evaluate(element => parseFloat(getComputedStyle(element).fontSize));
  const section = await size("Instructions", 2);
  expect(section).toBeGreaterThan(await size("Agent instructions", 3));
  expect(section).toBeGreaterThan(await size("Other prompt blocks", 3));
  const blockLabel = await toggle(page, "Tone").evaluate(element => getComputedStyle(element).fontSize);
  expect(blockLabel).toBe("13px");
  expect(warnings).toEqual([]);
});

test("p09/instruction text over 64,000 characters is stated on the field and refuses Save before any request", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);
  const error = "Agent instructions can have up to 64,000 characters. This text has 64,001.";
  // At the limit the field has no error and the text can be saved.
  await box(page).fill("x".repeat(64_000));
  await expect(box(page)).not.toHaveAttribute("aria-invalid", "true");
  await expect(custom(page).getByText(error, { exact: true })).toHaveCount(0);
  // One character more: stated on the field as it is typed.
  await box(page).fill("x".repeat(64_001));
  await expect(box(page)).toHaveAttribute("aria-invalid", "true");
  await expect(custom(page).getByText(error, { exact: true })).toBeVisible();
  // Save is refused with nothing read or written, the reason is given, and focus comes to the field.
  const since = mark(api);
  await box(page).blur();
  await saveSection(page).click();
  await expect(page.getByRole("main").getByRole("alert").filter({ hasText: error })).toContainText(`${error} Nothing was saved. Your unsaved changes are still available.`);
  await expect(box(page)).toBeFocused();
  expect(api.calls.slice(since), "no request at all").toHaveLength(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // Shortened, it saves.
  await box(page).fill("y".repeat(64_000));
  await expect(box(page)).not.toHaveAttribute("aria-invalid", "true");
  await saveSection(page).click();
  expect(((await savedBody(api, since)).block_mutations as { body: string }[])[0].body).toHaveLength(64_000);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(warnings).toEqual([]);
});

// ---- Fix B: Core's rules for a save, and a Save that stopped after Prompt Builder ------------------

test("p09/a save refused only because the block catalog changed at that moment is not a conflict, and the next Save sends the revision it read", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed([...standardBlocks(), context()], ["instructions", "tone"]));
  await edit(page);await box(page).fill("Draft kept through a catalog change.");
  // A block is edited elsewhere between this Save's last read and its write: only the catalog's revision is stale, and Core checks it first.
  let raced = false;
  api.setBeforeRequest(async call => { if (!raced && call.method === "PUT" && call.path === `${prompts}`) { raced = true;nextCatalogRevision(promptOf(api)); } });
  let since = mark(api);
  await saveSection(page).click();
  await expect(alerts(page)).toHaveText("Couldn’t save changes. The prompt’s other blocks were saved at the same moment, so nothing was saved. Save again. Your unsaved changes are still available.");
  // The instructions did not change: no conflict, nothing to reload, and the draft is kept.
  await expect(conflictNote(page)).toHaveCount(0);await expect(reloadButton(page)).toHaveCount(0);
  await expect(box(page)).toHaveValue("Draft kept through a catalog change.");await expect(status(page, "Unsaved changes")).toBeVisible();
  expect((await savedBody(api, since)).expected_catalog_revision).toBe(catalogRevision);
  expect(promptOf(api).config.catalog_revision).not.toBe(catalogRevision);
  expect(promptOf(api).blocks.find(block => block.id === "instructions")?.body).toBe(savedText);
  api.setBeforeRequest(null);
  // Save again: one write, with the catalog revision that refusal's read found.
  since = mark(api);
  const current = promptOf(api).config.catalog_revision;
  await saveSection(page).click();
  expect(await savedBody(api, since)).toMatchObject({ expected_revision: 7, expected_catalog_revision: current, block_mutations: [{ action: "update", block_id: "instructions", expected_revision: 4, body: "Draft kept through a catalog change." }] });
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(alerts(page)).toHaveCount(0);
  // A catalog that changed before Save was pressed is simply read: one write, no message.
  await box(page).fill("A second draft.");
  nextCatalogRevision(promptOf(api));
  const moved = promptOf(api).config.catalog_revision;
  since = mark(api);
  await saveSection(page).click();
  expect((await savedBody(api, since)).expected_catalog_revision).toBe(moved);
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(alerts(page)).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("p09/when Prompt Builder saved and the instructions then conflict, the section's note and the page's alert agree about what was saved", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(browserContext, page, undefined, api => {
    seedBuilderPrompt(api.state, specialistId, { blocks: [instructionsBlock(savedText), builderBlock("tone", "conversation_context", { label: "Tone" }), builderBlock("glossary", "conversation_context", { label: "Glossary" })], blockIds: ["instructions", "tone"] });
  });
  await openSpecialist(page, "instructions");await expect(tab(page, "Full Preview")).toBeVisible();
  await edit(page);await box(page).fill("My draft of the instructions.");
  // A Prompt Builder change and a text draft, both unsaved.
  await page.getByRole("button", { name: "Open Prompt Builder", exact: true }).click();
  const library = page.getByRole("region", { name: "Block library", exact: true });
  await library.getByRole("checkbox", { name: "Glossary", exact: true }).check();
  // As the builder's save lands, the saved instructions change: the text draft is now in conflict.
  const changed = instructionsChangeWithBuilderSave(api, specialistId, wirePaths.specialist, "Saved by someone else.");
  let since = mark(api);
  await saveAll(page).click();
  await expect(conflictNote(page)).toBeVisible();
  expect(changed()).toBe(true);
  api.setBeforeRequest(null);
  // One write: the builder's. The text was not written over the newer text.
  const sent = callsTo(api, putConfig, since);
  expect(sent.map(call => call.body.prompt_block_ids)).toEqual([["instructions", "tone", "glossary"]]);
  expect(promptOf(api).blocks.find(block => block.id === "instructions")?.body).toBe("Saved by someone else.");
  // The section's note states the conflict and its way out, and does not say nothing was saved: Prompt Builder was.
  await expect(conflictNote(page)).toHaveText("The saved instructions changed after you started editing. Reloading replaces your draft.");
  // The page's alert says what was saved and what was not. Nowhere does the page say nothing was saved.
  const pageAlert = alerts(page).filter({ hasText: "Prompt Builder" });
  await expect(pageAlert).toHaveCount(1);
  await expect(pageAlert).toContainText(/Saved Prompt Builder/);await expect(pageAlert).toContainText(/Instructions/);
  await expect(page.getByRole("main")).not.toContainText("Nothing was saved");
  await expect(page.getByRole("main")).not.toContainText(/rolled back/);
  // The conflict is stated once on this section, beside its action; the draft is kept.
  await expect(page.getByRole("main").getByText("The saved instructions changed after you started editing.", { exact: false })).toHaveCount(1);
  await expect(box(page)).toHaveValue("My draft of the instructions.");await expect(status(page, "Unsaved changes")).toBeVisible();
  // The section's own Save cannot save a text in conflict: it writes nothing at all, and now the note says so, because that Save saved nothing.
  since = mark(api);
  await saveSection(page).click();
  await expect(conflictNote(page)).toContainText(copy.conflictOwn);
  expectNoWrites(api, since);
  // Reload instructions takes the newer text; the builder's change is saved, so nothing is left unsaved.
  await reloadButton(page).click();
  await expect(box(page)).toHaveValue("Saved by someone else.");
  await expect(conflictNote(page)).toHaveCount(0);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(promptOf(api).config.prompt_block_ids).toEqual(["instructions", "tone", "glossary"]);
  expect(warnings).toEqual([]);
});

test("p09/a Reload instructions that fails keeps focus on Reload instructions", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("My conflicting draft.");
  instructionsSavedElsewhere(promptOf(api), "Text saved by someone else.");
  await saveSection(page).click();
  await expect(conflictNote(page)).toContainText(copy.conflictOwn);
  // The read fails: the button was disabled while it ran, and focus must not be left on the page behind it.
  api.failures.set(getBlocks, 503);
  await reloadButton(page).focus();
  await page.keyboard.press("Enter");
  await expect(conflictNote(page)).toHaveText(copy.reloadFailed);
  await expect(reloadButton(page)).toBeEnabled();await expect(reloadButton(page)).toBeFocused();
  // Pressed again from where focus is, with the read answering: the draft is replaced and focus goes to the text.
  api.failures.delete(getBlocks);
  await page.keyboard.press("Enter");
  await expect(box(page)).toHaveValue("Text saved by someone else.");await expect(box(page)).toBeFocused();
  expect(warnings).toEqual([]);
});

test("p09/after a section Save saved something during the conflict, the conflict's note no longer says nothing was saved", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await edit(page);await box(page).fill("My conflicting draft.");
  instructionsSavedElsewhere(promptOf(api), "Text saved by someone else.");
  await saveSection(page).click();
  // The refused Save saved nothing, and the note says so.
  await expect(conflictNote(page)).toHaveText(copy.conflictOwn);
  // Config is saved on its own while the conflict stands.
  await goSection(page, "config");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Saved during the conflict.");
  const since = mark(api);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expectCalls(api, patch, 1, since);
  await expect(page.getByRole("button", { name: "Save config", exact: true })).toHaveCount(0);
  // Back on Instructions the conflict still stands, with its way out, but nothing claims that nothing was saved.
  await goSection(page, "instructions");
  await expect(conflictNote(page)).toHaveText("The saved instructions changed after you started editing. Reloading replaces your draft.");
  await expect(page.getByRole("main")).not.toContainText("Nothing was saved");
  await expect(box(page)).toHaveValue("My conflicting draft.");await expect(reloadButton(page)).toBeVisible();
  // A Save refused for the conflict after that saved nothing, and the note says so again.
  await saveSection(page).click();
  await expect(conflictNote(page)).toHaveText(copy.conflictOwn);
  expect(warnings).toEqual([]);
});
