import { responsiveCoverage } from '../viewport-lanes';
import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import type { Browser, BrowserContext, Locator, Page } from "@playwright/test";
import { callsTo, connect, expect, expectCalls, expectNoWrites, expectSavedAndRead, mark, openSpecialist, reloadAndReadBack, rootId, specialistId, test, wirePaths, writes } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { builderSaved, instructionsBlock, instructionsSavedElsewhere, nextCatalogRevision, seedPublishedPrompt } from "../../fixtures/sdk/instructions";
import { builderBlock, renderedRuntime, requiredBlock, requiredRuntimeBlock, seedBuilderPrompt } from "../../fixtures/sdk/prompt-builder";
import { catalogRevision } from "../../fixtures/sdk/state";
import type { WirePromptBlock } from "../../fixtures/sdk/state";

// P10 · Prompt Builder composition and preview — 35 behaviors, listed in docs/workflows/scenes/p10.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// The builder reads the prompt with `prompts.get_config` and `prompts.list_blocks`, previews a draft
// with `prompts.preview`, and saves with `prompts.save` (ordered block IDs, staged block mutations,
// both expected revisions) from the page's own Save changes. It has no Save of its own.
//
// Where things are, by role:
//     region "Block library"     searchbox, one checkbox per optional block, "View <name> details"
//     region "Prompt order"      one group per lane; an ordered list per run of blocks that can be
//                                reordered among themselves, and fixed rows for the others
// Editing a block's text and creating a block are P11's (p11-prompt-block.spec.ts). An included block
// whose text can be edited shows it in P11's "Prompt text" field, not as read-only source.

type Api = SdkApiFixture;
/** Console warnings a test must not produce: Acorn diagnostics and Vue warnings. */
function acornWarnings(page: Page) {
  const warnings: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && (message.text().includes("acorn-") || message.text().includes("[Vue warn]"))) warnings.push(message.text()); });
  return warnings;
}
const prompts = `${wirePaths.specialist}/prompt-blocks`;
const putConfig = `PUT ${prompts}`, getConfig = `GET ${prompts}`, getBlocks = `GET ${prompts}`, postPreview = `POST ${prompts}/preview`, fullPreview = `POST ${prompts}/preview`;
const patch = `PATCH ${wirePaths.specialist}`;

const savedText = "Authoritative saved instructions.";
const text = {
  tone: "Be concise and warm.", account: "The account is on the Pro plan.", escalation: "Escalate refund requests over $500.",
  glossary: "A seat is one licensed user.", safety: "Never share secrets.", orders: "Orders for {{ user_name }}.", signOff: "Close with the team name.", houseStyle: "Use short paragraphs.",
};
/**
 * The seeded catalog, in Core's catalog order. A block's lane follows from its type and message, and a
 * block that cannot be reordered is an anchor that splits its lane into slots (the fixture derives
 * both as Core does). Saved selection: the instructions, Tone, Account context.
 *   Agent instructions    the instructions, House style (the one optional fixed-text block)
 *   Conversation context  slot 0: Tone, Account context, Escalation steps · Safety rules (required) · slot 1: Glossary
 *   User-turn context     slot 0: Recent orders (not duplicable) · Current date (required, filled in at run time)
 *   Reminders             Sign-off (removable, but its text and position are fixed)
 */
const catalog = (): WirePromptBlock[] => [
  instructionsBlock(savedText),
  builderBlock("house_style", "agent_instructions", { label: "House style", description: "How replies are laid out", body: text.houseStyle, category: "style" }),
  builderBlock("tone", "conversation_context", { label: "Tone", description: "How the agent sounds", body: text.tone, category: "style", tags: ["voice"] }),
  builderBlock("account_context", "conversation_context", { label: "Account context", description: "Facts about the account", body: text.account, category: "account", tags: ["billing"] }),
  builderBlock("escalation", "conversation_context", { label: "Escalation steps", description: "When to hand over to a person", body: text.escalation, category: "support", tags: ["handover"] }),
  requiredBlock("safety_rules", "conversation_context", { label: "Safety rules", description: "Rules every agent follows", body: text.safety }),
  builderBlock("glossary", "conversation_context", { label: "Glossary", description: "Product terms", body: text.glossary, category: "reference" }),
  builderBlock("recent_orders", "user_turn_context", { label: "Recent orders", description: "The customer’s latest orders", body: text.orders, category: "account", capabilities: { can_duplicate: false } }),
  requiredRuntimeBlock("current_date", "user_turn_context", { label: "Current date", description: "Today’s date, added when the agent runs" }),
  builderBlock("sign_off", "reminders", { label: "Sign-off", description: "House closing line", body: text.signOff, category: "style", capabilities: { can_edit: false, can_reorder: false, can_duplicate: false } }),
];
const savedIds = ["instructions", "tone", "account_context"];
const seed = (blocks: WirePromptBlock[] = catalog(), blockIds: string[] = savedIds) => (api: Api) => { seedBuilderPrompt(api.state, specialistId, { blocks, blockIds }); };
const promptOf = (api: Api) => api.state.prompts.get(specialistId)!;
const optionalNames = ["House style", "Tone", "Account context", "Escalation steps", "Glossary", "Recent orders", "Sign-off"];

const copy = {
  intro: "Choose the blocks this prompt includes and their order.",
  hiddenDirty: "Unsaved prompt changes",
  loading: "Loading prompt blocks…",
  libraryFailed: "Couldn’t load the block library.",
  settingsFailed: "Couldn’t load the prompt settings.",
  noMatch: "No blocks match your search.",
  noneSelected: "No optional blocks are selected.",
  runtime: "This block is filled in when the agent runs. It has no source text.",
  managed: "Managed block. Its source can’t be edited.",
  removeMessage: (name: string) => `This removes ${name} from this prompt only. You can add it again from the block library.`,
  draftNote: "Preview the prompt assembled from the selected blocks.",
  nothingToPreview: "Nothing to preview yet. Select blocks that have text.",
  refreshing: "Generating the preview…",
  previewFailed: "Couldn’t generate the preview.",
  stale: "The draft changed after this preview was made. Generate a new preview to update it.",
  savedInstructions: "AgentFlow’s preview uses the saved agent instructions, not your unsaved text.",
  saving: "Saving prompt blocks…",
  conflict: "The saved prompt changed after you opened Prompt Builder. Nothing was saved. Reloading replaces your Prompt Builder changes.",
  conflictHost: "The saved prompt changed after you opened Prompt Builder. Reload prompt blocks before saving.",
  refused: "Couldn’t save changes. AgentFlow didn’t accept the prompt blocks, so nothing was saved. Your unsaved changes are still available.",
  unconfirmed: "Couldn’t confirm the save. Your changes are still available; save again to check what was saved.",
  savedOnly: "The published prompt doesn’t include unsaved changes.",
};

// ---- Landmarks ---------------------------------------------------------------------------------
const tab = (page: Page, name: "Full Preview" | "Block Preview") => page.getByRole("tablist", { name: "Instruction views", exact: true }).getByRole("tab", { name, exact: true });
const builderDrawer = (page: Page) => page.getByRole("dialog", { name: "Prompt Builder", exact: true });
const builder = (page: Page) => builderDrawer(page).or(page.getByRole("region", { name: "Prompt Builder", exact: true }).and(page.locator(".p10-launcher")));
const openButton = (page: Page) => page.getByRole("button", { name: "Open Prompt Builder", exact: true });
const backButton = (page: Page) => page.getByRole("button", { name: "Back to Block Preview", exact: true });
const view = (page: Page, name: "Build" | "Preview") => page.getByRole("tablist", { name: "Prompt Builder views", exact: true }).getByRole("tab", { name, exact: true });
const library = (page: Page) => builder(page).getByRole("region", { name: "Block library", exact: true });
const search = (page: Page) => library(page).getByRole("searchbox", { name: "Search prompt blocks", exact: true });
const choice = (page: Page, name: string) => library(page).getByRole("checkbox", { name, exact: true });
const choices = (page: Page) => library(page).getByRole("checkbox");
const deselectAll = (page: Page) => library(page).getByRole("button", { name: "Deselect all optional blocks", exact: true });
const order = (page: Page) => builder(page).getByRole("region", { name: "Prompt order", exact: true });
const lane = (page: Page, name: "Role and policies" | "Conversation context" | "User-turn context" | "Reminders") => order(page).getByRole("group", { name, exact: true });
/** The name of a prompt-order row: the label Acorn's ordered list renders, or the plain row's own. */
const rowName = "[data-item-label], [data-p10-block-name]";
/** The blocks of the prompt order (or of one lane), in order. */
const names = (scope: Locator) => scope.locator("li").locator(rowName).allTextContents();
const expectOrder = (scope: Locator, expected: string[]) => expect.poll(() => names(scope), { message: "blocks in order" }).toEqual(expected);
const row = (scope: Locator, name: string) => scope.locator("li").filter({ has: scope.page().locator(rowName, { hasText: new RegExp(`^${name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}$`) }) });
const move = (scope: Locator, name: string, direction: "up" | "down") => row(scope, name).getByRole("button", { name: new RegExp(`^Move ${direction}`) });
const viewDetails = (scope: Locator, name: string) => scope.getByRole("button", { name: `View ${name} details`, exact: true });
const moveStatus = (page: Page) => order(page).getByRole("status");
const panel = (page: Page) => builderDrawer(page).locator("#prompt-block-details");
const closePanel = (page: Page) => panel(page).getByRole("button", { name: "Close block details", exact: true });
const source = (page: Page, name: string) => panel(page).getByRole("group", { name: `${name} source`, exact: true });
/** The text of an included, editable block: P11's field, in the source's place. */
const blockText = (page: Page) => panel(page).getByRole("textbox", { name: "Prompt text (required)", exact: true });
const panelAction = (page: Page, name: "Add to prompt" | "Remove from prompt" | "Duplicate") => panel(page).getByRole("button", { name, exact: true });
const removeDialog = (page: Page, name: string) => page.getByRole("alertdialog", { name: `Remove ${name}?`, exact: true });
const refresh = (page: Page) => builder(page).getByRole("button", { name: "Generate preview", exact: true });
const draftPreview = (page: Page) => builder(page).getByRole("group", { name: "Draft preview", exact: true });
const serverPreview = (page: Page) => builder(page).getByRole("group", { name: "Preview from AgentFlow", exact: true });
const published = (page: Page) => page.getByRole("group", { name: "Published prompt", exact: true });
const box = (page: Page) => page.getByRole("textbox", { name: "Agent instructions", exact: true });
const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const cancelButton = (page: Page) => page.getByRole("button", { name: /^(Cancel|Cancel agent edit|Discard agent changes)$/ }).first();
const saveAll = (page: Page) => page.getByRole("button", { name: "Save changes", exact: true });
const saveSection = (page: Page) => page.getByRole("button", { name: "Save instructions", exact: true });
const status = (page: Page, label: "Unsaved changes" | "No unsaved changes") => page.getByRole("main").or(builderDrawer(page)).getByText(label, { exact: true });
const alerts = (page: Page) => page.getByRole("main").getByRole("alert").or(builderDrawer(page).locator("[data-p10-save-error]").getByRole("alert"));
const goSection = async (page: Page, section: "config" | "instructions") => {
  if (await page.locator(".p10-drawer[open]").count()) await backButton(page).click();
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator(`a[href$="/${section}"], a[href*="/${section}?"]`).click();
};
const reloadBlocks = (page: Page) => builder(page).getByRole("button", { name: "Reload prompt blocks", exact: true });
const leaveDialog = (page: Page) => page.getByRole("dialog", { name: "Unsaved changes", exact: true });

/** Opens the seeded specialist's Instructions in Edit, where Block Preview and the builder's entry are. */
async function editInstructions(browserContext: BrowserContext, page: Page, prepare: (api: Api) => void = seed()) {
  const { api } = await connect(browserContext, page, undefined, prepare);await openSpecialist(page, "instructions");
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();
  return api;
}
/** Opens the builder and waits until it has loaded. It opens on the view it was left on; on Build, the library is there. */
async function showBuilder(page: Page) {
  await openButton(page).click();await expect(view(page, "Build")).toBeVisible();
  if (await view(page, "Build").getAttribute("aria-selected") === "true") { await expect(library(page)).toBeVisible();await expect(choices(page).first()).toBeVisible(); }
}
/** Instructions in Edit with Prompt Builder open and loaded. */
async function open(browserContext: BrowserContext, page: Page, prepare: (api: Api) => void = seed()) {
  const api = await editInstructions(browserContext, page, prepare);await showBuilder(page);
  return api;
}
/** A second signed-in page with its own fixture, for the next case of a matrix. */
async function another(browser: Browser, prepare?: (api: Api) => void) {
  const browserContext = await browser.newContext({ baseURL: test.info().project.use.baseURL }), page = await browserContext.newPage();
  const warnings = acornWarnings(page);
  return { context: browserContext, page, warnings, api: await open(browserContext, page, prepare) };
}
/** After a reload: Instructions in Edit with the builder open, reading the saved prompt again. */
async function reopen(page: Page) {
  await expect(tab(page, "Full Preview")).toBeVisible();
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();await showBuilder(page);
}
/** The body of the one prompt save sent since `since`. */
async function savedBody(api: Api, since: number) { await expectCalls(api, putConfig, 1, since);return callsTo(api, putConfig, since)[0].body; }
async function openDetails(scope: Locator, name: string) { await viewDetails(scope, name).click();await expect(panel(scope.page()).getByRole("heading", { name, exact: true })).toBeVisible(); }
const standardOrder = ["Agent instructions", "Tone", "Account context", "Safety rules", "Current date"];
/** Presses the drag handle of a row and moves far enough for the drag to start. The mouse button stays down. */
async function startDrag(page: Page, scope: Locator, name: string) {
  const handle = row(scope, name).locator("[data-reorderable-drag-handle]");
  await expect(handle).toBeVisible();
  // The pointer is moved by coordinates, so the lane has to be on screen first.
  await scope.scrollIntoViewIfNeeded();
  const from = (await handle.boundingBox())!, x = from.x + from.width / 2, y = from.y + from.height / 2;
  await page.mouse.move(x, y);await page.mouse.down();
  await page.mouse.move(x, y + 4, { steps: 2 });await page.mouse.move(x, y + 12, { steps: 4 });
  return { x, y };
}
/** Moves the pressed pointer to a row's upper or lower half. With `accepted`, waits until the row shows it as the drop target, so a release is never ahead of the drag. */
async function dragOver(page: Page, scope: Locator, name: string, half: "before" | "after", accepted = false) {
  const target = (await row(scope, name).boundingBox())!;
  await page.mouse.move(target.x + target.width / 2, target.y + target.height * (half === "before" ? 0.25 : 0.75), { steps: 8 });
  if (accepted) await expect(row(scope, name)).toHaveAttribute("data-reorderable-drop-edge", half);
}

// ---- W17 · Open and return from Prompt Builder ------------------------------------------------

test("sdk/config.agents.prompt.open-back", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await editInstructions(browserContext, page);
  // Closed, the builder is one entry inside Block Preview; opening it reads the prompt and its block library.
  await expect(builder(page).getByText(copy.intro, { exact: true })).toBeVisible();
  await expect(library(page)).toHaveCount(0);
  const before = mark(api);
  await showBuilder(page);
  await expect(builderDrawer(page)).toBeVisible();
  await expect(builderDrawer(page).getByRole("heading", { name: "Prompt Builder", exact: true })).toBeFocused();
  await expectCalls(api, getConfig, { atLeast: 1 }, before);await expectCalls(api, getBlocks, { atLeast: 1 }, before);
  await expectOrder(order(page), standardOrder);
  await choice(page, "Escalation steps").check();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // Back hides the builder. It neither saves nor discards the composition.
  const since = mark(api);
  await backButton(page).click();
  await expect(library(page)).toHaveCount(0);await expect(order(page)).toHaveCount(0);
  await expect(openButton(page)).toBeFocused();
  await expect(builder(page).getByText(copy.hiddenDirty, { exact: true })).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  // Opening it again shows the same draft, without reading the prompt again.
  await showBuilder(page);
  await expect(choice(page, "Escalation steps")).toBeChecked();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Escalation steps", "Safety rules"]);
  expect(callsTo(api, getBlocks, since)).toEqual([]);expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.load-error", async ({ page, context: browserContext }) => {
  // The third case of the row, an SDK without prompt support, cannot be produced with the installed
  // SDK in a browser; tests/agents-p10-prompt-builder.test.ts covers it against the repository.
  const warnings = acornWarnings(page);
  const api = await editInstructions(browserContext, page);
  // The block library cannot be read.
  api.failures.set(getBlocks, 503);
  await openButton(page).click();
  const failed = builder(page).getByRole("alert");
  await expect(failed).toContainText(`${copy.settingsFailed} AgentFlow didn’t respond.`);
  await expect(library(page)).toHaveCount(0);await expect(order(page)).toHaveCount(0);
  await expect(builder(page).getByText(copy.loading, { exact: true })).toHaveCount(0);
  // Retry reads again; a failure again says so, and success shows the builder.
  const retry = builder(page).getByRole("button", { name: "Retry loading", exact: true });
  const since = mark(api);
  await retry.click();
  await expectCalls(api, getBlocks, { atLeast: 1 }, since);
  await expect(failed).toContainText(copy.settingsFailed);
  api.failures.delete(getBlocks);
  await retry.click();
  await expect(library(page)).toBeVisible();await expect(failed).toHaveCount(0);
  await expectOrder(order(page), standardOrder);
  await expect.poll(() => page.evaluate(() => document.activeElement !== document.body), { message: "focus is not left on the page body" }).toBe(true);
  // The prompt settings cannot be read (no access). Leaving Edit drops what was loaded, so the next opening reads again.
  await cancelButton(page).click();await enterAgentEdit(page);await expect(box(page)).toBeVisible();
  api.failures.set(getConfig, 403);
  await openButton(page).click();
  await expect(builder(page).getByRole("alert")).toContainText(`${copy.settingsFailed} You don’t have access to this agent’s prompt.`);
  await expect(library(page)).toHaveCount(0);
  api.failures.delete(getConfig);
  await builder(page).getByRole("button", { name: "Retry loading", exact: true }).click();
  await expect(library(page)).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.return-dirty", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // Dirty, then hidden: the page's Cancel discards it.
  await choice(page, "Account context").uncheck();
  await backButton(page).click();
  await expect(builder(page).getByText(copy.hiddenDirty, { exact: true })).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await cancelButton(page).click();
  await expect(page.getByRole("main").getByText("Changes discarded.", { exact: true })).toBeVisible();
  expectNoWrites(api);
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();
  await expect(builder(page).getByText(copy.hiddenDirty, { exact: true })).toHaveCount(0);
  await showBuilder(page);
  await expect(choice(page, "Account context")).toBeChecked();
  // Dirty, then hidden: the page's Save changes saves it.
  await choice(page, "Account context").uncheck();
  await backButton(page).click();
  const since = mark(api);
  await saveAll(page).click();
  const body = await savedBody(api, since);
  expect(body.prompt_block_ids).toEqual(["instructions", "tone"]);
  await expectSavedAndRead(page);
  await expect(builder(page).getByText(copy.hiddenDirty, { exact: true })).toHaveCount(0);
  expect(promptOf(api).config.prompt_block_ids).toEqual(["instructions", "tone"]);
  const checked = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return choice(reloaded, "Account context").isChecked(); });
  expect(checked).toBe(false);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.return-saved", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // A builder change, an instruction change and a Config change, saved together.
  await choice(page, "Escalation steps").check();
  await backButton(page).click();
  await box(page).fill("New instruction text.");
  await goSection(page, "config");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("A new description");
  const since = mark(api);
  await saveAll(page).click();
  await expectSavedAndRead(page);
  // Prompt Builder is written first, then Instructions on top of what it saved, then Config.
  expect(writes(api, since).map(call => `${call.method} ${call.path}`)).toEqual([putConfig, putConfig, patch]);
  const [first, second] = callsTo(api, putConfig, since);
  expect(first.body.prompt_block_ids).toEqual(["instructions", "tone", "account_context", "escalation"]);
  expect(first.body.block_mutations).toBeUndefined();
  expect(first.body.expected_revision).toBe(7);
  expect(second.body.prompt_block_ids).toEqual(["instructions", "tone", "account_context", "escalation"]);
  expect(second.body.expected_revision).toBe(8);
  expect(second.body.block_mutations).toMatchObject([{ action: "update", block_id: "instructions", body: "New instruction text." }]);
  // Save changes ends Edit once every step has succeeded (P15, `config.agents.edit.save-done`); Edit again to go on.
  await expectSavedAndRead(page);await enterAgentEdit(page);await expect(cancelButton(page)).toBeVisible();
  // The builder now has a saved baseline: nothing of it is unsaved, and Block Preview shows what was saved.
  await goSection(page, "instructions");
  await expect(builder(page).getByText(copy.hiddenDirty, { exact: true })).toHaveCount(0);
  await showBuilder(page);
  await expect(choice(page, "Escalation steps")).toBeChecked();
  // A later domain that fails leaves the builder saved and the page in Edit with that domain unsaved.
  await choice(page, "Glossary").check();
  await backButton(page).click();
  await goSection(page, "config");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Another description");
  api.failNth(patch, 1, 422);
  const again = mark(api);
  await saveAll(page).click();
  await expect(alerts(page).first()).toContainText("Saved Prompt Builder.");
  await expect(status(page, "Unsaved changes")).toBeVisible();await expect(cancelButton(page)).toBeVisible();
  expect(callsTo(api, putConfig, again).map(call => call.body.prompt_block_ids)).toEqual([["instructions", "tone", "account_context", "escalation", "glossary"]]);
  // Saving again sends only what is still unsaved.
  const retry = mark(api);
  await saveAll(page).click();
  await expectSavedAndRead(page);
  expect(writes(api, retry).map(call => `${call.method} ${call.path}`)).toEqual([patch]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.target-switch", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await editInstructions(browserContext, page, api => {
    seed()(api);
    seedBuilderPrompt(api.state, rootId, { blocks: [instructionsBlock("Coordinator instructions."), builderBlock("briefing", "conversation_context", { label: "Coordinator briefing", description: "What the coordinator knows", body: "Route by topic." })], blockIds: ["instructions", "briefing"] });
  });
  // The builder's read for the specialist is still pending when another agent is opened.
  const held = api.hold(getBlocks);
  await openButton(page).click();
  await held.held;
  await expect(builder(page).getByText(copy.loading, { exact: true })).toBeVisible();
  await backButton(page).click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).first().click();
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
  await goSection(page, "instructions");
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();
  // The late answer for the specialist arrives now. It opens nothing here and loads nothing into this agent's builder.
  held.release();
  await expect(openButton(page)).toBeVisible();
  await expect(library(page)).toHaveCount(0);
  await expect(builder(page).getByText(copy.loading, { exact: true })).toHaveCount(0);
  // This agent's builder reads this agent's prompt.
  await showBuilder(page);
  await expect(choices(page)).toHaveCount(1);
  await expect(choice(page, "Coordinator briefing")).toBeChecked();
  await expect(choice(page, "Tone")).toHaveCount(0);
  await expectOrder(order(page), ["Agent instructions", "Coordinator briefing"]);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.return-view", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, api => { seed()(api);seedPublishedPrompt(api.state, specialistId, { direct: "PUBLISHED DIRECT PROMPT" }); });
  await choice(page, "Escalation steps").check();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  const since = mark(api);
  await backButton(page).click();
  await tab(page, "Full Preview").click();
  await expect(builder(page)).toBeHidden();
  await expect(published(page)).toContainText("PUBLISHED DIRECT PROMPT");
  await expect(published(page)).not.toContainText(text.escalation);
  await expect(page.getByText(copy.savedOnly, { exact: true })).toBeVisible();
  // The published prompt is always asked for without a draft, before and after the builder changed.
  await expectCalls(api, fullPreview, { atLeast: 1 });
  for (const call of callsTo(api, fullPreview)) expect(call.body.prompt_config ?? null).toBeNull();
  expectNoWrites(api, since);
  await tab(page, "Block Preview").click();
  await showBuilder(page);
  await expect(library(page)).toBeVisible();
  await expect(choice(page, "Escalation steps")).toBeChecked();
  // Another section and back: the same.
  await goSection(page, "config");
  await expect(builder(page)).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await goSection(page, "instructions");
  await showBuilder(page);
  await expect(library(page)).toBeVisible();
  await expect(choice(page, "Escalation steps")).toBeChecked();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Escalation steps", "Safety rules"]);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

// ---- W18 · Inspect and compose prompt blocks -------------------------------------------------

test("sdk/config.agents.prompt.search", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // The library lists the blocks that can be included or left out. Required blocks and the instructions are not choices.
  await expect(choices(page)).toHaveCount(optionalNames.length);
  for (const name of optionalNames) await expect(choice(page, name)).toBeVisible();
  const matches: [string, string][] = [["gloss", "Glossary"], ["Facts about", "Account context"], ["support", "Escalation steps"], ["fixed text", "House style"], ["VOICE", "Tone"]];
  for (const [query, name] of matches) {
    await search(page).fill(query);
    await expect(choices(page), `search for ${query}`).toHaveCount(1);
    await expect(choice(page, name)).toBeVisible();
  }
  // Searching changes neither what is selected nor what is unsaved.
  await expect(choice(page, "Tone")).toBeChecked();
  await expectOrder(order(page), standardOrder);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.inspect", async ({ page, context: browserContext }) => {
  // Editing a selected block's text in this Panel is P11's (`config.agents.prompt.edit`): an included
  // block that can be edited shows its text in that field. Here: no other block offers a text field.
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // From the library: a block that is not included.
  await openDetails(library(page), "Escalation steps");
  await expect(viewDetails(library(page), "Escalation steps")).toHaveAttribute("aria-expanded", "true");
  await expect(panel(page)).toContainText("When to hand over to a person");
  await expect(source(page, "Escalation steps")).toHaveText(text.escalation);
  await expect(panel(page)).toContainText("Not included");
  await expect(panelAction(page, "Add to prompt")).toBeVisible();
  // A copy is made of a block that is in the prompt: not offered here.
  await expect(panelAction(page, "Duplicate")).toHaveCount(0);
  await expect(panel(page).getByRole("textbox")).toHaveCount(0);
  // An included block, then from the prompt order: a managed block and one the runtime fills in.
  await openDetails(library(page), "Tone");
  await expect(blockText(page)).toHaveValue(text.tone);
  await expect(source(page, "Tone")).toHaveCount(0);
  await expect(panel(page)).toContainText("Included");await expect(panel(page)).not.toContainText("Not included");
  await expect(viewDetails(library(page), "Escalation steps")).toHaveAttribute("aria-expanded", "false");
  await openDetails(order(page), "Safety rules");
  await expect(source(page, "Safety rules")).toHaveText(text.safety);
  await expect(panel(page).getByText(copy.managed, { exact: true })).toBeVisible();
  await expect(panel(page)).toContainText("Always included");
  await openDetails(order(page), "Current date");
  await expect(panel(page).getByText(copy.runtime, { exact: true })).toBeVisible();
  await expect(panel(page).getByRole("group", { name: "Current date source", exact: true })).toHaveCount(0);
  await expect(panel(page).getByRole("textbox")).toHaveCount(0);
  // The instructions are edited in their own field.
  await openDetails(order(page), "Agent instructions");
  await expect(source(page, "Agent instructions")).toHaveText(savedText);
  await expect(panelAction(page, "Remove from prompt")).toHaveCount(0);
  // Looking changes nothing.
  await expectOrder(order(page), standardOrder);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.include", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  // Each block lands in its own lane and slot, wherever it sits in the library.
  await choice(page, "Escalation steps").check();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Escalation steps", "Safety rules"]);
  await choice(page, "Glossary").check();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Escalation steps", "Safety rules", "Glossary"]);
  await choice(page, "Recent orders").check();
  await expectOrder(lane(page, "User-turn context"), ["Recent orders", "Current date"]);
  await expect(lane(page, "Reminders")).toHaveCount(0);
  // From the details Panel, too.
  await openDetails(library(page), "Sign-off");
  await panelAction(page, "Add to prompt").click();
  await expect(choice(page, "Sign-off")).toBeChecked();
  await expectOrder(lane(page, "Reminders"), ["Sign-off"]);
  await expect(panelAction(page, "Remove from prompt")).toBeFocused();
  // Nothing is sent until Save.
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  await saveAll(page).click();
  const body = await savedBody(api, since);
  expect(body).toEqual({ prompt_block_ids: ["instructions", "tone", "account_context", "escalation", "glossary", "recent_orders", "sign_off"], expected_revision: 7, expected_catalog_revision: catalogRevision });
  await expectSavedAndRead(page);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);await expect(choice(reloaded, "Sign-off")).toBeChecked();return names(order(reloaded)); });
  expect(saved).toEqual(["Agent instructions", "Tone", "Account context", "Escalation steps", "Safety rules", "Glossary", "Recent orders", "Current date", "Sign-off"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.remove", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(catalog(), ["instructions", "tone", "account_context", "escalation", "glossary"]));
  const since = mark(api);
  // 1. The Remove action, confirmed.
  await openDetails(library(page), "Tone");
  await panelAction(page, "Remove from prompt").click();
  await removeDialog(page, "Tone").getByRole("button", { name: "Remove block", exact: true }).click();
  await expectOrder(lane(page, "Conversation context"), ["Account context", "Escalation steps", "Safety rules", "Glossary"]);
  // 2. Unchecked in the library.
  await choice(page, "Account context").uncheck();
  await expectOrder(lane(page, "Conversation context"), ["Escalation steps", "Safety rules", "Glossary"]);
  // 3. Deselect all optional blocks.
  await deselectAll(page).click();
  // Only removable blocks leave: the required ones and the instructions stay, in their lanes.
  await expectOrder(order(page), ["Agent instructions", "Safety rules", "Current date"]);
  // The blocks themselves stay in the library, unchecked.
  await expect(choices(page)).toHaveCount(optionalNames.length);
  for (const name of optionalNames) await expect(choice(page, name)).not.toBeChecked();
  // A required block is not offered for removal anywhere.
  await expect(choice(page, "Safety rules")).toHaveCount(0);
  await openDetails(order(page), "Safety rules");
  await expect(panelAction(page, "Remove from prompt")).toHaveCount(0);
  expectNoWrites(api, since);
  await saveAll(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions"]);
  await expectSavedAndRead(page);
  expect(promptOf(api).blocks.map(block => block.id)).toEqual(catalog().map(block => block.id));
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return names(order(reloaded)); });
  expect(saved).toEqual(["Agent instructions", "Safety rules", "Current date"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.confirm-remove", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await openDetails(library(page), "Tone");
  await panelAction(page, "Remove from prompt").click();
  // The confirmation says what removing does and that it can be undone from the library.
  const dialog = removeDialog(page, "Tone");
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText(copy.removeMessage("Tone"));
  await expect(dialog.getByRole("button", { name: "Cancel", exact: true })).toBeFocused();
  // Nothing has changed while it asks. (The page behind a modal is out of the accessibility tree, so it is read with hidden elements included.)
  await expect(page.getByRole("checkbox", { name: "Tone", exact: true, includeHidden: true })).toBeChecked();
  await expect(page.locator(".p10-drawer").getByText("No unsaved changes", { exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "Remove block", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expectOrder(lane(page, "Conversation context"), ["Account context", "Safety rules"]);
  await expect(choice(page, "Tone")).not.toBeChecked();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // The Panel stays on the block, which can be added again; focus is on that action.
  await expect(panel(page)).toContainText("Not included");
  await expect(panelAction(page, "Add to prompt")).toBeFocused();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.cancel-remove", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await openDetails(library(page), "Tone");
  for (const dismiss of ["Cancel", "Escape"] as const) {
    await panelAction(page, "Remove from prompt").click();
    const dialog = removeDialog(page, "Tone");
    await expect(dialog).toBeVisible();
    if (dismiss === "Cancel") await dialog.getByRole("button", { name: "Cancel", exact: true }).click();else await page.keyboard.press("Escape");
    await expect(dialog, dismiss).toHaveCount(0);
    // The block stays, nothing is unsaved, and focus is back on the action.
    await expect(choice(page, "Tone")).toBeChecked();
    await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Safety rules"]);
    await expect(status(page, "No unsaved changes")).toBeVisible();
    await expect(panelAction(page, "Remove from prompt")).toBeFocused();
    await expect(panel(page)).toBeVisible();
  }
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.reorder", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(catalog(), ["instructions", "tone", "account_context", "escalation"]));
  const conversation = lane(page, "Conversation context"), since = mark(api);
  // Move down, then up: the order follows, within the blocks' own slot.
  await move(conversation, "Tone", "down").click();
  await expectOrder(conversation, ["Account context", "Tone", "Escalation steps", "Safety rules"]);
  await expect(moveStatus(page).filter({ hasText: "Tone moved to position 2 of 3." })).toBeVisible();
  await move(conversation, "Escalation steps", "up").click();
  await expectOrder(conversation, ["Account context", "Escalation steps", "Tone", "Safety rules"]);
  // First and last cannot go further.
  await expect(move(conversation, "Account context", "up")).toHaveAttribute("aria-disabled", "true");
  await expect(move(conversation, "Tone", "down")).toHaveAttribute("aria-disabled", "true");
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  await saveAll(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions", "account_context", "escalation", "tone"]);
  await expectSavedAndRead(page);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return names(lane(reloaded, "Conversation context")); });
  expect(saved).toEqual(["Account context", "Escalation steps", "Tone", "Safety rules"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.managed", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(catalog(), ["instructions", "tone", "account_context", "recent_orders", "sign_off"]));
  // A required block: always included, not a library choice, no move, remove or duplicate; its source is read-only.
  await expect(choice(page, "Safety rules")).toHaveCount(0);
  await expect(row(order(page), "Safety rules").getByRole("button", { name: /^Move/ })).toHaveCount(0);
  await expect(row(order(page), "Safety rules")).toContainText("Required");
  await expect(row(order(page), "Tone")).not.toContainText(/Required|Fixed position/);
  await openDetails(order(page), "Safety rules");
  await expect(panel(page)).toContainText("Always included");
  await expect(panel(page).getByText(copy.managed, { exact: true })).toBeVisible();
  for (const action of ["Add to prompt", "Remove from prompt", "Duplicate"] as const) await expect(panelAction(page, action), action).toHaveCount(0);
  await expect(panel(page).getByRole("textbox")).toHaveCount(0);
  // Removable, but its text and position are fixed and it cannot be copied.
  await expect(row(order(page), "Sign-off").getByRole("button", { name: /^Move/ })).toHaveCount(0);
  await expect(row(order(page), "Sign-off")).toContainText("Fixed position");
  await expect(row(order(page), "Sign-off")).not.toContainText("Required");
  await openDetails(library(page), "Sign-off");
  await expect(panel(page).getByText(copy.managed, { exact: true })).toBeVisible();
  await expect(panelAction(page, "Remove from prompt")).toBeVisible();
  await expect(panelAction(page, "Duplicate")).toHaveCount(0);
  await expect(panel(page).getByRole("textbox")).toHaveCount(0);
  // Not duplicable, otherwise ordinary.
  await openDetails(library(page), "Recent orders");
  await expect(panelAction(page, "Remove from prompt")).toBeVisible();
  await expect(panelAction(page, "Duplicate")).toHaveCount(0);
  // No restriction: every action its place allows.
  await openDetails(library(page), "Tone");
  await expect(panelAction(page, "Remove from prompt")).toBeVisible();await expect(panelAction(page, "Duplicate")).toBeVisible();
  await expect(move(lane(page, "Conversation context"), "Tone", "down")).toHaveAttribute("aria-disabled", "false");
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.duplicate", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openDetails(library(page), "Tone");
  await panelAction(page, "Duplicate").click();
  // The copy joins the draft as a block of its own, with the same text.
  await expect(choice(page, "Tone Copy")).toBeChecked();
  await expect.poll(() => names(order(page))).toContain("Tone Copy");
  await expect(panel(page).getByRole("heading", { name: "Tone Copy", exact: true })).toBeVisible();
  await expect(blockText(page)).toHaveValue(text.tone);
  await expect(panel(page)).not.toContainText("tone_copy");
  // A second copy gets another name and another ID.
  await openDetails(library(page), "Tone");
  await panelAction(page, "Duplicate").click();
  await expect(choice(page, "Tone Copy 2")).toBeChecked();
  // Unchecked, a copy that was never saved stays in the library with its text, like any block (P11, row
  // config.agents.prompt.remove: "the blocks themselves stay in the library"). Only the selection changes.
  await choice(page, "Tone Copy 2").click();
  await expect(choice(page, "Tone Copy 2")).not.toBeChecked();
  await expect.poll(() => names(order(page))).not.toContain("Tone Copy 2");
  // Its details stay open, now read-only, and it can be added again.
  await expect(panel(page).getByRole("heading", { name: "Tone Copy 2", exact: true })).toBeVisible();
  await expect(source(page, "Tone Copy 2")).toHaveText(text.tone);
  await expect(panelAction(page, "Add to prompt")).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  await saveAll(page).click();
  // The save carries every staged block (row config.agents.prompt.save); only the included copy is in the selection.
  const body = await savedBody(api, since);
  const copyOf = (id: string) => ({ action: "create", block_id: id, block_type: "dynamic", body: text.tone, description: "How the agent sounds", message: "system", mode: "cached", scope: "conversation", tags: ["voice"] });
  expect(body.prompt_block_ids).toEqual(["instructions", "tone", "account_context", "tone_copy"]);
  expect(body.block_mutations).toEqual([copyOf("tone_copy"), copyOf("tone_copy_2")]);
  await expectSavedAndRead(page);await reopen(page);
  const created = promptOf(api).blocks.find(block => block.id === "tone_copy");
  expect(created?.body).toBe(text.tone);
  expect(promptOf(api).blocks.find(block => block.id === "tone")?.body).toBe(text.tone);
  // Saving again sends nothing: the copy is saved, not staged a second time.
  await expect(saveAll(page)).toBeDisabled();
  const copyName = created!.label;
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);await expect(choice(reloaded, copyName)).toBeChecked();await openDetails(library(reloaded), copyName);return blockText(reloaded).inputValue(); });
  expect(saved).toBe(text.tone);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.selection-empty", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await expect(order(page).getByText(copy.noneSelected, { exact: true })).toHaveCount(0);
  await deselectAll(page).click();
  // No optional block is selected; the required ones are still shown in their lanes.
  await expect(order(page).getByText(copy.noneSelected, { exact: true })).toBeVisible();
  await expectOrder(lane(page, "Conversation context"), ["Safety rules"]);
  await expectOrder(lane(page, "User-turn context"), ["Current date"]);
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions"]);
  // That is not an empty search: the library still lists every block.
  await expect(choices(page)).toHaveCount(optionalNames.length);
  await expect(library(page).getByText(copy.noMatch, { exact: true })).toHaveCount(0);
  await search(page).fill("no such block");
  await expect(library(page).getByText(copy.noMatch, { exact: true })).toBeVisible();
  await expect(order(page).getByText(copy.noneSelected, { exact: true })).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.placement", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const conversation = lane(page, "Conversation context");
  // Include: a block of another slot goes after the required block of the slot before it, and cannot be moved across it.
  await choice(page, "Glossary").check();
  await expectOrder(conversation, ["Tone", "Account context", "Safety rules", "Glossary"]);
  // Alone in its slot, it has nothing to be reordered among: no move controls and no drag handle.
  await expect(row(conversation, "Glossary").getByRole("button", { name: /^Move/ })).toHaveCount(0);
  await expect(row(conversation, "Glossary").locator("[data-reorderable-drag-handle]")).toHaveCount(0);
  // Move: the last block of a slot cannot pass the required block after it.
  await expect(move(conversation, "Account context", "down")).toHaveAttribute("aria-disabled", "true");
  await move(conversation, "Account context", "down").click({ force: true });
  await expectOrder(conversation, ["Tone", "Account context", "Safety rules", "Glossary"]);
  // A block that cannot be reordered has no move controls; the required block of its lane stays.
  await choice(page, "Sign-off").check();
  await expect(row(lane(page, "Reminders"), "Sign-off").getByRole("button", { name: /^Move/ })).toHaveCount(0);
  await choice(page, "Recent orders").check();
  await expectOrder(lane(page, "User-turn context"), ["Recent orders", "Current date"]);
  await expect(row(lane(page, "User-turn context"), "Recent orders").getByRole("button", { name: /^Move/ })).toHaveCount(0);
  // Duplicate: the copy goes where Core will place a new block of its kind, the end of its lane, and the source keeps its place.
  await openDetails(library(page), "Tone");
  await panelAction(page, "Duplicate").click();
  await expectOrder(conversation, ["Tone", "Account context", "Safety rules", "Glossary", "Tone Copy"]);
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions"]);
  // The selection is kept in the order Core accepts: by slot, whatever order the blocks were chosen in.
  await saveAll(page).click();
  expect((await savedBody(api, 0)).prompt_block_ids).toEqual(["instructions", "tone", "account_context", "glossary", "tone_copy", "recent_orders", "sign_off"]);
  await expectSavedAndRead(page);await reopen(page);
  // Every required block is still represented.
  expect(await names(order(page))).toEqual(expect.arrayContaining(["Safety rules", "Current date", "Agent instructions"]));
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.drag-start", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const conversation = lane(page, "Conversation context");
  await startDrag(page, conversation, "Tone");
  // The drag is shown and announced; nothing has moved and nothing is unsaved.
  await expect(moveStatus(page).filter({ hasText: "Moving Tone…" })).toBeVisible();
  await expect(row(conversation, "Tone")).toHaveAttribute("data-reorderable-dragging", "");
  await dragOver(page, conversation, "Account context", "after");
  await expect(row(conversation, "Account context")).toHaveAttribute("data-reorderable-drop-edge", "after");
  await expectOrder(conversation, ["Tone", "Account context", "Safety rules"]);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api);
  await page.keyboard.press("Escape");await page.mouse.up();
  await expect(row(conversation, "Tone")).not.toHaveAttribute("data-reorderable-dragging", "");
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.drag-drop", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(catalog(), ["instructions", "tone", "account_context", "escalation"]));
  const conversation = lane(page, "Conversation context"), since = mark(api);
  // Dropped after a peer.
  await startDrag(page, conversation, "Tone");
  await dragOver(page, conversation, "Escalation steps", "after", true);
  await page.mouse.up();
  await expectOrder(conversation, ["Account context", "Escalation steps", "Tone", "Safety rules"]);
  await expect(moveStatus(page).filter({ hasText: "Tone moved to position 3 of 3." })).toBeVisible();
  // Dropped before a peer.
  await startDrag(page, conversation, "Tone");
  await dragOver(page, conversation, "Account context", "before", true);
  await page.mouse.up();
  await expectOrder(conversation, ["Tone", "Account context", "Escalation steps", "Safety rules"]);
  await startDrag(page, conversation, "Escalation steps");
  await dragOver(page, conversation, "Tone", "before", true);
  await page.mouse.up();
  await expectOrder(conversation, ["Escalation steps", "Tone", "Account context", "Safety rules"]);
  await expect(moveStatus(page).filter({ hasText: "Escalation steps moved to position 1 of 3." })).toBeVisible();
  // The drag state is gone, and the new order is a draft until Save.
  await expect(conversation.locator("[data-reorderable-dragging], [data-reorderable-drop-edge]")).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  await saveAll(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions", "escalation", "tone", "account_context"]);
  await expectSavedAndRead(page);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.drag-cancel", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(catalog(), ["instructions", "tone", "account_context", "glossary"]));
  const conversation = lane(page, "Conversation context"), saved = ["Tone", "Account context", "Safety rules", "Glossary"];
  const settled = async (how: string) => {
    await expect(moveStatus(page).filter({ hasText: "Move cancelled. Order kept." }), how).toBeVisible();
    await expect(conversation.locator("[data-reorderable-dragging], [data-reorderable-drop-edge]"), how).toHaveCount(0);
    await expectOrder(conversation, saved);
    await expect(status(page, "No unsaved changes"), how).toBeVisible();
  };
  // Released over a required block, which is not a place a block can be dropped.
  await startDrag(page, conversation, "Tone");
  await dragOver(page, conversation, "Safety rules", "after");
  await page.mouse.up();
  await settled("dropped on a required block");
  // Released over a block of another slot.
  await startDrag(page, conversation, "Tone");
  await dragOver(page, conversation, "Glossary", "after");
  await page.mouse.up();
  await settled("dropped on another slot");
  // Escape while dragging.
  await startDrag(page, conversation, "Tone");
  await dragOver(page, conversation, "Account context", "after");
  await page.keyboard.press("Escape");
  await page.mouse.up();
  await settled("Escape");
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.detail.close", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // A staged change made before and from the Panel stays staged when it closes.
  await choice(page, "Escalation steps").check();
  await openDetails(library(page), "Glossary");
  await panelAction(page, "Add to prompt").click();
  await closePanel(page).click();
  await expect(panel(page)).toHaveCount(0);
  await expect(viewDetails(library(page), "Glossary")).toBeFocused();
  await expect(viewDetails(library(page), "Glossary")).toHaveAttribute("aria-expanded", "false");
  await expect(library(page)).toBeVisible();
  await expect(choice(page, "Glossary")).toBeChecked();await expect(choice(page, "Escalation steps")).toBeChecked();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Escalation steps", "Safety rules", "Glossary"]);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // Escape closes it too, and returns to the row it was opened from (a required block's View is on its row).
  await openDetails(order(page), "Safety rules");
  await page.keyboard.press("Escape");
  await expect(panel(page)).toHaveCount(0);
  await expect(viewDetails(order(page), "Safety rules")).toBeFocused();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Escalation steps", "Safety rules", "Glossary"]);
  // The control it was opened from goes (the search no longer lists it): closing returns to the builder's heading, never to the page body.
  await openDetails(library(page), "Tone");
  await search(page).fill("gloss");
  await expect(viewDetails(library(page), "Tone")).toHaveCount(0);
  await closePanel(page).click();
  await expect(builder(page).getByRole("heading", { name: "Prompt Builder", exact: true })).toBeFocused();
  await search(page).fill("");
  // Opened in Build, closed in Preview, where its row is not on screen: the heading again.
  await openDetails(library(page), "Tone");
  await view(page, "Preview").click();
  await closePanel(page).click();
  await expect(builder(page).getByRole("heading", { name: "Prompt Builder", exact: true })).toBeFocused();
  await view(page, "Build").click();
  // Back to Block Preview closes it with the builder.
  await openDetails(library(page), "Tone");
  await backButton(page).click();
  await expect(panel(page)).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.library-uncheck", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await choice(page, "Tone").uncheck();
  // Removed at once, with no confirmation; the checkbox keeps focus.
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  await expectOrder(lane(page, "Conversation context"), ["Account context", "Safety rules"]);
  await expect(choice(page, "Tone")).not.toBeChecked();
  await expect(choice(page, "Tone")).toBeFocused();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api);
  // Checking it again puts it back where it was, so the draft is the saved prompt again.
  await choice(page, "Tone").check();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Safety rules"]);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await choice(page, "Account context").uncheck();await choice(page, "Account context").check();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Safety rules"]);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.deselect-all", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(catalog(), ["instructions", "tone", "account_context", "recent_orders", "sign_off"]));
  await expect(deselectAll(page)).toBeVisible();
  await deselectAll(page).click();
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  for (const name of optionalNames) await expect(choice(page, name)).not.toBeChecked();
  await expectOrder(order(page), ["Agent instructions", "Safety rules", "Current date"]);
  // With nothing left to deselect the action goes, and focus moves to the search field beside it.
  await expect(deselectAll(page)).toHaveCount(0);
  await expect(search(page)).toBeFocused();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api);
  // It comes back with the first block that is selected again.
  await choice(page, "Glossary").check();
  await expect(deselectAll(page)).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.search.no-match", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await openDetails(library(page), "Tone");
  await panelAction(page, "Duplicate").click();
  await choice(page, "Escalation steps").check();
  const before = await names(order(page));
  await search(page).fill("no such block");
  await expect(library(page).getByText(copy.noMatch, { exact: true })).toBeVisible();
  await expect(choices(page)).toHaveCount(0);
  // The selection and the staged copy are untouched.
  await expect(order(page).getByText(copy.noneSelected, { exact: true })).toHaveCount(0);
  await expectOrder(order(page), before);
  expect(before).toEqual(expect.arrayContaining(["Tone Copy", "Escalation steps"]));
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.search.clear", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await choice(page, "Escalation steps").check();
  await search(page).fill("gloss");
  await expect(choices(page)).toHaveCount(1);
  await library(page).getByRole("button", { name: "Clear prompt block search", exact: true }).click();
  await expect(search(page)).toHaveValue("");
  await expect(choices(page)).toHaveCount(optionalNames.length);
  await expect(search(page)).toBeFocused();
  // Cleared by hand, the same.
  await search(page).fill("zzz");
  await expect(library(page).getByText(copy.noMatch, { exact: true })).toBeVisible();
  await search(page).fill("");
  await expect(choices(page)).toHaveCount(optionalNames.length);
  await expect(library(page).getByText(copy.noMatch, { exact: true })).toHaveCount(0);
  await expect(choice(page, "Escalation steps")).toBeChecked();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Escalation steps", "Safety rules"]);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

// ---- W20 · Preview, save or reset the prompt composition ----------------------------------------

test("sdk/config.agents.prompt.preview.local", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await view(page, "Preview").click();
  // The page assembles the visible draft itself, in prompt order. Nothing is requested.
  await expect(draftPreview(page)).toBeVisible();
  await expect(draftPreview(page)).toHaveText([savedText, text.tone, text.account, text.safety].join("\n\n"));
  await expect(builder(page).getByText(copy.draftNote, { exact: false })).toBeVisible();
  await expect(serverPreview(page)).toHaveCount(0);
  // It follows the draft, the unsaved instruction text included.
  await view(page, "Build").click();
  await choice(page, "Tone").uncheck();await choice(page, "Escalation steps").check();
  await backButton(page).click();await box(page).fill("Draft instruction text.");await showBuilder(page);
  await view(page, "Preview").click();
  await expect(draftPreview(page)).toHaveText(["Draft instruction text.", text.account, text.escalation, text.safety].join("\n\n"));
  expect(callsTo(api, postPreview, since)).toEqual([]);expectNoWrites(api, since);
  expect(warnings).toEqual([]);
  // A draft with no text to show says so.
  const empty = await another(browser, seed([builderBlock("glossary", "conversation_context", { label: "Glossary", body: text.glossary }), requiredRuntimeBlock("current_date", "user_turn_context", { label: "Current date" })], []));
  await view(empty.page, "Preview").click();
  await expect(builder(empty.page).getByText(copy.nothingToPreview, { exact: true })).toBeVisible();
  await expect(draftPreview(empty.page)).toHaveCount(0);
  expect(callsTo(empty.api, postPreview).filter(call=>call.body.prompt_config!==null)).toEqual([]);expectNoWrites(empty.api);
  expect(empty.warnings).toEqual([]);
  await empty.context.close();
});

test("sdk/config.agents.prompt.preview", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // Case 1: the saved composition. Preview shows the local draft first; Refresh asks AgentFlow.
  await view(page, "Preview").click();
  await expect(draftPreview(page)).toBeVisible();
  let since = mark(api);
  await refresh(page).click();
  await expectCalls(api, postPreview, 1, since);
  expect(callsTo(api, postPreview, since)[0].body.prompt_config).toEqual({ prompt_block_ids: savedIds });
  // AgentFlow's preview resolves what the page cannot: the block that is filled in when the agent runs.
  await expect(serverPreview(page)).toContainText([savedText, text.tone, text.account, text.safety, renderedRuntime("Current date")].join(" "));
  await expect(draftPreview(page)).toHaveCount(0);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  // Case 2: staged changes that are not saved: an inclusion and a new order.
  await view(page, "Build").click();
  await choice(page, "Escalation steps").check();
  await move(lane(page, "Conversation context"), "Tone", "down").click();
  await view(page, "Preview").click();
  since = mark(api);
  await refresh(page).click();
  await expectCalls(api, postPreview, 1, since);
  expect(callsTo(api, postPreview, since)[0].body.prompt_config).toEqual({ prompt_block_ids: ["instructions", "account_context", "tone", "escalation"] });
  await expect(serverPreview(page)).toContainText([savedText, text.account, text.tone, text.escalation, text.safety].join(" "));
  // Previewing saved nothing: the draft is still a draft and the saved prompt is as it was.
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(promptOf(api).config.prompt_block_ids).toEqual(savedIds);
  // Case 3: a staged copy. Core's draft preview does not apply staged block changes (the Core checkout's

  // applies them (P11): `prompts.full_preview` with the draft as `prompt_config`.
  await view(page, "Build").click();
  await openDetails(library(page), "Tone");
  await panelAction(page, "Duplicate").click();
  await view(page, "Preview").click();
  // The earlier preview is out of date until it is refreshed.
  await expect(builder(page).getByText(copy.stale, { exact: true })).toBeVisible();
  since = mark(api);
  await expect(refresh(page)).toBeEnabled();
  await refresh(page).click();
  await expectCalls(api, fullPreview, 1, since);
  expect(callsTo(api, fullPreview, since)[0].body).toEqual({ prompt_config: {
    prompt_block_ids: ["instructions", "account_context", "tone", "escalation", "tone_copy"],
    block_mutations: [{ action: "create", block_id: "tone_copy", block_type: "dynamic", body: text.tone, description: "How the agent sounds", message: "system", mode: "cached", scope: "conversation", tags: ["voice"] }],
  } });
  expect(callsTo(api, postPreview, since)).toHaveLength(1);
  // The copy's text is in AgentFlow's preview: Tone's text is there twice.
  await expect(serverPreview(page)).toHaveText([savedText, text.account, text.tone, text.escalation, text.safety, text.tone, renderedRuntime("Current date")].join("\n\n"));
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  await expect(builder(page).getByRole("alert")).toHaveCount(0);
  // Previewing the copy did not create it.
  expectNoWrites(api);
  expect(promptOf(api).blocks.some(block => block.id === "tone_copy")).toBe(false);
  // Saved, nothing is staged: Refresh asks for the saved selection again.
  await saveAll(page).click();
  await expectSavedAndRead(page);await reopen(page);await view(page, "Preview").click();
  await expect(refresh(page)).toBeEnabled();
  since = mark(api);
  await refresh(page).click();
  await expectCalls(api, postPreview, {atLeast:1}, since);
  expect(callsTo(api, postPreview, since).at(-1)!.body.prompt_config).toEqual({ prompt_block_ids: ["instructions", "account_context", "tone", "escalation", "tone_copy"] });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.preview-error", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await choice(page, "Escalation steps").check();
  await view(page, "Preview").click();
  await refresh(page).click();
  await expect(serverPreview(page)).toContainText(text.escalation);
  // The next refresh fails: the error is shown, the earlier preview and the draft stay.
  api.failures.set(postPreview, 503);
  await refresh(page).click();
  const failed = builder(page).getByRole("alert");
  await expect(failed).toContainText(`${copy.previewFailed} AgentFlow didn’t respond.`);
  await expect(failed).toContainText("The preview below is the last one that loaded.");
  await expect(serverPreview(page)).toContainText(text.escalation);
  await expect(refresh(page)).toBeEnabled();await expect(refresh(page)).toBeFocused();
  // One alert: a refresh that failed is said alone, also when the preview is out of date as well.
  await view(page, "Build").click();await choice(page, "Glossary").check();await view(page, "Preview").click();
  await expect(builder(page).getByRole("alert")).toHaveCount(1);
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  await view(page, "Build").click();await choice(page, "Glossary").uncheck();await view(page, "Preview").click();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await view(page, "Build").click();
  await expect(choice(page, "Escalation steps")).toBeChecked();
  await view(page, "Preview").click();
  await expect(failed).toContainText(copy.previewFailed);
  // Refresh can be asked again, and the error goes when it succeeds.
  api.failures.delete(postPreview);
  const since = mark(api);
  await refresh(page).click();
  await expectCalls(api, postPreview, 1, since);
  await expect(failed).toHaveCount(0);
  await expect(serverPreview(page)).toContainText(renderedRuntime("Current date"));
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.save", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // An inclusion, a new order and a staged copy.
  await choice(page, "Escalation steps").check();
  await move(lane(page, "Conversation context"), "Tone", "down").click();
  await openDetails(library(page), "Tone");
  await panelAction(page, "Duplicate").click();
  let since = mark(api);
  await saveAll(page).click();
  // One request: the ordered IDs, the staged block, and the revisions the draft started from.
  const body = await savedBody(api, since);
  expect(body).toEqual({
    prompt_block_ids: ["instructions", "account_context", "tone", "escalation", "tone_copy"],
    block_mutations: [{ action: "create", block_id: "tone_copy", block_type: "dynamic", body: text.tone, description: "How the agent sounds", message: "system", mode: "cached", scope: "conversation", tags: ["voice"] }],
    expected_revision: 7, expected_catalog_revision: catalogRevision,
  });
  // The save is confirmed by reading the prompt again, and that read is the new baseline.
  await expectCalls(api, getConfig, { atLeast: 1 }, since);await expectCalls(api, getBlocks, { atLeast: 1 }, since);
  await expect(page.getByRole("main").getByText("Changes saved.", { exact: true })).toBeVisible();
  await expect(editButton(page)).toBeFocused();
  await expectSavedAndRead(page);await reopen(page);
  await expect(saveAll(page)).toBeDisabled();
  expect(promptOf(api).config.prompt_block_ids).toEqual(["instructions", "account_context", "tone", "escalation", "tone_copy"]);
  // The next save starts from the saved revisions and carries no block that is already saved.
  await choice(page, "Glossary").check();
  since = mark(api);
  await saveAll(page).click();
  const next = await savedBody(api, since);
  expect(next).toEqual({ prompt_block_ids: ["instructions", "account_context", "tone", "escalation", "tone_copy", "glossary"], expected_revision: 8, expected_catalog_revision: promptOf(api).config.catalog_revision });
  expect(next.expected_catalog_revision).not.toBe(catalogRevision);
  await expectSavedAndRead(page);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return names(lane(reloaded, "Conversation context")); });
  expect(saved.filter(name => ["Account context", "Tone", "Escalation steps", "Glossary"].includes(name))).toEqual(["Account context", "Tone", "Escalation steps", "Glossary"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.save-error", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // Case 1: AgentFlow refuses the save. The error is shown where Save was pressed and the draft is kept.
  await choice(page, "Escalation steps").check();
  api.failNth(putConfig, 1, 422);
  let since = mark(api);
  await saveAll(page).click();
  await expect(alerts(page).first()).toHaveText(new RegExp(copy.refused.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  // The builder is on screen, so the alert does not offer to go to it; from another section it does.
  await expect(page.getByRole("button", { name: "Go to Prompt Builder", exact: true })).toHaveCount(0);
  await expectCalls(api, putConfig, 1, since);
  await expect(choice(page, "Escalation steps")).toBeChecked();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expect(promptOf(api).config.prompt_block_ids).toEqual(savedIds);
  // It can be fixed or simply saved again.
  await choice(page, "Glossary").check();
  since = mark(api);
  await saveAll(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions", "tone", "account_context", "escalation", "glossary"]);
  await expectSavedAndRead(page);await reopen(page);
  await expect(alerts(page)).toHaveCount(0);
  expect(warnings).toEqual([]);

  // Case 2: the save is accepted but the read that confirms it fails. Saving again checks first and does not send it twice.
  const second = await another(browser);
  await choice(second.page, "Escalation steps").check();
  await openDetails(library(second.page), "Tone");
  await panelAction(second.page, "Duplicate").click();
  second.api.failAfter({ write: putConfig, read: getConfig });
  since = mark(second.api);
  await saveAll(second.page).click();
  await expect(alerts(second.page).first()).toContainText(copy.unconfirmed);
  await expectCalls(second.api, putConfig, 1, since);
  await expect(choice(second.page, "Escalation steps")).toBeChecked();
  await saveAll(second.page).click();
  await expectSavedAndRead(second.page);await reopen(second.page);
  await expect(alerts(second.page)).toHaveCount(0);
  expect(callsTo(second.api, putConfig, since)).toHaveLength(1);
  await expect(choice(second.page, "Escalation steps")).toBeChecked();
  expect(second.warnings).toEqual([]);
  await second.context.close();

  // Case 3: no answer at all, and the save was not applied. Saving again checks, then sends it once more.
  const third = await another(browser);
  await choice(third.page, "Escalation steps").check();
  third.api.failNth(putConfig, 1, 503);
  since = mark(third.api);
  await saveAll(third.page).click();
  await expect(alerts(third.page).first()).toContainText(copy.unconfirmed);
  await expect(status(third.page, "Unsaved changes")).toBeVisible();
  await saveAll(third.page).click();
  await expectSavedAndRead(third.page);
  expect(callsTo(third.api, putConfig, since)).toHaveLength(2);
  expect(promptOf(third.api).config.prompt_block_ids).toEqual(["instructions", "tone", "account_context", "escalation"]);
  expect(third.warnings).toEqual([]);
  await third.context.close();
});

test("sdk/config.agents.prompt.busy", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await choice(page, "Escalation steps").check();
  await expect(saveAll(page)).toBeEnabled();
  // Previewing: the builder says so, and the page's Save is unavailable until it finishes.
  await view(page, "Preview").click();
  const previewing = api.hold(postPreview);
  await refresh(page).click();
  await previewing.held;
  await expect(builder(page).getByRole("status").filter({ hasText: copy.refreshing })).toBeVisible();
  await expect(saveAll(page)).toBeDisabled();await expect(saveSection(page)).toBeDisabled();
  await refresh(page).click({ force: true });
  previewing.release();
  await expect(serverPreview(page)).toContainText(text.escalation);
  await expect(builder(page).getByRole("status").filter({ hasText: copy.refreshing })).toHaveCount(0);
  await expect(saveAll(page)).toBeEnabled();
  expect(callsTo(api, postPreview).filter(call=>call.body.prompt_config!==null)).toHaveLength(1);
  // Saving: the builder says so, its controls wait, and a second Save cannot be pressed.
  const saving = api.hold(putConfig), since = mark(api);
  await saveAll(page).click();
  await saving.held;
  await expect(builder(page).getByRole("status").filter({ hasText: copy.saving })).toBeVisible();
  await expect(saveAll(page)).toBeDisabled();await expect(saveSection(page)).toBeDisabled();
  await expect(refresh(page)).toBeDisabled();
  await view(page, "Build").click();
  await expect(choice(page, "Glossary")).toBeDisabled();
  for (const direction of ["up", "down"] as const) await expect(move(lane(page, "Conversation context"), "Account context", direction)).toHaveAttribute("aria-disabled", "true");
  saving.release();
  await expectSavedAndRead(page);await reopen(page);
  await expect(builder(page).getByRole("status").filter({ hasText: copy.saving })).toHaveCount(0);
  await expect(choice(page, "Glossary")).toBeEnabled();
  expect(callsTo(api, putConfig, since)).toHaveLength(1);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.save-conflict", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await choice(page, "Escalation steps").check();
  await backButton(page).click();await box(page).fill("Text that must not be written.");await showBuilder(page);
  // Someone else saves the prompt: another selection, the next revision.
  builderSaved(promptOf(api), { blockIds: ["instructions", "tone", "glossary"] });
  let since = mark(api);
  await saveAll(page).click();
  // Refused before anything is written, in any section; the builder says why and offers the way out.
  const note = builder(page).getByRole("alert");
  await expect(note).toHaveText(new RegExp(copy.conflict));
  await expect(alerts(page)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Go to Prompt Builder", exact: true })).toHaveCount(0);
  await expect(reloadBlocks(page)).toBeFocused();
  expectNoWrites(api, since);
  await expect(choice(page, "Escalation steps")).toBeChecked();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // On another section the page's own alert says it, and leads back here.
  await goSection(page, "config");
  await saveAll(page).click();
  await expect(alerts(page).first()).toContainText(copy.conflictHost);
  await page.getByRole("button", { name: "Go to Prompt Builder", exact: true }).click();
  await expect(note).toHaveText(new RegExp(copy.conflict));
  expectNoWrites(api, since);
  expect(promptOf(api).config.prompt_block_ids).toEqual(["instructions", "tone", "glossary"]);
  // Reload takes the saved prompt as the draft. Nothing newer is overwritten.
  await reloadBlocks(page).click();
  await expect(note).toHaveCount(0);
  // The button that was pressed is gone with its alert: focus is on the builder's heading.
  await expect(builder(page).getByRole("heading", { name: "Prompt Builder", exact: true })).toBeFocused();
  await expect(choice(page, "Glossary")).toBeChecked();
  await expect(choice(page, "Escalation steps")).not.toBeChecked();await expect(choice(page, "Account context")).not.toBeChecked();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Safety rules", "Glossary"]);
  expectNoWrites(api, since);
  // From there a change saves against the newer revision and keeps what the other save chose.
  await choice(page, "Escalation steps").check();
  await backButton(page).click();await box(page).fill(savedText);await showBuilder(page);
  since = mark(api);
  await saveAll(page).click();
  const body = await savedBody(api, since);
  expect(body.prompt_block_ids).toEqual(["instructions", "tone", "escalation", "glossary"]);
  expect(body.expected_revision).toBe(8);
  await expectSavedAndRead(page);await reopen(page);
  expect(warnings).toEqual([]);

  // The block catalog changed (a block was created or edited elsewhere): the same refusal.
  const second = await another(browser);
  await choice(second.page, "Escalation steps").check();
  nextCatalogRevision(promptOf(second.api));
  since = mark(second.api);
  await saveAll(second.page).click();
  await expect(builder(second.page).getByRole("alert")).toHaveText(new RegExp(copy.conflict));
  expectNoWrites(second.api, since);
  // A reload that fails keeps the draft and says so; Cancel then leaves, and the next Edit starts from what is saved.
  second.api.failures.set(getBlocks, 503);
  await reloadBlocks(second.page).click();
  await expect(builder(second.page).getByRole("alert")).toContainText("Couldn’t reload prompt blocks.");
  // The button was disabled while the read ran; focus is back on it, not on the page behind.
  await expect(reloadBlocks(second.page)).toBeEnabled();await expect(reloadBlocks(second.page)).toBeFocused();
  await expect(choice(second.page, "Escalation steps")).toBeChecked();
  second.api.failures.delete(getBlocks);
  await cancelButton(second.page).click();
  await enterAgentEdit(second.page);await expect(box(second.page)).toBeVisible();await showBuilder(second.page);
  await expect(builder(second.page).getByRole("alert")).toHaveCount(0);
  await expect(choice(second.page, "Escalation steps")).not.toBeChecked();
  await choice(second.page, "Escalation steps").check();
  since = mark(second.api);
  await saveAll(second.page).click();
  expect((await savedBody(second.api, since)).expected_catalog_revision).toBe(promptOf(second.api).config.catalog_revision);
  await expectSavedAndRead(second.page);
  expect(second.warnings).toEqual([]);
  await second.context.close();
});

test("sdk/config.agents.prompt.save-confirmation-error", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await choice(page, "Escalation steps").check();
  await backButton(page).click();
  await box(page).fill("New instruction text.");
  // The builder's save is accepted and confirmed; the read of the instructions that follows it fails.
  let builderWritten = false;
  api.failNth(call => { if (call.method === "PUT" && call.path === `${prompts}`) builderWritten = true;return builderWritten && call.method === "GET" && call.path === `${prompts}`; }, 2, 503);
  const since = mark(api);
  await saveAll(page).click();
  const alert = alerts(page).first();
  // The builder is reported as saved, never as rolled back, and the instruction text was not written.
  await expect(alert).toContainText("Saved Prompt Builder.");
  await expect(alert).toContainText("Couldn’t save Instructions");
  await expect(alert).not.toContainText(/rolled back|wasn’t saved\. Prompt Builder/);
  const sent = callsTo(api, putConfig, since);
  expect(sent).toHaveLength(1);
  expect(sent[0].body.prompt_block_ids).toEqual(["instructions", "tone", "account_context", "escalation"]);
  expect(sent[0].body.block_mutations).toBeUndefined();
  expect(promptOf(api).blocks.find(block => block.id === "instructions")?.body).toBe(savedText);
  expect(promptOf(api).config.prompt_block_ids).toEqual(["instructions", "tone", "account_context", "escalation"]);
  // The builder keeps its saved baseline; the text is still an unsaved draft.
  await expect(box(page)).toHaveValue("New instruction text.");
  await expect(builder(page).getByText(copy.hiddenDirty, { exact: true })).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await showBuilder(page);
  await expect(choice(page, "Escalation steps")).toBeChecked();
  // Saving again writes the text on top of what the builder saved, and does not send the builder's save again.
  const retry = mark(api);
  await saveAll(page).click();
  await expectSavedAndRead(page);await reopen(page);
  const again = callsTo(api, putConfig, retry);
  expect(again).toHaveLength(1);
  expect(again[0].body.prompt_block_ids).toEqual(["instructions", "tone", "account_context", "escalation"]);
  expect(again[0].body.block_mutations).toMatchObject([{ action: "update", block_id: "instructions", body: "New instruction text." }]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.host-controls", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  for (const name of ["Build", "Preview"] as const) {
    await view(page, name).click();
    await expect(saveAll(page), name).toBeVisible();
    await expect(builder(page).getByRole("button", { name: /^(Restore|Reset)/ }), name).toHaveCount(0);
  }
  await view(page, "Build").click();
  // The page owns them: clean, there is nothing to save.
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await expect(saveAll(page)).toBeDisabled();await expect(saveSection(page)).toBeDisabled();
  await choice(page, "Escalation steps").check();
  // Dirty is registered with the page: its status, Save changes and the section Save.
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await expect(saveAll(page)).toBeEnabled();await expect(saveSection(page)).toBeEnabled();
  // Leaving the agent asks, and names the section the builder is in.
  await backButton(page).click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).first().click();
  await expect(leaveDialog(page)).toContainText("You have unsaved changes in Instructions.");
  await leaveDialog(page).getByRole("button", { name: "Close dialog", exact: true }).click();
  await showBuilder(page);
  await expect(choice(page, "Escalation steps")).toBeChecked();
  // The section Save saves it.
  let since = mark(api);
  await saveSection(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions", "tone", "account_context", "escalation"]);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await expect(builderDrawer(page).getByText("Changes saved.", { exact: true })).toBeVisible();
  // The page's Cancel discards it and leaves Edit; the builder is gone with it.
  await choice(page, "Glossary").check();
  since = mark(api);
  await builderDrawer(page).getByRole("button", { name: "Discard agent changes", exact: true }).click();
  await expectAgentReadState(page);
  await expect(editButton(page)).toBeFocused();
  await expect(page.getByRole("main").getByText("Draft changes discarded. Prompt Builder changes were already saved.", { exact: true })).toBeVisible();
  await expect(builder(page)).toHaveCount(0);
  expectNoWrites(api, since);
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();await showBuilder(page);
  await expect(choice(page, "Glossary")).not.toBeChecked();await expect(choice(page, "Escalation steps")).toBeChecked();
  expect(warnings).toEqual([]);
});

test("p10/a save from the drawer can return to an invalid field in another section", async ({ page, context: browserContext }) => {
  const api = await editInstructions(browserContext, page);
  const name = page.getByRole("textbox", { name: "Name (required)", exact: true });
  await goSection(page, "config");
  await name.fill("");
  await goSection(page, "instructions");
  await showBuilder(page);
  await choice(page, "Escalation steps").check();
  const since = mark(api);
  await saveAll(page).click();
  await builderDrawer(page).getByRole("button", { name: "Go to Name", exact: true }).click();
  await expect(builderDrawer(page)).toBeHidden();
  await expect(name).toBeFocused();
  await expect(name).toHaveValue("");
  expectNoWrites(api, since);
  await goSection(page, "instructions");
  await showBuilder(page);
  await expect(choice(page, "Escalation steps")).toBeChecked();
  await goSection(page, "config");
  await name.fill("Updated specialist");
  await goSection(page, "instructions");
  await showBuilder(page);
  await saveSection(page).click();
  await expect(builderDrawer(page).getByText("Instructions saved.", { exact: true })).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expect(writes(api, since).map(call => call.method)).toEqual(["PUT"]);
});

test("sdk/config.agents.prompt.preview.stale", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await view(page, "Preview").click();
  await refresh(page).click();
  await expect(serverPreview(page)).toContainText(text.tone);
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  // The composition changes after the preview came back: it is still shown, and labelled as out of date.
  await view(page, "Build").click();
  await choice(page, "Tone").uncheck();await choice(page, "Escalation steps").check();
  await view(page, "Preview").click();
  await expect(builder(page).getByText(copy.stale, { exact: true })).toBeVisible();
  await expect(serverPreview(page)).toContainText(text.tone);
  await expect(serverPreview(page)).not.toContainText(text.escalation);
  // Refresh replaces it and the label goes.
  const since = mark(api);
  await refresh(page).click();
  await expectCalls(api, postPreview, 1, since);
  await expect(serverPreview(page)).toContainText(text.escalation);
  await expect(serverPreview(page)).not.toContainText(text.tone);
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  // Undoing a change back to what was previewed is not stale; a change to the instruction text is.
  await view(page, "Build").click();
  await choice(page, "Glossary").check();await choice(page, "Glossary").uncheck();
  await view(page, "Preview").click();
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  // Unsaved instruction text is not in AgentFlow's preview (Core previews the saved blocks): the preview is
  // not out of date, and the view says whose text it shows.
  await expect(builder(page).getByText(copy.savedInstructions, { exact: true })).toHaveCount(0);
  await backButton(page).click();await box(page).fill("Changed instruction text.");await showBuilder(page);
  await view(page, "Preview").click();
  await expect(builder(page).getByText(copy.savedInstructions, { exact: true })).toBeVisible();
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  await expect(serverPreview(page)).toContainText(savedText);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

// ---- Beyond the registry rows ------------------------------------------------------------------

test("p10/a selected block the library no longer has is listed apart and can be removed", async ({ page, context: browserContext }) => {
  // Another person deleted a block this prompt still lists. A save that lists it would be refused, so it must be visible and removable.
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, api => { seed()(api);promptOf(api).config.prompt_block_ids = ["instructions", "tone", "retired_block"]; });
  const gone = order(page).getByRole("group", { name: "No longer available", exact: true });
  // It is not a library choice and has no lane: it is in a group of its own, by a readable name, with Remove.
  await expectOrder(gone, ["Retired Block"]);
  await expect(row(gone, "Retired Block")).toContainText("Not in the library");
  await expect(choice(page, "Retired Block")).toHaveCount(0);
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions"]);
  await expect(builder(page)).not.toContainText("retired_block");
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await gone.getByRole("button", { name: "Remove Retired Block", exact: true }).click();
  await expect(gone).toHaveCount(0);
  await expect(builder(page).getByRole("heading", { name: "Prompt Builder", exact: true })).toBeFocused();
  const since = mark(api);
  await saveAll(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions", "tone"]);
  await expectSavedAndRead(page);
  expect(warnings).toEqual([]);
});

test("p10/Block Preview's saved block list stays mounted behind the drawer", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const others = (target: Page) => target.getByRole("region", { name: "Other prompt blocks", exact: true });
  const savedBlocks = (target: Page) => others(target).getByRole("list", { name: "Included prompt blocks", exact: true }).getByRole("listitem");
  const shown = async (how: string, count = 4) => { await expect(others(page), how).toBeVisible();await expect(savedBlocks(page), how).toHaveCount(count); };
  const api = await editInstructions(browserContext, page);
  await shown("before the builder opens");
  // Open: hidden. Back: shown again, with the saved blocks (Tone, Account context, Safety rules, Current date).
  await showBuilder(page);
  await expect(others(page)).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Other prompt blocks", exact: true, includeHidden: true })).toHaveCount(1);
  await backButton(page).click();
  await shown("after Back");
  await expect(savedBlocks(page).first()).toContainText("Tone");
  // Leaving Edit with the builder open.
  await showBuilder(page);
  await expect(others(page)).toHaveCount(0);
  await cancelButton(page).click();
  await expectAgentReadState(page);
  await tab(page, "Block Preview").click();
  await shown("after leaving Edit");
  // Edit again: the builder starts closed, so the list is there.
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();
  await shown("in a new Edit");
  await showBuilder(page);
  await backButton(page).click();
  await tab(page, "Full Preview").click();await tab(page, "Block Preview").click();
  await shown("after returning from Full Preview");
  // Another section and back.
  await goSection(page, "config");await goSection(page, "instructions");
  await shown("after returning to Instructions");
  await page.getByRole("link", { name: "Back to agents", exact: true }).first().click();
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
  await goSection(page, "instructions");
  await tab(page, "Block Preview").click();
  await expect(others(page)).toBeVisible();
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();
  await expect(others(page)).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("p10/Block Preview's saved list follows a builder save, a reload and a cancelled conflict", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const others = (target: Page) => target.getByRole("region", { name: "Other prompt blocks", exact: true });
  const savedNames = (target: Page) => others(target).getByRole("list", { name: "Included prompt blocks", exact: true }).getByRole("listitem").locator("summary").allTextContents();
  const api = await open(browserContext, page);
  // A confirmed builder save: the list shows what was saved, without leaving Edit.
  await choice(page, "Escalation steps").check();
  await saveAll(page).click();
  await expectSavedAndRead(page);await reopen(page);
  await backButton(page).click();
  await expect.poll(() => savedNames(page)).toEqual([expect.stringContaining("Tone"), expect.stringContaining("Account context"), expect.stringContaining("Escalation steps"), expect.stringContaining("Safety rules"), expect.stringContaining("Current date")]);
  // A conflict found while the builder is closed opens it, where the way out is.
  await showBuilder(page);
  await choice(page, "Glossary").check();
  await backButton(page).click();
  builderSaved(promptOf(api), { blockIds: ["instructions", "tone"] });
  await saveAll(page).click();
  await expect(builder(page).getByRole("alert")).toHaveText(new RegExp(copy.conflict));
  await expect(library(page)).toBeVisible();
  await expect(reloadBlocks(page)).toBeFocused();
  // Reload: the saved list follows the prompt that was read.
  await reloadBlocks(page).click();
  await expect(builder(page).getByRole("alert")).toHaveCount(0);
  await backButton(page).click();
  await expect.poll(() => savedNames(page)).toEqual([expect.stringContaining("Tone"), expect.stringContaining("Safety rules"), expect.stringContaining("Current date")]);
  expect(warnings).toEqual([]);

  // A conflict left by Cancel: the saved view shows the prompt as it is saved now, not as this page first read it.
  const second = await another(browser);
  await choice(second.page, "Escalation steps").check();
  builderSaved(promptOf(second.api), { blockIds: ["instructions", "account_context"] });
  await saveAll(second.page).click();
  await expect(builder(second.page).getByRole("alert")).toHaveText(new RegExp(copy.conflict));
  await cancelButton(second.page).click();
  await expectAgentReadState(second.page);
  await tab(second.page, "Block Preview").click();
  await expect.poll(() => savedNames(second.page)).toEqual([expect.stringContaining("Account context"), expect.stringContaining("Safety rules"), expect.stringContaining("Current date")]);
  expectNoWrites(second.api);
  expect(second.warnings).toEqual([]);
  await second.context.close();
});

test("p10/a reload that answers after Edit was left cannot bring back an older saved prompt", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await choice(page, "Escalation steps").check();
  builderSaved(promptOf(api), { blockIds: ["instructions", "tone"] });
  await saveAll(page).click();
  await expect(reloadBlocks(page)).toBeFocused();
  // The reload's read is held (it carries the prompt as it is now, revision 8). Meanwhile Edit is left and
  // entered again, the builder reads the prompt afresh, and a change is saved: revision 9.
  const held = api.hold(getBlocks);
  await reloadBlocks(page).click();
  await held.held;
  try {
    await expect(choice(page, "Glossary")).toBeDisabled();
    await expect(saveSection(page)).toBeDisabled();
  } catch (error) {
    held.release();
    throw error;
  }
  await cancelButton(page).click();
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();
  await showBuilder(page);
  await choice(page, "Glossary").check();
  await saveAll(page).click();
  await expectSavedAndRead(page);await reopen(page);
  expect(promptOf(api).config.revision).toBe(9);
  await choice(page, "Account context").check();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  held.release();
  await page.waitForTimeout(300);
  // The late answer changes nothing: not the draft, and not what the next save starts from. If it had
  // become the baseline, this save would carry revision 8 and be refused as a conflict that nobody caused.
  await expect(choice(page, "Account context")).toBeChecked();await expect(choice(page, "Glossary")).toBeChecked();
  await expect(builder(page).getByRole("alert")).toHaveCount(0);
  const since = mark(api);
  await saveAll(page).click();
  const body = await savedBody(api, since);
  expect(body.prompt_block_ids).toEqual(["instructions", "tone", "account_context", "glossary"]);
  expect(body.expected_revision).toBe(9);
  await expectSavedAndRead(page);
  await expect(alerts(page)).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("p10/closing the drawer while a prompt reload is pending preserves the draft", async ({ page, context: browserContext }) => {
  const api = await open(browserContext, page);
  await choice(page, "Escalation steps").check();
  builderSaved(promptOf(api), { blockIds: ["instructions", "tone"] });
  await saveAll(page).click();
  await expect(reloadBlocks(page)).toBeFocused();

  const held = api.hold(getBlocks);
  try {
    await reloadBlocks(page).click();
    await held.held;
    await backButton(page).click();
    await expect(openButton(page)).toBeFocused();
    await showBuilder(page);
    await expect(choice(page, "Escalation steps")).toBeChecked();
    await expect(reloadBlocks(page)).toBeEnabled();
  } finally {
    held.release();
  }
  await reloadBlocks(page).click();
  await expect(choice(page, "Escalation steps")).not.toBeChecked();
  expectNoWrites(api);
});

test("p10/AgentFlow's selection rules: slot order is kept, and a full prompt takes no more", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  // 22 more optional blocks in the first slot, so the prompt can be filled to the SDK's 25.
  const extra = Array.from({ length: 22 }, (_, index) => builderBlock(`extra_${String(index).padStart(2, "0")}`, "conversation_context", { label: `Extra ${index + 1}`, description: "", body: `Extra text ${index + 1}.` }));
  const blocks = catalog();
  blocks.splice(5, 0, ...extra);
  const api = await open(browserContext, page, seed(blocks, ["instructions", "glossary"]));
  // Chosen after a block of a later slot, a block still goes to its own slot's place.
  await choice(page, "Tone").check();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Safety rules", "Glossary"]);
  for (let index = 1; index <= 22; index++) await choice(page, `Extra ${index}`).check();
  // 25 are selected. One more is not taken, and the builder says why beside the library.
  await choice(page, "Account context").click();
  await expect(choice(page, "Account context")).not.toBeChecked();
  // It is said on the row that was pressed, in view, not at the top of a long library.
  const note = library(page).locator("li").filter({ hasText: "Account context" }).getByRole("status");
  await expect(note).toHaveText("A prompt can include up to 25 blocks. Remove one to add another.");
  await expect(note).toBeInViewport();
  // Neither is a copy.
  await openDetails(library(page), "Tone");
  await panelAction(page, "Duplicate").click();
  await expect(choice(page, "Tone Copy")).toHaveCount(0);
  await expect(panel(page).getByRole("status")).toHaveText("A prompt can include up to 25 blocks. Remove one to add another.");
  await closePanel(page).click();
  // Add in a block's details: said there, under the button, and not on its library row.
  await openDetails(library(page), "Account context");
  await panelAction(page, "Add to prompt").click();
  await expect(panel(page).getByRole("status")).toHaveText("A prompt can include up to 25 blocks. Remove one to add another.");
  await expect(panel(page).getByRole("status")).toBeInViewport();
  await expect(library(page).getByText("A prompt can include up to 25 blocks.", { exact: false })).toHaveCount(0);
  await expect(panelAction(page, "Add to prompt")).toBeVisible();
  // The next change that is taken clears it there too.
  await choice(page, "Extra 21").uncheck();
  await expect(panel(page).getByRole("status")).toHaveCount(0);
  await choice(page, "Extra 21").check();
  await closePanel(page).click();
  await choice(page, "Account context").click();
  await expect(note).toBeInViewport();
  // The next change that is taken clears the notice.
  await choice(page, "Extra 22").uncheck();
  await expect(library(page).getByText("A prompt can include up to 25 blocks.", { exact: false })).toHaveCount(0);
  await choice(page, "Account context").check();
  const since = mark(api);
  await saveAll(page).click();
  const body = await savedBody(api, since);
  expect(body.prompt_block_ids).toEqual(["instructions", "tone", ...Array.from({ length: 21 }, (_, index) => `extra_${String(index).padStart(2, "0")}`), "account_context", "glossary"]);
  await expectSavedAndRead(page);
  // The synthetic Core refuses what Core's checkout refuses: a selection out of slot order, and a managed block.
  const refused = async (ids: string[]) => { const response = await api.fetcher(`http://core.test/api/v1${prompts.replace("/api/v1", "")}`, { method: "PUT", headers: { "content-type": "application/json" }, body: JSON.stringify({ prompt_block_ids: ids, expected_revision: promptOf(api).config.revision, expected_catalog_revision: promptOf(api).config.catalog_revision }) });return [response.status, JSON.stringify(await response.json())] as const; };
  const disorder = await refused(["instructions", "glossary", "tone"]);
  expect(disorder[0]).toBe(400);expect(disorder[1]).toContain("Invalid prompt composition: prompt_block_ids cannot reorder blocks across locked slots");
  // The draft preview refuses the same, and a block that is only staged: Core's preview does not apply staged changes.
  const preview = async (body: object) => { const response = await api.fetcher(`http://core.test${prompts}/preview`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({prompt_config:body}) });return [response.status, JSON.stringify(await response.json())] as const; };
  expect(await preview({ prompt_block_ids: ["instructions", "glossary", "tone"] })).toEqual([400, expect.stringContaining("prompt_block_ids cannot reorder blocks across locked slots")]);
  expect((await preview({ prompt_block_ids: ["instructions", "tone", "tone_copy"], block_mutations: [{ action: "create", block_id: "tone_copy", block_type: "dynamic", body: "x", description: "", message: "system", mode: "cached", scope: "conversation", tags: [] }] }))[0]).toBe(200);
  expect((await preview({ prompt_block_ids: ["instructions", "tone"] }))[0]).toBe(200);
  const managed = await refused(["instructions", "safety_rules"]);
  expect(managed[0]).toBe(400);expect(managed[1]).toContain("prompt_block_ids cannot include managed blocks");
  expect(warnings).toEqual([]);
});

test("p10/a preview that cannot be sent says why, and a pending one does not hold navigation", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, api => { seed()(api);promptOf(api).config.prompt_block_ids = ["instructions", ...Array.from({ length: 25 }, (_, index) => `old_${index}`)]; });
  // More blocks than a draft may have (a prompt saved before the limit): nothing is sent, and the reason is the limit.
  await view(page, "Preview").click();
  await expect(refresh(page)).toBeDisabled();
  await expect(builder(page).getByText("A prompt can include up to 25 blocks. Remove some in Prompt Builder before saving.", { exact: true })).toBeVisible();
  await expect(builder(page).getByRole("alert")).toHaveCount(0);
  expect(callsTo(api, postPreview).filter(call=>call.body.prompt_config!==null)).toEqual([]);
  await expect(saveAll(page)).toBeDisabled();
  // A pending preview: the page's navigation is not swallowed. The preview is given up and the link is followed.
  promptOf(api).config.prompt_block_ids = [...savedIds];
  await cancelButton(page).click();await enterAgentEdit(page);await expect(box(page)).toBeVisible();await showBuilder(page);
  await view(page, "Preview").click();
  await refresh(page).click();
  await expect(serverPreview(page)).toBeVisible();
  // A refusal is AgentFlow answering: it is not reported as AgentFlow not responding.
  api.failNth(postPreview, 1, 400);
  await refresh(page).click();
  await expect(builder(page).getByRole("alert")).toContainText("Couldn’t generate the preview. AgentFlow didn’t accept this draft for preview.");
  await expect(builder(page).getByRole("alert")).not.toContainText("didn’t respond");
  await backButton(page).click();await box(page).fill("Unsaved text.");await showBuilder(page);
  let held = api.hold(postPreview);
  await refresh(page).click();
  await held.held;
  // While it is pending, Save and Cancel wait, and a press that is not a navigation does not give it up.
  await expect(saveAll(page)).toBeDisabled();await expect(cancelButton(page)).toBeDisabled();
  await saveAll(page).click({ force: true });
  await builderDrawer(page).getByRole("heading", { name: "Prompt Builder", exact: true }).click();
  await expect(builder(page).getByRole("status").filter({ hasText: copy.refreshing })).toBeVisible();
  await expect(saveAll(page)).toBeDisabled();
  expectNoWrites(api);
  held.release();
  await expect(builder(page).getByRole("status").filter({ hasText: copy.refreshing })).toHaveCount(0);
  await expect(builder(page).getByRole("alert")).toHaveCount(0);
  // A navigation does: by pointer, and by keyboard.
  held = api.hold(postPreview);
  await refresh(page).click();
  await held.held;
  await goSection(page, "config");
  await expect(page).toHaveURL(/\/config(\?|$)/);
  held.release();
  await goSection(page, "instructions");
  await showBuilder(page);
  held = api.hold(postPreview);
  await refresh(page).click();
  await held.held;
  await page.keyboard.press("Escape");
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator('a[href$="/config"], a[href*="/config?"]').focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/config(\?|$)/);
  held.release();
  await goSection(page, "instructions");
  await showBuilder(page);
  // Back in the builder nothing is stuck: no pending line, the earlier preview is still there, and Refresh works.
  await expect(builder(page).getByRole("status").filter({ hasText: copy.refreshing })).toHaveCount(0);
  await expect(serverPreview(page)).toBeVisible();
  const since = mark(api);
  await refresh(page).click();
  await expectCalls(api, postPreview, 1, since);
  await expect(builder(page).getByRole("alert")).toHaveCount(0);
  await backButton(page).click();
  await expect(box(page)).toHaveValue("Unsaved text.");
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("p10/the prompt order stays in view beside a long library and the drawer reflows on a phone", { tag: '@viewport-matrix' }, async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const extra = Array.from({ length: 28 }, (_, index) => builderBlock(`extra_${String(index).padStart(2, "0")}`, "conversation_context", { label: `Extra ${index + 1}`, description: "Another optional block", body: `Extra text ${index + 1}.` }));
  const blocks = catalog();
  blocks.splice(5, 0, ...extra);
  // 12 blocks selected, so the order is long too.
  const chosen = ["instructions", "tone", "account_context", ...extra.slice(0, 8).map(block => block.id), "glossary"];
  await page.setViewportSize({ width: 1440, height: 900 });
  await open(browserContext, page, seed(blocks, chosen));
  const conversation = lane(page, "Conversation context");
  for (const height of [900, 700]) {
    await page.setViewportSize({ width: 1440, height });
    await order(page).evaluate(element => { element.scrollTop = 0; });
    // Scrolled to the end of the library, the prompt order is still on screen beside it.
    await choice(page, "Sign-off").scrollIntoViewIfNeeded();
    await expect(choice(page, "Sign-off"), `${height}`).toBeInViewport();
    await expect(order(page).getByRole("heading", { name: "Prompt order", exact: true }), `${height}`).toBeInViewport();
    // The order never runs off the screen: its last row can be brought into view without leaving the library's end.
    await row(order(page), "Current date").scrollIntoViewIfNeeded();
    await expect(row(order(page), "Current date"), `${height}`).toBeInViewport();
    await expect(choice(page, "Sign-off"), `${height}`).toBeInViewport();
  }
  // A row moved by keyboard, press after press, keeps its focused control on screen (the order scrolls inside itself).
  await order(page).evaluate(element => { element.scrollTop = 0; });
  await move(conversation, "Tone", "down").click();
  for (let press = 2; press <= 8; press++) {
    await page.keyboard.press("Enter");
    await expect(moveStatus(page).filter({ hasText: `Tone moved to position ${press + 1} of 10.` }), `press ${press}`).toBeVisible();
    await expect(page.locator(":focus"), `press ${press}`).toBeInViewport();
    await expect(row(conversation, "Tone"), `press ${press}`).toBeInViewport();
  }
  await choice(page, "Sign-off").check();
  await row(lane(page, "Reminders"), "Sign-off").scrollIntoViewIfNeeded();
  await expect(row(lane(page, "Reminders"), "Sign-off")).toBeInViewport();
  await expect(choice(page, "Sign-off")).toBeInViewport();
  await page.setViewportSize({ width: 1440, height: 520 });
  await expect(backButton(page)).toBeInViewport();
  await expect(saveAll(page)).toBeInViewport();
  if (responsiveCoverage()) {
    await page.setViewportSize({ width: 320, height: 720 });
    await library(page).getByRole("heading", { name: "Block library", exact: true }).scrollIntoViewIfNeeded();
    await library(page).evaluate(element => { element.scrollTop = 0; });
    await expect(search(page)).toBeInViewport({ ratio: 1 });
    await expect(choice(page, "House style")).toBeInViewport({ ratio: 1 });
    await page.setViewportSize({ width: 390, height: 844 });
    const orderBox = (await order(page).boundingBox())!, libraryBox = (await library(page).boundingBox())!;
    expect(libraryBox.y + libraryBox.height).toBeLessThanOrEqual(orderBox.y);
    expect(orderBox.width).toBeLessThanOrEqual(390);expect(libraryBox.width).toBeLessThanOrEqual(390);
    const launcher = viewDetails(library(page), "Tone");
    await launcher.click();
    await expect(panel(page).getByRole("heading", { name: "Tone" })).toBeFocused();
    await panel(page).getByRole("button", { name: "Back to Prompt Builder" }).click();
    await expect(launcher).toBeFocused();
  }
  expect(warnings).toEqual([]);
});

test("p10/a copy is placed where Core will list it, by lane and by its ID among blocks without an order", async ({ page, context: browserContext }) => {
  // Core sorts the catalog by lane, then `order` (none counts last), then ID. Its registered blocks,
  // the locked ones included, have no order, and neither does a new block: a copy can sort before a
  // locked block and so belong to an earlier slot than the lane's last.
  const warnings = acornWarnings(page);
  const blocks = [
    instructionsBlock(savedText),
    builderBlock("tone", "conversation_context", { label: "Tone", body: text.tone }),
    builderBlock("account_context", "conversation_context", { label: "Account context", body: text.account }),
    requiredBlock("safety_rules", "conversation_context", { label: "Safety rules", body: text.safety, order: null }),
    builderBlock("zeta_notes", "conversation_context", { label: "Zeta notes", body: "Zeta.", order: null }),
    builderBlock("recent_orders", "user_turn_context", { label: "Recent orders", body: text.orders }),
  ];
  const api = await open(browserContext, page, seed(blocks, ["instructions", "tone", "account_context", "zeta_notes", "recent_orders"]));
  const conversation = lane(page, "Conversation context");
  await expectOrder(conversation, ["Tone", "Account context", "Safety rules", "Zeta notes"]);
  // "account_context_copy" sorts before "safety_rules": it joins the first slot, before the locked block.
  await openDetails(library(page), "Account context");
  await panelAction(page, "Duplicate").click();
  await expectOrder(conversation, ["Tone", "Account context", "Account Context Copy", "Safety rules", "Zeta notes"]);
  // "tone_copy" sorts after "safety_rules": it joins the slot after it.
  await openDetails(library(page), "Tone");
  await panelAction(page, "Duplicate").click();
  await expectOrder(conversation, ["Tone", "Account context", "Account Context Copy", "Safety rules", "Zeta notes", "Tone Copy"]);
  // A copy of a user-message block stays in the user-turn lane: the lane follows the message, not only the type.
  await openDetails(library(page), "Recent orders");
  await panelAction(page, "Duplicate").click();
  await expectOrder(lane(page, "User-turn context"), ["Recent orders", "Recent Orders Copy"]);
  await expect(panel(page)).toContainText("User-turn context");
  // The selection is sent in the order Core accepts, and Core's rule (the fixture's) accepts it.
  const since = mark(api);
  await saveAll(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions", "tone", "account_context", "account_context_copy", "zeta_notes", "tone_copy", "recent_orders", "recent_orders_copy"]);
  await expectSavedAndRead(page);await reopen(page);
  await expect(alerts(page)).toHaveCount(0);
  // Saved, the copies are where they were shown.
  await expectOrder(conversation, ["Tone", "Account context", "Account Context Copy", "Safety rules", "Zeta notes", "Tone Copy"]);
  expect(warnings).toEqual([]);
});

test("p10/a block that is turned off is not offered, and a selected one can only be removed", async ({ page, context: browserContext }) => {
  // Core lists a disabled block in the catalog and refuses a selection that includes it.
  const warnings = acornWarnings(page);
  const blocks = catalog().map(block => block.id === "escalation" || block.id === "account_context" ? { ...block, enabled: false } : block);
  const api = await open(browserContext, page, api => { seed(blocks, ["instructions", "tone"])(api);promptOf(api).config.prompt_block_ids = ["instructions", "tone", "account_context"]; });
  // Not a library choice, selected or not.
  await expect(choice(page, "Escalation steps")).toHaveCount(0);
  await expect(choice(page, "Account context")).toHaveCount(0);
  await expect(choices(page)).toHaveCount(optionalNames.length - 2);
  // The one that is still selected is listed apart, as turned off, with Remove; it is in no lane.
  const gone = order(page).getByRole("group", { name: "No longer available", exact: true });
  await expectOrder(gone, ["Account context"]);
  await expect(row(gone, "Account context")).toContainText("Turned off");
  expect(await names(lane(page, "Conversation context"))).not.toContain("Account context");
  // AgentFlow cannot preview a draft that lists it; nothing is sent.
  await view(page, "Preview").click();
  await expect(refresh(page)).toBeDisabled();
  await expect(builder(page).getByText("This draft lists a block that is no longer available. Remove it in Build to preview.", { exact: true })).toBeVisible();
  expect(callsTo(api, postPreview).filter(call=>call.body.prompt_config!==null)).toEqual([]);
  await view(page, "Build").click();
  await gone.getByRole("button", { name: "Remove Account context", exact: true }).click();
  await expect(gone).toHaveCount(0);
  const since = mark(api);
  await saveAll(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions", "tone"]);
  await expectSavedAndRead(page);
  expect(warnings).toEqual([]);
});

test("p10/Reload prompt blocks never takes over the instructions' own baseline", async ({ page, context: browserContext, browser }) => {
  // After a reload, Block Preview's saved list follows the prompt that was read, but only when that cannot hide
  // a change to the instructions from the instructions' own conflict check.
  const instructionsConflict = "The saved instructions changed after you started editing.";
  // 1. The instructions block itself changed elsewhere: the reload does not adopt it. Text typed afterwards is
  //    still checked against what this page first read, so the save is refused, not written over the newer text.
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await choice(page, "Escalation steps").check();
  instructionsSavedElsewhere(promptOf(api), "Text saved by someone else.");
  await saveAll(page).click();
  await expect(reloadBlocks(page)).toBeFocused();
  await reloadBlocks(page).click();
  await expect(builder(page).getByRole("alert")).toHaveCount(0);
  await backButton(page).click();
  await box(page).fill("My text.");
  let since = mark(api);
  await saveAll(page).click();
  await expect(page.getByRole("main").getByRole("alert").first()).toContainText(instructionsConflict);
  expectNoWrites(api, since);
  expect(promptOf(api).blocks.find(block => block.id === "instructions")?.body).toBe("Text saved by someone else.");
  expect(warnings).toEqual([]);

  // 2. The instruction text has unsaved changes at the reload: nothing of the instructions' baseline moves. The
  //    instructions then change elsewhere before the reload is pressed; the save that follows is refused.
  const second = await another(browser);
  await choice(second.page, "Escalation steps").check();
  await backButton(second.page).click();await box(second.page).fill("My text.");await showBuilder(second.page);
  builderSaved(promptOf(second.api), { blockIds: ["instructions", "tone"] });
  await saveAll(second.page).click();
  await expect(reloadBlocks(second.page)).toBeFocused();
  instructionsSavedElsewhere(promptOf(second.api), "Text saved by someone else.");
  await reloadBlocks(second.page).click();
  await expect(builder(second.page).getByRole("alert")).toHaveCount(0);
  since = mark(second.api);
  await saveAll(second.page).click();
  await expect(second.page.getByRole("main").getByRole("alert").first()).toContainText(instructionsConflict);
  expectNoWrites(second.api, since);
  expect(promptOf(second.api).blocks.find(block => block.id === "instructions")?.body).toBe("Text saved by someone else.");
  expect(second.warnings).toEqual([]);
  await second.context.close();
});

// ---- Fix B: a block that is added again goes back where it was ------------------------------------

test("p10/a block left out and added again in the same Edit goes back to its place in its slot; in a later Edit it joins the end", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(catalog(), ["instructions", "tone", "account_context", "escalation", "glossary"]));
  const conversation = lane(page, "Conversation context"), start = ["Tone", "Account context", "Escalation steps", "Safety rules", "Glossary"];
  await expectOrder(conversation, start);
  // The middle block of a slot, by its checkbox: back between its neighbours, and the draft is the saved prompt again.
  await choice(page, "Account context").uncheck();
  await expectOrder(conversation, ["Tone", "Escalation steps", "Safety rules", "Glossary"]);
  await choice(page, "Account context").check();
  await expectOrder(conversation, start);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  // From its details, after the question: the same.
  await openDetails(library(page), "Tone");
  await panelAction(page, "Remove from prompt").click();
  await removeDialog(page, "Tone").getByRole("button", { name: "Remove block", exact: true }).click();
  await expectOrder(conversation, ["Account context", "Escalation steps", "Safety rules", "Glossary"]);
  await panelAction(page, "Add to prompt").click();
  await expectOrder(conversation, start);
  await closePanel(page).click();
  // Every optional block left out at once, then added again in another order: each finds its place among the ones already back.
  await deselectAll(page).click();
  await expectOrder(conversation, ["Safety rules"]);
  for (const name of ["Escalation steps", "Glossary", "Tone", "Account context"]) await choice(page, name).check();
  await expectOrder(conversation, start);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  // Its neighbours were moved meanwhile: it goes back after the block it used to follow, wherever that is now.
  await choice(page, "Escalation steps").uncheck();
  await move(conversation, "Tone", "down").click();
  await expectOrder(conversation, ["Account context", "Tone", "Safety rules", "Glossary"]);
  await choice(page, "Escalation steps").check();
  await expectOrder(conversation, ["Account context", "Escalation steps", "Tone", "Safety rules", "Glossary"]);
  expectNoWrites(api);
  // Saved without it, the place is not remembered into the next Edit: there it joins the end of its slot, as any block added.
  await choice(page, "Account context").uncheck();
  const since = mark(api);
  await saveAll(page).click();
  expect((await savedBody(api, since)).prompt_block_ids).toEqual(["instructions", "escalation", "tone", "glossary"]);
  await expectSavedAndRead(page);await reopen(page);
  await choice(page, "Account context").check();
  await expectOrder(conversation, ["Escalation steps", "Tone", "Account context", "Safety rules", "Glossary"]);
  // Every order above is one Core accepts: the block never left its slot.
  const again = mark(api);
  await saveAll(page).click();
  expect((await savedBody(api, again)).prompt_block_ids).toEqual(["instructions", "escalation", "tone", "account_context", "glossary"]);
  await expectSavedAndRead(page);
  expect(warnings).toEqual([]);
});

test("p10/Back to Block Preview gives up a pending preview at once, and its late answer is not shown", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await view(page, "Preview").click();
  const held = api.hold(postPreview);
  await refresh(page).click();
  await held.held;
  await expect(cancelButton(page)).toBeDisabled();
  // Back to Block Preview hides the builder, and with it the only place that says a preview is pending: the page is free at once.
  await backButton(page).click();
  await expect(openButton(page)).toBeVisible();
  await expect(cancelButton(page)).toBeEnabled();
  held.release();
  // The answer that arrives later is not shown as this draft's preview, and is not an error.
  await showBuilder(page);
  await expect(view(page, "Preview")).toHaveAttribute("aria-selected", "true");
  await expect(draftPreview(page)).toBeVisible();
  await expect(serverPreview(page)).toHaveCount(0);
  await expect(builder(page).getByRole("alert")).toHaveCount(0);
  await expect(builder(page).getByRole("status").filter({ hasText: copy.refreshing })).toHaveCount(0);
  // Refresh works again, and this time its answer is shown.
  await refresh(page).click();
  await expect(serverPreview(page)).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("p10/Reload prompt blocks forgets where blocks were: the saved prompt is the order now", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(catalog(), ["instructions", "tone", "account_context", "escalation"]));
  const conversation = lane(page, "Conversation context");
  // Tone is left out here; elsewhere the prompt is saved without it.
  await choice(page, "Tone").uncheck();
  builderSaved(promptOf(api), { blockIds: ["instructions", "account_context", "escalation"] });
  await saveAll(page).click();
  await expect(builder(page).getByRole("alert")).toHaveText(new RegExp(copy.conflict));
  await reloadBlocks(page).click();
  await expect(builder(page).getByRole("alert")).toHaveCount(0);
  await expectOrder(conversation, ["Account context", "Escalation steps", "Safety rules"]);
  // Added now, Tone was never in this prompt's order: it joins the end of its slot, not the place it had before the reload.
  await choice(page, "Tone").check();
  await expectOrder(conversation, ["Account context", "Escalation steps", "Tone", "Safety rules"]);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("p10/after a section Save saved something during the conflict, Prompt Builder's note no longer says nothing was saved", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await choice(page, "Escalation steps").check();
  builderSaved(promptOf(api), { blockIds: ["instructions", "tone", "glossary"] });
  await saveAll(page).click();
  const note = builder(page).getByRole("alert");
  // The refused Save saved nothing, and the note says so.
  await expect(note).toHaveText(new RegExp(copy.conflict));
  // Config is saved on its own while the conflict stands.
  await goSection(page, "config");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Saved during the conflict.");
  const since = mark(api);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expectCalls(api, patch, 1, since);
  await expect(page.getByRole("button", { name: "Save config", exact: true })).toHaveCount(0);
  // Back in Prompt Builder the conflict still stands, with its way out, but nothing claims that nothing was saved.
  await goSection(page, "instructions");
  await showBuilder(page);
  await expect(note).toHaveText("The saved prompt changed after you opened Prompt Builder. Reloading replaces your Prompt Builder changes.");
  await expect(page.getByRole("main", { includeHidden: true })).not.toContainText("Nothing was saved");
  await expect(choice(page, "Escalation steps")).toBeChecked();await expect(reloadBlocks(page)).toBeVisible();
  expect(warnings).toEqual([]);
});
