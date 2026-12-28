import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import type { Browser, BrowserContext, Locator, Page } from "@playwright/test";
import { callsTo, connect, expect, expectCalls, expectNoWrites, expectSavedAndRead, mark, openSpecialist, reloadAndReadBack, specialistId, test, wirePaths } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { instructionsChangeWithBuilderSave } from "../../fixtures/sdk/aggregate-save";
import { instructionsBlock } from "../../fixtures/sdk/instructions";
import { builderBlock, coreTemplateInputs, renderedRuntime, requiredBlock, requiredRuntimeBlock, seedBuilderPrompt } from "../../fixtures/sdk/prompt-builder";
import type { WireTemplateInput } from "../../fixtures/sdk/prompt-builder";
import { catalogRevision } from "../../fixtures/sdk/state";
import type { WirePromptBlock } from "../../fixtures/sdk/state";
import { clickSettledClose } from '../drawer-actions';

// P11 · New or edited prompt block — 20 behaviors, listed in docs/workflows/scenes/p11.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// P11 works inside P10's Prompt Builder (Instructions → Block Preview, while editing):
//   "Create block"              in the block library; opens the new-block form
//   dialog "New prompt block"   Block ID, Block type, Description, Prompt text; for a dynamic template
//                               the available values, Applies to, and Advanced execution settings
//                               (Placement, Resolution). Cancel and Add to prompt. Add stages a
//                               `create` mutation and includes the block; nothing is written.
//   textbox "Prompt text"       in the details Panel of an included block whose text can be edited.
//                               Typing stages an `update` (or rewrites a staged `create`).
// The page's Save changes is the only save: `prompts.save` with the ordered IDs, the staged
// mutations and both expected revisions.
//
// Two more tests, titled `p11/config.agents.prompt.preview…`, close the two rows scene P10 left open
// (`config.agents.prompt.preview` and `…preview.stale`): Generate previews staged block changes with
// `prompts.full_preview({ prompt_config })`, which Core applies in memory, and a staged block change
// marks a returned preview out of date. They are not in p11.json or p10.json.

type Api = SdkApiFixture;
/** Console warnings a test must not produce: Acorn diagnostics and Vue warnings. */
function acornWarnings(page: Page) {
  const warnings: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && (message.text().includes("acorn-") || message.text().includes("[Vue warn]"))) warnings.push(message.text()); });
  return warnings;
}
const prompts = `${wirePaths.specialist}/prompt-blocks`;
const putConfig = `PUT ${prompts}`, getConfig = `GET ${prompts}`, getBlocks = `GET ${prompts}`, postPreview = `POST ${prompts}/preview`, fullPreview = `POST ${prompts}/preview`;

const savedText = "Authoritative saved instructions.";
const text = {
  tone: "Be concise and warm.", account: "The account is on the Pro plan.", escalation: "Escalate refund requests over $500.",
  glossary: "A seat is one licensed user.", safety: "Never share secrets.", orders: "Orders for {{ user_name }}.", signOff: "Close with the team name.", houseStyle: "Use short paragraphs.",
};
/**
 * The seeded catalog, in Core's catalog order (the same shape P10's spec uses). Saved selection: the
 * instructions, Tone, Account context.
 *   Agent instructions    the instructions, House style
 *   Conversation context  slot 0: Tone, Account context (owned by this agent, revision 3), Escalation steps · Safety rules (required) · slot 1: Glossary
 *   User-turn context     slot 0: Recent orders · Current date (required, filled in at run time)
 *   Reminders             Sign-off (removable; its text and position are fixed)
 * A block created by a save has no `order`, so Core lists it after the ordered blocks of its lane.
 */
const catalog = (): WirePromptBlock[] => [
  instructionsBlock(savedText),
  builderBlock("house_style", "agent_instructions", { label: "House style", description: "How replies are laid out", body: text.houseStyle }),
  builderBlock("tone", "conversation_context", { label: "Tone", description: "How the agent sounds", body: text.tone }),
  builderBlock("account_context", "conversation_context", { label: "Account context", description: "Facts about the account", body: text.account, ownership: "agent", owner_agent_id: specialistId, revision: 3 }),
  builderBlock("escalation", "conversation_context", { label: "Escalation steps", description: "When to hand over to a person", body: text.escalation }),
  requiredBlock("safety_rules", "conversation_context", { label: "Safety rules", description: "Rules every agent follows", body: text.safety }),
  builderBlock("glossary", "conversation_context", { label: "Glossary", description: "Product terms", body: text.glossary }),
  builderBlock("recent_orders", "user_turn_context", { label: "Recent orders", description: "The customer’s latest orders", body: text.orders }),
  requiredRuntimeBlock("current_date", "user_turn_context", { label: "Current date", description: "Today’s date, added when the agent runs" }),
  builderBlock("sign_off", "reminders", { label: "Sign-off", description: "House closing line", body: text.signOff, capabilities: { can_edit: false, can_reorder: false, can_duplicate: false } }),
];
const savedIds = ["instructions", "tone", "account_context"];
const seed = (inputs?: readonly WireTemplateInput[], blockIds: string[] = savedIds) => (api: Api) => { seedBuilderPrompt(api.state, specialistId, { blocks: catalog(), blockIds, ...(inputs ? { inputs } : {}) }); };
const promptOf = (api: Api) => api.state.prompts.get(specialistId)!;
const savedBlock = (api: Api, id: string) => promptOf(api).blocks.find(block => block.id === id);

const copy = {
  formNote: "The block is saved when you save the prompt.",
  idHelp: "Must be unique. Start with a lowercase letter, then use lowercase letters, numbers or underscores.",
  idBlank: "Enter a block ID.",
  idFormat: "Start with a lowercase letter, then use only lowercase letters, numbers or underscores.",
  idTaken: "A block with this ID already exists. Enter a different ID.",
  textRequired: "Add the prompt text this block provides.",
  textTooLong: "Prompt text can be up to 64,000 characters.",
  fixedHint: "The same text is used throughout the conversation.",
  dynamicHint: (placeholder: string) => `Insert a runtime value with its placeholder, for example ${placeholder}.`,
  dynamicHintNoValues: "Enter a dynamic prompt template.",
  discardMessage: "The block details you entered will be discarded.",
  newBlock: "New block. It is saved with the prompt.",
  /** The same block once it is left out: Save changes still creates it. */
  newBlockLeftOut: "Saving still creates this block, in the block library.",
  editorHelp: "Saved with the prompt when you save changes.",
  stale: "The draft changed after this preview was made. Generate a new preview to update it.",
  added: (name: string) => `${name} was added to the prompt.`,
};

// ---- Landmarks (the builder's are P10's) ---------------------------------------------------------
const builder = (page: Page) => page.getByRole("dialog", { name: "Prompt Builder", exact: true });
const openButton = (page: Page) => page.getByRole("button", { name: "Open Prompt Builder", exact: true });
const backButton = (page: Page) => page.getByRole("button", { name: "Back to Block Preview", exact: true });
const view = (page: Page, name: "Build" | "Preview") => page.getByRole("tablist", { name: "Prompt Builder views", exact: true }).getByRole("tab", { name, exact: true });
const library = (page: Page) => builder(page).getByRole("region", { name: "Block library", exact: true });
const choice = (page: Page, name: string) => library(page).getByRole("checkbox", { name, exact: true });
const choices = (page: Page) => library(page).getByRole("checkbox");
const order = (page: Page) => builder(page).getByRole("region", { name: "Prompt order", exact: true });
const lane = (page: Page, name: "Role and policies" | "Conversation context" | "User-turn context" | "Reminders") => order(page).getByRole("group", { name, exact: true });
const rowName = "[data-item-label], [data-p10-block-name]";
const names = (scope: Locator) => scope.locator("li").locator(rowName).allTextContents();
const expectOrder = (scope: Locator, expected: string[]) => expect.poll(() => names(scope), { message: "blocks in order" }).toEqual(expected);
const viewDetails = (scope: Locator, name: string) => scope.getByRole("button", { name: `View ${name} details`, exact: true });
const panel = (page: Page) => builder(page).locator("#prompt-block-details");
const closePanel = (page: Page) => panel(page).getByRole("button", { name: "Close block details", exact: true });
const source = (page: Page, name: string) => panel(page).getByRole("group", { name: `${name} source`, exact: true });
const refresh = (page: Page) => builder(page).getByRole("button", { name: "Generate preview", exact: true });
const draftPreview = (page: Page) => builder(page).getByRole("group", { name: "Draft preview", exact: true });
const serverPreview = (page: Page) => builder(page).getByRole("group", { name: "Preview from AgentFlow", exact: true });
const box = (page: Page) => page.getByRole("textbox", { name: "Agent instructions", exact: true });
const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const saveAll = (page: Page) => page.getByRole("button", { name: "Save changes", exact: true });
/** The page's unsaved-changes status. Read with hidden elements included: an open form makes the page behind it inert. */
const status = (page: Page, label: "Unsaved changes" | "No unsaved changes") => page.getByRole("main", { includeHidden: true }).getByText(label, { exact: true });
const alerts = (page: Page) => page.getByRole("main").getByRole("alert").or(builder(page).locator("[data-p10-save-error]").getByRole("alert"));
const standardOrder = ["Agent instructions", "Tone", "Account context", "Safety rules", "Current date"];

// ---- The new-block form --------------------------------------------------------------------------
const createBlock = (page: Page) => library(page).getByRole("button", { name: "Create block", exact: true });
const form = (page: Page) => page.getByRole("dialog", { name: "New prompt block", exact: true });
const idField = (page: Page) => form(page).getByRole("textbox", { name: "Block ID (required)", exact: true });
const descriptionField = (page: Page) => form(page).getByRole("textbox", { name: "Description", exact: true });
const textField = (page: Page) => form(page).getByRole("textbox", { name: "Prompt text (required)", exact: true });
/** A choice whose label carries a description: its name starts with the choice. */
const radio = (scope: Locator, name: string) => scope.getByRole("radio", { name: new RegExp(`^${name}`) });
const typeGroup = (page: Page) => form(page).getByRole("group", { name: "Block type", exact: true });
const blockType = (page: Page, name: "Fixed text" | "Dynamic template") => radio(typeGroup(page), name);
const appliesTo = (page: Page) => form(page).getByRole("group", { name: "Applies to", exact: true });
const scopeChoice = (page: Page, name: "Conversation context" | "Every user turn") => radio(appliesTo(page), name);
const advanced = (page: Page) => form(page).locator("details").filter({ has: page.locator("summary", { hasText: "Advanced execution settings" }) });
const advancedSummary = (page: Page) => advanced(page).locator("summary");
const placementGroup = (page: Page) => form(page).getByRole("group", { name: "Placement", exact: true });
const placement = (page: Page, name: "System context" | "User-turn context") => placementGroup(page).getByRole("radio", { name, exact: true });
const resolutionGroup = (page: Page) => form(page).getByRole("group", { name: "Resolution", exact: true });
const resolution = (page: Page, name: "Cached" | "Real time") => resolutionGroup(page).getByRole("radio", { name, exact: true });
const values = (page: Page) => form(page).getByRole("list", { name: "Available values", exact: true });
const addToPrompt = (page: Page) => form(page).getByRole("button", { name: "Add to prompt", exact: true });
const cancelForm = (page: Page) => form(page).getByRole("button", { name: "Close drawer", exact: true });
const discardDialog = (page: Page) => page.getByRole("alertdialog", { name: "Discard new block?", exact: true });
const keepEditing = (page: Page) => discardDialog(page).getByRole("button", { name: "Keep editing", exact: true });
const discardBlock = (page: Page) => discardDialog(page).getByRole("button", { name: "Discard block", exact: true });
/** The text of an included, editable block, in its details Panel. */
const editor = (page: Page) => panel(page).getByRole("textbox", { name: "Prompt text (required)", exact: true });

/** Opens the seeded specialist's Instructions in Edit with Prompt Builder open and loaded. */
async function open(browserContext: BrowserContext, page: Page, prepare: (api: Api) => void = seed()) {
  const { api } = await connect(browserContext, page, undefined, prepare);await openSpecialist(page, "instructions");
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();await showBuilder(page);
  return api;
}
async function showBuilder(page: Page) {
  await openButton(page).click();await expect(view(page, "Build")).toBeVisible();
  if (await view(page, "Build").getAttribute("aria-selected") === "true") { await expect(library(page)).toBeVisible();await expect(choices(page).first()).toBeVisible(); }
}
/** A second signed-in page with its own fixture, for the next case of a matrix. */
async function another(browser: Browser, prepare?: (api: Api) => void) {
  const browserContext = await browser.newContext({ baseURL: test.info().project.use.baseURL }), page = await browserContext.newPage();
  const warnings = acornWarnings(page);
  return { context: browserContext, page, warnings, api: await open(browserContext, page, prepare) };
}
/** After a reload: Instructions in Edit with the builder open, reading the saved prompt again. */
async function reopen(page: Page) {
  await expect(page.getByRole("tablist", { name: "Instruction views", exact: true })).toBeVisible();
  const edit = editButton(page);
  await expect(edit).toBeEnabled();
  await edit.press("Enter");
  await expect(box(page)).toBeVisible();await showBuilder(page);
}
/** The body of the one prompt save sent since `since`. */
async function savedBody(api: Api, since: number) { await expectCalls(api, putConfig, 1, since);return callsTo(api, putConfig, since)[0].body; }
async function save(page: Page, api: Api, since: number, editAgain = true) {
  await saveAll(page).click();
  const body = await savedBody(api, since);
  // Save changes ends Edit (P15, config.agents.edit.save-done); Edit again, with the builder open, to go on.
  await expectSavedAndRead(page);if (editAgain) await reopen(page);
  return body as { prompt_block_ids: string[]; block_mutations?: Record<string, unknown>[]; expected_revision: number; expected_catalog_revision: string };
}
async function openDetails(scope: Locator, name: string) { await viewDetails(scope, name).click();await expect(panel(scope.page()).getByRole("heading", { name, exact: true })).toBeVisible(); }
/** Opens the new-block form and waits for it. */
async function openForm(page: Page) { await createBlock(page).click();await expect(form(page)).toBeVisible();await expect(idField(page)).toBeVisible(); }
/** Every request sent since `since`, as "METHOD path". */
const requests = (api: Api, since: number) => api.calls.slice(since).map(call => `${call.method} ${call.path}`);
/** The form is gone, nothing was staged and nothing was sent. */
async function expectNothingStaged(page: Page, api: Api, since: number) {
  await expect(form(page)).toHaveCount(0);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await expectOrder(order(page), standardOrder);
  await expect(choices(page)).toHaveCount(7);
  await expect(saveAll(page)).toBeDisabled();
  expectNoWrites(api, since);
}
/** Leaves a form that has input: Cancel, then Discard block. */
async function discardForm(page: Page) { await clickSettledClose(cancelForm(page));await discardBlock(page).click();await expect(form(page)).toHaveCount(0); }
/** A complete `create` mutation as the form stages it. */
const created = (id: string, body: string, overrides: Record<string, unknown> = {}) => ({ action: "create", block_id: id, block_type: "static", body, description: "", message: "system", mode: "cached", scope: "conversation", tags: [], ...overrides });

// ---- P11.A · Open the form; ID, description, text and the available values -----------------------

test("sdk/config.agents.prompt.block-create.open", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  // A fresh form: blank ID, description and text, and Fixed text with nothing else to choose.
  await expect(idField(page)).toHaveValue("");await expect(descriptionField(page)).toHaveValue("");await expect(textField(page)).toHaveValue("");
  await expect(idField(page)).toBeFocused();
  await expect(blockType(page, "Fixed text")).toBeChecked();await expect(blockType(page, "Dynamic template")).not.toBeChecked();
  await expect(appliesTo(page)).toHaveCount(0);await expect(advanced(page)).toHaveCount(0);await expect(values(page)).toHaveCount(0);
  await expect(form(page).getByText(copy.formNote, { exact: true })).toBeVisible();
  await expect(form(page).getByText(copy.idHelp, { exact: true })).toBeVisible();
  // No error is shown before Add to prompt is pressed.
  await expect(form(page).locator("[aria-invalid='true']")).toHaveCount(0);
  // The defaults behind Fixed text are system, cached and conversation: Dynamic shows them.
  await blockType(page, "Dynamic template").check();
  await expect(scopeChoice(page, "Conversation context")).toBeChecked();
  await advancedSummary(page).click();
  await expect(placement(page, "System context")).toBeChecked();await expect(resolution(page, "Cached")).toBeChecked();
  // Opening reads nothing, writes nothing and changes no draft.
  expect(requests(api, since)).toEqual([]);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  // Each opening is a new form: what an earlier one held, added or discarded, is not there.
  await blockType(page, "Fixed text").check();
  await idField(page).fill("first_block");await descriptionField(page).fill("First");await textField(page).fill("First text.");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await openForm(page);
  await expect(idField(page)).toHaveValue("");await expect(descriptionField(page)).toHaveValue("");await expect(textField(page)).toHaveValue("");
  await expect(blockType(page, "Fixed text")).toBeChecked();
  await blockType(page, "Dynamic template").check();await scopeChoice(page, "Every user turn").check();await idField(page).fill("second_block");
  await discardForm(page);
  await openForm(page);
  await expect(idField(page)).toHaveValue("");await expect(blockType(page, "Fixed text")).toBeChecked();await expect(appliesTo(page)).toHaveCount(0);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-id", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await textField(page).fill("Summarise the order.");
  // The field keeps what is typed, as typed: nothing is rewritten into a valid ID.
  for (const typed of ["Order Summary", "1st_order", "_order", "order-summary", "ordér"]) {
    await idField(page).fill(typed);
    await expect(idField(page)).toHaveValue(typed);
    await addToPrompt(page).click();
    // Add to prompt needs a lowercase letter first, then lowercase letters, digits or underscores.
    await expect(form(page).getByText(copy.idFormat, { exact: true }), typed).toBeVisible();
    await expect(idField(page)).toHaveAttribute("aria-invalid", "true");
    await expect(idField(page)).toBeFocused();
    await expect(idField(page)).toHaveValue(typed);
  }
  // Once marked, the field is judged as it is typed in: a valid ID clears the message.
  await idField(page).fill("order_summary_2");
  await expect(form(page).getByText(copy.idFormat, { exact: true })).toHaveCount(0);
  await expect(idField(page)).not.toHaveAttribute("aria-invalid", "true");
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await addToPrompt(page).click();
  await expect(form(page)).toHaveCount(0);
  // The ID is the block's ID on the wire; the page names the block in words.
  await expect(choice(page, "Order Summary 2")).toBeChecked();
  await expect(builder(page)).not.toContainText("order_summary_2");
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body.prompt_block_ids).toEqual(["instructions", "order_summary_2", "tone", "account_context"]);
  expect(body.block_mutations).toEqual([created("order_summary_2", "Summarise the order.")]);
  expect(savedBlock(api, "order_summary_2")?.body).toBe("Summarise the order.");
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);await expect(choice(reloaded, "Order Summary 2")).toBeChecked();return names(lane(reloaded, "Role and policies")); });
  expect(saved).toEqual(["Agent instructions", "Order Summary 2"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-description", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("refund_policy");await textField(page).fill("Refunds are issued within 14 days.");
  // The description changes on its own: the ID, the text and the type stay as they were.
  await descriptionField(page).fill("  Refund rules for support  ");
  await expect(descriptionField(page)).toHaveValue("  Refund rules for support  ");
  await expect(idField(page)).toHaveValue("refund_policy");await expect(textField(page)).toHaveValue("Refunds are issued within 14 days.");
  await expect(blockType(page, "Fixed text")).toBeChecked();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  // Staged trimmed: the library shows it as the block's summary.
  await expect(library(page).getByText("Refund rules for support", { exact: true })).toBeVisible();
  // A description is optional, and one of only spaces is none.
  await openForm(page);
  await idField(page).fill("returns_window");await textField(page).fill("Returns are accepted for 30 days.");await descriptionField(page).fill("   ");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await expect(choice(page, "Returns Window")).toBeChecked();
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([
    created("refund_policy", "Refunds are issued within 14 days.", { description: "Refund rules for support" }),
    created("returns_window", "Returns are accepted for 30 days.", { description: "" }),
  ]);
  expect(savedBlock(api, "refund_policy")?.description).toBe("Refund rules for support");
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);await expect(choice(reloaded, "Refund Policy")).toBeChecked();return library(reloaded).getByText("Refund rules for support", { exact: true }).count(); });
  expect(saved).toBe(1);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-body", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("closing_note");
  // Whitespace only: nothing is staged, the required-text message shows, and the field keeps what was typed.
  for (const type of ["Fixed text", "Dynamic template"] as const) {
    await blockType(page, type).check();
    await textField(page).fill("  \n\t  ");
    await addToPrompt(page).click();
    await expect(form(page).getByText(copy.textRequired, { exact: true }), type).toBeVisible();
    await expect(textField(page)).toHaveAttribute("aria-invalid", "true");
    await expect(textField(page)).toBeFocused();
    await expect(textField(page)).toHaveValue("  \n\t  ");
  }
  await expect(status(page, "No unsaved changes")).toBeVisible();
  // The text is kept through a change of type, and the message goes once there is text.
  const body = "  Thank {{ user_name }} by name.\n\nThen close.  ";
  await textField(page).fill(body);
  await expect(form(page).getByText(copy.textRequired, { exact: true })).toHaveCount(0);
  await blockType(page, "Fixed text").check();await expect(textField(page)).toHaveValue(body);
  await blockType(page, "Dynamic template").check();await expect(textField(page)).toHaveValue(body);
  // Longer than a block may be: refused in the form, with the limit.
  await textField(page).fill("x".repeat(64_001));
  await addToPrompt(page).click();
  await expect(form(page).getByText(copy.textTooLong, { exact: true })).toBeVisible();
  await expect(form(page)).toBeVisible();
  await textField(page).fill(body);
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  expectNoWrites(api, since);
  // The text is staged exactly as written, line breaks and outer spaces included.
  const sent = await save(page, api, since);
  expect(sent.block_mutations).toEqual([created("closing_note", body, { block_type: "dynamic" })]);
  expect(savedBlock(api, "closing_note")?.body).toBe(body);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);await openDetails(library(reloaded), "Closing Note");return editor(reloaded).inputValue(); });
  expect(saved).toBe(body);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-inputs", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  // The values come from the block list the builder already read: two here, one of them not one of Core's own.
  const inputs: WireTemplateInput[] = [
    { name: "plan_name", placeholder: "{{ plan_name }}", description: "The customer’s current plan.", availability: "contextual", sensitive: false },
    { name: "agent_name", placeholder: "{{ agent_name }}", description: "Canonical runtime name of the selected agent.", availability: "always", sensitive: false },
  ];
  const api = await open(browserContext, page, seed(inputs));
  await openForm(page);
  // Fixed text has no values to offer and its own hint.
  await expect(values(page)).toHaveCount(0);
  await expect(form(page).getByText(copy.fixedHint, { exact: true })).toBeVisible();
  const since = mark(api);
  await blockType(page, "Dynamic template").check();
  // Each value's placeholder and what it is, and a hint that uses the first of them.
  await expect(values(page).getByRole("listitem")).toHaveText(["{{ plan_name }}The customer’s current plan.", "{{ agent_name }}Canonical runtime name of the selected agent."]);
  await expect(form(page).getByText(copy.dynamicHint("{{ plan_name }}"), { exact: true })).toBeVisible();
  await expect(form(page).getByText(copy.fixedHint, { exact: true })).toHaveCount(0);
  await expect(textField(page)).toHaveAccessibleDescription(new RegExp(copy.dynamicHint("{{ plan_name }}").replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  // Choosing the type fetches no value and keeps nothing: no request, no draft change, an empty text field.
  expect(requests(api, since)).toEqual([]);
  await expect(textField(page)).toHaveValue("");
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await blockType(page, "Fixed text").check();
  await expect(values(page)).toHaveCount(0);
  expect(requests(api, since)).toEqual([]);
  expect(warnings).toEqual([]);
  // Core's own list.
  const core = await another(browser, seed());
  await openForm(core.page);await blockType(core.page, "Dynamic template").check();
  await expect(values(core.page).getByRole("listitem")).toHaveCount(coreTemplateInputs.length);
  for (const input of coreTemplateInputs) await expect(values(core.page).getByText(input.placeholder, { exact: true })).toBeVisible();
  expect(core.warnings).toEqual([]);
  await core.context.close();
  // No values returned: no list, and a hint that does not point at one.
  const none = await another(browser, seed([]));
  await openForm(none.page);await blockType(none.page, "Dynamic template").check();
  await expect(values(none.page)).toHaveCount(0);
  await expect(form(none.page).getByText(copy.dynamicHintNoValues, { exact: true })).toBeVisible();
  await expect(appliesTo(none.page)).toBeVisible();
  expectNoWrites(none.api);
  expect(none.warnings).toEqual([]);
  await none.context.close();
});

// ---- P11.B · Type, scope, placement and resolution -----------------------------------------------

test("sdk/config.agents.prompt.block-type", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("shipping_note");await textField(page).fill("Ship within two days.");
  // Dynamic shows the values and the scope; Fixed text shows neither.
  await blockType(page, "Dynamic template").check();
  await expect(values(page)).toBeVisible();await expect(appliesTo(page)).toBeVisible();
  await expect(scopeChoice(page, "Conversation context")).toBeChecked();
  // Away from the defaults: every user turn. Then Fixed text, which resets them.
  await scopeChoice(page, "Every user turn").check();
  await blockType(page, "Fixed text").check();
  await expect(values(page)).toHaveCount(0);await expect(appliesTo(page)).toHaveCount(0);await expect(advanced(page)).toHaveCount(0);
  // Dynamic again starts from system, cached, conversation.
  await blockType(page, "Dynamic template").check();
  await expect(scopeChoice(page, "Conversation context")).toBeChecked();
  await advancedSummary(page).click();
  await expect(placement(page, "System context")).toBeChecked();await expect(resolution(page, "Cached")).toBeChecked();
  // The same after the advanced choices were changed.
  await placement(page, "User-turn context").check();await resolution(page, "Real time").check();
  await blockType(page, "Fixed text").check();await blockType(page, "Dynamic template").check();
  await advancedSummary(page).click();
  await expect(placement(page, "System context")).toBeChecked();await expect(resolution(page, "Cached")).toBeChecked();
  // The ID and the text are untouched by any of it, and nothing is staged before Add.
  await expect(idField(page)).toHaveValue("shipping_note");await expect(textField(page)).toHaveValue("Ship within two days.");
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(requests(api, since)).toEqual([]);
  // Fixed text is staged as system, cached, conversation, whatever was chosen before.
  await scopeChoice(page, "Every user turn").check();
  await blockType(page, "Fixed text").check();
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([created("shipping_note", "Ship within two days.")]);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return names(lane(reloaded, "Role and policies")); });
  expect(saved).toEqual(["Agent instructions", "Shipping Note"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-scope", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("turn_note");await textField(page).fill("Greet {{ user_name }}.");
  await blockType(page, "Dynamic template").check();
  // Conversation context: system and cached, with the advanced controls on offer.
  await expect(scopeChoice(page, "Conversation context")).toBeChecked();
  await expect(advancedSummary(page)).toBeVisible();
  await advancedSummary(page).click();
  await expect(placement(page, "System context")).toBeChecked();await expect(resolution(page, "Cached")).toBeChecked();
  await placement(page, "User-turn context").check();await resolution(page, "Real time").check();
  // Every user turn: placement and resolution follow from it, so their controls are gone.
  await scopeChoice(page, "Every user turn").check();
  await expect(advanced(page)).toHaveCount(0);await expect(placementGroup(page)).toHaveCount(0);await expect(resolutionGroup(page)).toHaveCount(0);
  // Back to Conversation context: system and cached again, not what was chosen before.
  await scopeChoice(page, "Conversation context").check();
  await advancedSummary(page).click();
  await expect(placement(page, "System context")).toBeChecked();await expect(resolution(page, "Cached")).toBeChecked();
  // No switch touches the ID or the text, and nothing is staged until Add.
  await expect(idField(page)).toHaveValue("turn_note");await expect(textField(page)).toHaveValue("Greet {{ user_name }}.");
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(requests(api, since)).toEqual([]);
  // Every user turn is staged as user, real time, turn …
  await scopeChoice(page, "Every user turn").check();
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // … and Conversation context as system, cached, conversation.
  await openForm(page);
  await idField(page).fill("conversation_note");await textField(page).fill("The agent is {{ agent_name }}.");
  await blockType(page, "Dynamic template").check();
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  // Each is listed where it applies.
  await expectOrder(lane(page, "User-turn context"), ["Current date", "Turn Note"]);
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Safety rules", "Conversation Note"]);
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body.prompt_block_ids).toEqual(["instructions", "tone", "account_context", "conversation_note", "turn_note"]);
  expect(body.block_mutations).toEqual([
    created("turn_note", "Greet {{ user_name }}.", { block_type: "dynamic", message: "user", mode: "real_time", scope: "turn" }),
    created("conversation_note", "The agent is {{ agent_name }}.", { block_type: "dynamic", message: "system", mode: "cached", scope: "conversation" }),
  ]);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return [await names(lane(reloaded, "Conversation context")), await names(lane(reloaded, "User-turn context"))]; });
  expect(saved).toEqual([["Tone", "Account context", "Safety rules", "Conversation Note"], ["Current date", "Turn Note"]]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.dynamic-options", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("plan_note");await textField(page).fill("Mention the plan.");
  await blockType(page, "Dynamic template").check();
  // Conversation context is the default, with Placement and Resolution under Advanced execution settings.
  await expect(scopeChoice(page, "Conversation context")).toBeChecked();await expect(scopeChoice(page, "Every user turn")).not.toBeChecked();
  await expect(advanced(page)).not.toHaveAttribute("open", /.*/);
  await expect(placementGroup(page)).toBeHidden();
  await advancedSummary(page).click();
  await expect(placement(page, "System context")).toBeChecked();await expect(placement(page, "User-turn context")).not.toBeChecked();
  await expect(resolution(page, "Cached")).toBeChecked();await expect(resolution(page, "Real time")).not.toBeChecked();
  // Every user turn: user and real time, with nothing left to choose.
  await scopeChoice(page, "Every user turn").check();
  await expect(advanced(page)).toHaveCount(0);
  // Fixed text restores system, cached and conversation: that is what Add stages.
  await blockType(page, "Fixed text").check();
  await expect(appliesTo(page)).toHaveCount(0);
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions", "Plan Note"]);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([created("plan_note", "Mention the plan.", { block_type: "static", message: "system", mode: "cached", scope: "conversation" })]);
  const block = savedBlock(api, "plan_note")!;
  expect([block.block_type, block.message, block.mode, block.scope]).toEqual(["static", "system", "cached", "conversation"]);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return names(lane(reloaded, "Role and policies")); });
  expect(saved).toEqual(["Agent instructions", "Plan Note"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-advanced.open", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("account_note");await textField(page).fill("Account for {{ user_name }}.");
  await blockType(page, "Dynamic template").check();
  // Closed to begin with: Placement and Resolution are not shown.
  await expect(advanced(page)).not.toHaveAttribute("open", /.*/);
  await expect(placementGroup(page)).toBeHidden();await expect(resolutionGroup(page)).toBeHidden();
  // Opened by pointer, closed and opened again by keyboard.
  await advancedSummary(page).click();
  await expect(placementGroup(page)).toBeVisible();await expect(resolutionGroup(page)).toBeVisible();
  await placement(page, "User-turn context").check();await resolution(page, "Real time").check();
  await advancedSummary(page).focus();await page.keyboard.press("Enter");
  await expect(placementGroup(page)).toBeHidden();await expect(resolutionGroup(page)).toBeHidden();
  await page.keyboard.press("Enter");
  // Showing and hiding changed neither value.
  await expect(placement(page, "User-turn context")).toBeChecked();await expect(resolution(page, "Real time")).toBeChecked();
  await expect(idField(page)).toHaveValue("account_note");
  await expect(status(page, "No unsaved changes")).toBeVisible();
  // Hidden again, the values are still the block's: Add stages them.
  await advancedSummary(page).click();
  await expect(placementGroup(page)).toBeHidden();
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([created("account_note", "Account for {{ user_name }}.", { block_type: "dynamic", message: "user", mode: "real_time", scope: "conversation" })]);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return names(lane(reloaded, "User-turn context")); });
  expect(saved).toEqual(["Current date", "Account Note"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-placement", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("user_side_note");await textField(page).fill("Sent with the user’s message.");
  await blockType(page, "Dynamic template").check();
  await advancedSummary(page).click();
  // Placement changes on its own: Resolution stays Cached, and the scope stays Conversation context.
  await placement(page, "User-turn context").check();
  await expect(placement(page, "System context")).not.toBeChecked();
  await expect(resolution(page, "Cached")).toBeChecked();
  await expect(scopeChoice(page, "Conversation context")).toBeChecked();
  // And back.
  await placement(page, "System context").check();
  await expect(resolution(page, "Cached")).toBeChecked();
  await placement(page, "User-turn context").check();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expect(requests(api, since)).toEqual([]);
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  // Placed with the user's message, the block is listed under User-turn context.
  await expectOrder(lane(page, "User-turn context"), ["Current date", "User Side Note"]);
  // Every user turn derives its placement: there is none to choose, and it is the user's message.
  await openForm(page);
  await idField(page).fill("every_turn_note");await textField(page).fill("Sent every turn.");
  await blockType(page, "Dynamic template").check();await scopeChoice(page, "Every user turn").check();
  await expect(placementGroup(page)).toHaveCount(0);
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([
    created("user_side_note", "Sent with the user’s message.", { block_type: "dynamic", message: "user", mode: "cached", scope: "conversation" }),
    created("every_turn_note", "Sent every turn.", { block_type: "dynamic", message: "user", mode: "real_time", scope: "turn" }),
  ]);
  const block = savedBlock(api, "user_side_note")!;
  expect([block.message, block.mode, block.scope]).toEqual(["user", "cached", "conversation"]);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return names(lane(reloaded, "User-turn context")); });
  // Both are in one slot, where the selection's own order is the prompt order.
  expect(saved).toEqual(["Current date", "User Side Note", "Every Turn Note"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-mode", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("live_status");await textField(page).fill("Status for {{ tenant_name }}.");
  await blockType(page, "Dynamic template").check();
  await advancedSummary(page).click();
  // Resolution changes on its own: Placement stays System context.
  await resolution(page, "Real time").check();
  await expect(resolution(page, "Cached")).not.toBeChecked();
  await expect(placement(page, "System context")).toBeChecked();
  await resolution(page, "Cached").check();await resolution(page, "Real time").check();
  // It is only the form's value until Add, and only the draft's until the page is saved.
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  expect(savedBlock(api, "live_status")).toBeUndefined();
  // Every user turn has one resolution, real time: there is nothing to choose.
  await openForm(page);
  await idField(page).fill("turn_status");await textField(page).fill("Status this turn.");
  await blockType(page, "Dynamic template").check();await scopeChoice(page, "Every user turn").check();
  await expect(resolutionGroup(page)).toHaveCount(0);
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([
    created("live_status", "Status for {{ tenant_name }}.", { block_type: "dynamic", message: "system", mode: "real_time", scope: "conversation" }),
    created("turn_status", "Status this turn.", { block_type: "dynamic", message: "user", mode: "real_time", scope: "turn" }),
  ]);
  expect(savedBlock(api, "live_status")?.mode).toBe("real_time");
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return names(lane(reloaded, "Conversation context")); });
  expect(saved).toEqual(["Tone", "Account context", "Safety rules", "Live Status"]);
  expect(warnings).toEqual([]);
});

// ---- P11.C · Add to prompt: refusals, and a staged block -----------------------------------------

test("sdk/config.agents.prompt.invalid-id", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // A block staged in this draft counts as taken too.
  await openForm(page);
  await idField(page).fill("staged_note");await textField(page).fill("Staged.");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  const since = mark(api);
  await openForm(page);
  await textField(page).fill("Valid text.");
  const cases: [string, string, string][] = [
    ["blank", "", copy.idBlank],
    ["only spaces", "   ", copy.idFormat],
    ["an upper-case letter", "Refund_policy", copy.idFormat],
    ["a digit first", "9lives", copy.idFormat],
    ["an underscore first", "_private", copy.idFormat],
    ["a hyphen", "refund-policy", copy.idFormat],
    ["a space inside", "refund policy", copy.idFormat],
    ["a trailing space", "refund_policy ", copy.idFormat],
    ["an included block’s ID", "tone", copy.idTaken],
    ["a block that is not included", "glossary", copy.idTaken],
    ["a required block", "safety_rules", copy.idTaken],
    ["the instruction text’s ID", "instructions", copy.idTaken],
    ["a block staged in this draft", "staged_note", copy.idTaken],
  ];
  for (const [name, typed, message] of cases) {
    await idField(page).fill(typed);
    await addToPrompt(page).click();
    // The block stays in the form, with what is wrong and the rule beside the field.
    await expect(form(page), name).toBeVisible();
    await expect(form(page).getByText(message, { exact: true }), name).toBeVisible();
    await expect(form(page).getByText(copy.idHelp, { exact: true }), name).toBeVisible();
    await expect(idField(page), name).toHaveAttribute("aria-invalid", "true");
    await expect(idField(page), name).toHaveAccessibleDescription(new RegExp(message.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
    await expect(idField(page), name).toBeFocused();
    await expect(idField(page), name).toHaveValue(typed);
    await expect(textField(page), name).toHaveValue("Valid text.");
    // Only one message at a time, and none about the text, which is valid.
    await expect(form(page).locator("[aria-invalid='true']"), name).toHaveCount(1);
  }
  // Both fields wrong: both are marked, and the first takes focus.
  await idField(page).fill("Bad ID");await textField(page).fill("");
  await addToPrompt(page).click();
  await expect(form(page).locator("[aria-invalid='true']")).toHaveCount(2);
  await expect(idField(page)).toBeFocused();
  // Nothing was staged by any of it: only the block added before is in the draft.
  await discardForm(page);
  await expect(choices(page)).toHaveCount(8);
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([created("staged_note", "Staged.")]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.blank-body", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("empty_block");
  for (const [name, typed] of [["empty", ""], ["spaces", "    "], ["line breaks and tabs", "\n\n\t\n"]] as const) {
    for (const type of ["Fixed text", "Dynamic template"] as const) {
      await blockType(page, type).check();
      await textField(page).fill(typed);
      await addToPrompt(page).click();
      // The form asks for the text and the block is not added.
      await expect(form(page), `${name}, ${type}`).toBeVisible();
      await expect(form(page).getByText(copy.textRequired, { exact: true }), `${name}, ${type}`).toBeVisible();
      await expect(textField(page), `${name}, ${type}`).toHaveAttribute("aria-invalid", "true");
      await expect(textField(page), `${name}, ${type}`).toHaveAccessibleDescription(new RegExp(copy.textRequired.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
      await expect(textField(page), `${name}, ${type}`).toBeFocused();
      await expect(idField(page), `${name}, ${type}`).toHaveValue("empty_block");
      await expect(idField(page), `${name}, ${type}`).not.toHaveAttribute("aria-invalid", "true");
      await expect(status(page, "No unsaved changes"), `${name}, ${type}`).toBeVisible();
    }
  }
  await discardForm(page);
  await expectNothingStaged(page, api, since);
  await expect(choice(page, "Empty Block")).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.create-fixed", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("refund_policy");await descriptionField(page).fill("Refund rules");await textField(page).fill("Refunds are issued within 14 days.");
  await addToPrompt(page).click();
  // The form closes, and the block is in the draft: included, in the lane fixed text belongs to.
  await expect(form(page)).toHaveCount(0);
  await expect(createBlock(page)).toBeFocused();
  await expect(builder(page).getByRole("status").filter({ hasText: copy.added("Refund Policy") })).toBeVisible();
  await expect(choice(page, "Refund Policy")).toBeChecked();
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions", "Refund Policy"]);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // Nothing is stored yet.
  expectNoWrites(api, since);
  expect(savedBlock(api, "refund_policy")).toBeUndefined();
  // Its details say so, and its text can still be changed before it is saved.
  await openDetails(library(page), "Refund Policy");
  await expect(panel(page).getByText(copy.newBlock, { exact: true })).toBeVisible();
  await expect(panel(page)).toContainText("Fixed text");
  await expect(editor(page)).toHaveValue("Refunds are issued within 14 days.");
  await editor(page).fill("Refunds are issued within 30 days.");
  await closePanel(page).click();
  // It is in the draft's own preview.
  await view(page, "Preview").click();
  await expect(draftPreview(page)).toContainText("Refunds are issued within 30 days.");
  await view(page, "Build").click();
  expectNoWrites(api, since);
  // The page's Save stores it: one request with the block and its place.
  const body = await save(page, api, since, false);
  expect(body).toEqual({
    prompt_block_ids: ["instructions", "refund_policy", "tone", "account_context"],
    block_mutations: [created("refund_policy", "Refunds are issued within 30 days.", { description: "Refund rules" })],
    expected_revision: 7, expected_catalog_revision: catalogRevision,
  });
  await expectCalls(api, getConfig, { atLeast: 1 }, since);await expectCalls(api, getBlocks, { atLeast: 1 }, since);
  await expect(page.getByRole("main").getByText("Changes saved.", { exact: true })).toBeVisible();await reopen(page);
  expect(savedBlock(api, "refund_policy")?.body).toBe("Refunds are issued within 30 days.");
  expect(promptOf(api).config.prompt_block_ids).toEqual(["instructions", "refund_policy", "tone", "account_context"]);
  // Saved, it is an ordinary block: the next save does not create it again.
  await expect(saveAll(page)).toBeDisabled();
  await choice(page, "Glossary").check();
  const next = mark(api);
  const second = await save(page, api, next);
  expect(second.block_mutations).toBeUndefined();
  expect(second.prompt_block_ids).toEqual(["instructions", "refund_policy", "tone", "account_context", "glossary"]);
  const saved = await reloadAndReadBack(page, api, async reloaded => {
    await reopen(reloaded);await expect(choice(reloaded, "Refund Policy")).toBeChecked();
    await openDetails(library(reloaded), "Refund Policy");
    return [await names(lane(reloaded, "Role and policies")), await editor(reloaded).inputValue()];
  });
  expect(saved).toEqual([["Agent instructions", "Refund Policy"], "Refunds are issued within 30 days."]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.create-dynamic", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("order_summary");await textField(page).fill("The customer is {{ user_name }}.");
  await blockType(page, "Dynamic template").check();
  // The values a template can use are listed. Choosing the type or a scope asks AgentFlow for nothing.
  for (const input of coreTemplateInputs) await expect(values(page).getByText(input.placeholder, { exact: true })).toBeVisible();
  await scopeChoice(page, "Every user turn").check();await scopeChoice(page, "Conversation context").check();
  expect(requests(api, since)).toEqual([]);
  // Conversation context.
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await expect(choice(page, "Order Summary")).toBeChecked();
  await expectOrder(lane(page, "Conversation context"), ["Tone", "Account context", "Safety rules", "Order Summary"]);
  // Every user turn.
  await openForm(page);
  await idField(page).fill("turn_greeting");await textField(page).fill("It is {{ client_timezone }} time.");
  await blockType(page, "Dynamic template").check();await scopeChoice(page, "Every user turn").check();
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await expectOrder(lane(page, "User-turn context"), ["Current date", "Turn Greeting"]);
  await openDetails(library(page), "Turn Greeting");
  await expect(panel(page)).toContainText("Dynamic");await expect(panel(page)).toContainText("User-turn context");
  // The draft shows the template as written: no value was fetched for it.
  await expect(editor(page)).toHaveValue("It is {{ client_timezone }} time.");
  await closePanel(page).click();
  expect(requests(api, since)).toEqual([]);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // A value AgentFlow does not offer is refused in the form, by name.
  await openForm(page);
  await idField(page).fill("bad_template");await textField(page).fill("Plan: {{ plan_name }}.");
  await blockType(page, "Dynamic template").check();
  await addToPrompt(page).click();
  await expect(form(page).getByText("{{ plan_name }} isn’t an available value. Use one of the values listed below.", { exact: true })).toBeVisible();
  await expect(textField(page)).toBeFocused();
  await discardForm(page);
  const body = await save(page, api, since);
  expect(body).toEqual({
    prompt_block_ids: ["instructions", "tone", "account_context", "order_summary", "turn_greeting"],
    block_mutations: [
      created("order_summary", "The customer is {{ user_name }}.", { block_type: "dynamic", message: "system", mode: "cached", scope: "conversation" }),
      created("turn_greeting", "It is {{ client_timezone }} time.", { block_type: "dynamic", message: "user", mode: "real_time", scope: "turn" }),
    ],
    expected_revision: 7, expected_catalog_revision: catalogRevision,
  });
  const turn = savedBlock(api, "turn_greeting")!;
  expect([turn.block_type, turn.message, turn.mode, turn.scope, turn.body]).toEqual(["dynamic", "user", "real_time", "turn", "It is {{ client_timezone }} time."]);
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);return [await names(lane(reloaded, "Conversation context")), await names(lane(reloaded, "User-turn context"))]; });
  expect(saved).toEqual([["Tone", "Account context", "Safety rules", "Order Summary"], ["Current date", "Turn Greeting"]]);
  expect(warnings).toEqual([]);
});

// ---- P11.D · Cancel: clean, keep editing, discard ------------------------------------------------

test("sdk/config.agents.prompt.block-create.cancel-clean", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  // Untouched: Cancel closes at once, with no question.
  await openForm(page);
  await clickSettledClose(cancelForm(page));
  await expect(form(page)).toHaveCount(0);await expect(discardDialog(page)).toHaveCount(0);
  await expect(createBlock(page)).toBeFocused();
  await expectNothingStaged(page, api, since);
  // Escape is the same request.
  await openForm(page);
  await page.keyboard.press("Escape");
  await expect(form(page)).toHaveCount(0);await expect(discardDialog(page)).toHaveCount(0);
  await expect(createBlock(page)).toBeFocused();
  // Changed and changed back, the form has nothing to lose.
  await openForm(page);
  await idField(page).fill("draft_id");await idField(page).fill("");
  await blockType(page, "Dynamic template").check();await scopeChoice(page, "Every user turn").check();await blockType(page, "Fixed text").check();
  await clickSettledClose(cancelForm(page));
  await expect(form(page)).toHaveCount(0);await expect(discardDialog(page)).toHaveCount(0);
  // A refused Add leaves an empty form empty.
  await openForm(page);
  await addToPrompt(page).click();
  await expect(form(page).getByText(copy.idBlank, { exact: true })).toBeVisible();
  await clickSettledClose(cancelForm(page));
  await expect(form(page)).toHaveCount(0);await expect(discardDialog(page)).toHaveCount(0);
  await expectNothingStaged(page, api, since);
  expect(requests(api, since)).toEqual([]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.cancel-block", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  // Any one change is something to lose: the ID, the description, the text, the type or a choice under it.
  const changes: [string, (page: Page) => Promise<void>][] = [
    ["the ID", async at => { await idField(at).fill("x"); }],
    ["the description", async at => { await descriptionField(at).fill("Summary"); }],
    ["the text", async at => { await textField(at).fill("Some text."); }],
    ["the type", async at => { await blockType(at, "Dynamic template").check(); }],
  ];
  for (const [name, change] of changes) {
    await openForm(page);
    await change(page);
    await clickSettledClose(cancelForm(page));
    // Discard new block? Keep editing or Discard block.
    await expect(discardDialog(page), name).toBeVisible();
    await expect(discardDialog(page), name).toContainText(copy.discardMessage);
    await expect(keepEditing(page), name).toBeVisible();await expect(discardBlock(page), name).toBeVisible();
    await discardBlock(page).click();
    await expect(discardDialog(page), name).toHaveCount(0);await expect(form(page), name).toHaveCount(0);
  }
  // Keep editing keeps the input; Discard block closes the form without adding the block.
  await openForm(page);
  await idField(page).fill("kept_block");await textField(page).fill("Kept text.");
  await clickSettledClose(cancelForm(page));
  await keepEditing(page).click();
  await expect(discardDialog(page)).toHaveCount(0);
  await expect(form(page)).toBeVisible();
  await expect(idField(page)).toHaveValue("kept_block");await expect(textField(page)).toHaveValue("Kept text.");
  // Escape asks the same question.
  await page.keyboard.press("Escape");
  await expect(discardDialog(page)).toBeVisible();
  // The form is still there behind the question (which makes it inert, so it is read with hidden elements included).
  await expect(page.getByRole("dialog", { name: "New prompt block", exact: true, includeHidden: true })).toHaveCount(1);
  await expect(page.locator("#p11-block-id")).toHaveValue("kept_block");
  await discardBlock(page).click();
  await expect(form(page)).toHaveCount(0);
  await expect(createBlock(page)).toBeFocused();
  await expect(choice(page, "Kept Block")).toHaveCount(0);
  await expectNothingStaged(page, api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-create.keep", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("kept_block");await descriptionField(page).fill("  Kept summary ");await textField(page).fill("Kept {{ user_name }}.\nSecond line.");
  await blockType(page, "Dynamic template").check();
  await advancedSummary(page).click();
  await placement(page, "User-turn context").check();await resolution(page, "Real time").check();
  await clickSettledClose(cancelForm(page));
  await expect(discardDialog(page)).toBeVisible();
  await expect(keepEditing(page)).toBeFocused();
  // Escape in the question is Keep editing: it never discards.
  await page.keyboard.press("Escape");
  await expect(discardDialog(page)).toHaveCount(0);await expect(form(page)).toBeVisible();
  await expect(cancelForm(page)).toBeFocused();
  await clickSettledClose(cancelForm(page));
  await keepEditing(page).click();
  // Only the question is gone. Every input is as it was, and focus is back in the form.
  await expect(discardDialog(page)).toHaveCount(0);
  await expect(form(page)).toBeVisible();
  await expect(idField(page)).toHaveValue("kept_block");await expect(descriptionField(page)).toHaveValue("  Kept summary ");await expect(textField(page)).toHaveValue("Kept {{ user_name }}.\nSecond line.");
  await expect(blockType(page, "Dynamic template")).toBeChecked();await expect(scopeChoice(page, "Conversation context")).toBeChecked();
  await expect(advanced(page)).toHaveAttribute("open", /.*/);
  await expect(placement(page, "User-turn context")).toBeChecked();await expect(resolution(page, "Real time")).toBeChecked();
  await expect(cancelForm(page)).toBeFocused();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  // What was kept is what Add stages.
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([created("kept_block", "Kept {{ user_name }}.\nSecond line.", { description: "Kept summary", block_type: "dynamic", message: "user", mode: "real_time", scope: "conversation" })]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.prompt.block-create.discard", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  // The draft already has a change of its own: discarding the form must leave it alone.
  await choice(page, "Glossary").check();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("gone_block");await descriptionField(page).fill("Gone");await textField(page).fill("Gone text.");
  await blockType(page, "Dynamic template").check();await scopeChoice(page, "Every user turn").check();
  await clickSettledClose(cancelForm(page));
  await discardBlock(page).click();
  // The form is closed and nothing of it reached the draft: no block, no selection.
  await expect(discardDialog(page)).toHaveCount(0);await expect(form(page)).toHaveCount(0);
  await expect(createBlock(page)).toBeFocused();
  await expect(choice(page, "Gone Block")).toHaveCount(0);
  await expect(choices(page)).toHaveCount(7);
  await expectOrder(order(page), ["Agent instructions", "Tone", "Account context", "Safety rules", "Glossary", "Current date"]);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  // The form was cleared, not kept for next time.
  await openForm(page);
  await expect(idField(page)).toHaveValue("");await expect(descriptionField(page)).toHaveValue("");await expect(textField(page)).toHaveValue("");
  await expect(blockType(page, "Fixed text")).toBeChecked();await expect(appliesTo(page)).toHaveCount(0);
  await expect(form(page).locator("[aria-invalid='true']")).toHaveCount(0);
  await clickSettledClose(cancelForm(page));await expect(form(page)).toHaveCount(0);
  // The save carries the draft's own change and no block.
  const body = await save(page, api, since);
  expect(body).toEqual({ prompt_block_ids: ["instructions", "tone", "account_context", "glossary"], expected_revision: 7, expected_catalog_revision: catalogRevision });
  expect(savedBlock(api, "gone_block")).toBeUndefined();
  expect(warnings).toEqual([]);
});

// ---- P11.E · Edit the text of an included block --------------------------------------------------

test("sdk/config.agents.prompt.edit", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  // Only an included block whose catalogue entry permits editing offers its text for editing.
  await openDetails(library(page), "Escalation steps");
  await expect(editor(page)).toHaveCount(0);await expect(source(page, "Escalation steps")).toHaveText(text.escalation);
  await openDetails(order(page), "Safety rules");
  await expect(panel(page).getByRole("textbox")).toHaveCount(0);await expect(source(page, "Safety rules")).toHaveText(text.safety);
  await openDetails(order(page), "Agent instructions");
  await expect(panel(page).getByRole("textbox")).toHaveCount(0);
  await openDetails(library(page), "Tone");
  // The text is the field: it is not also shown as read-only source.
  await expect(editor(page)).toHaveValue(text.tone);
  await expect(source(page, "Tone")).toHaveCount(0);
  await expect(panel(page).getByText(copy.editorHelp, { exact: true })).toBeVisible();
  // Opening the details changed nothing and moved no focus into the field.
  await expect(editor(page)).not.toBeFocused();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  // Typing changes the draft, and keeps focus where it is.
  await editor(page).click();await page.keyboard.press("End");await page.keyboard.type(" Use plain words.");
  await expect(editor(page)).toHaveValue(`${text.tone} Use plain words.`);
  await expect(editor(page)).toBeFocused();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  // Back at the saved text there is nothing to save.
  await editor(page).fill(text.tone);
  await expect(status(page, "No unsaved changes")).toBeVisible();await expect(saveAll(page)).toBeDisabled();
  const toneText = "Be direct.\nUse plain words.";
  await editor(page).fill(toneText);
  // The draft keeps it: through closing the Panel, hiding the builder and coming back.
  await closePanel(page).click();
  await backButton(page).click();await showBuilder(page);
  await openDetails(library(page), "Tone");
  await expect(editor(page)).toHaveValue(toneText);
  // The draft's own preview has the new text.
  await view(page, "Preview").click();
  await expect(draftPreview(page)).toContainText("Be direct.");await expect(draftPreview(page)).not.toContainText(text.tone);
  await view(page, "Build").click();
  // A second block, one this agent owns: its revision goes with the change.
  await openDetails(library(page), "Account context");
  await editor(page).fill("The account is on the Team plan.");
  // Emptied, a block cannot be saved: the field says so, and Save changes writes nothing in any section.
  await editor(page).fill("   ");
  await expect(panel(page).getByText(copy.textRequired, { exact: true })).toBeVisible();
  await expect(editor(page)).toHaveAttribute("aria-invalid", "true");
  await saveAll(page).click();
  await expect(alerts(page).filter({ hasText: "Account context has no prompt text. Add text in Prompt Builder, or remove the block." })).toBeVisible();
  await expect(alerts(page).filter({ hasText: "Nothing was saved." })).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  expect(savedBlock(api, "tone")?.body).toBe(text.tone);
  await openDetails(library(page), "Account context");
  await editor(page).fill("The account is on the Team plan.");
  await expect(panel(page).getByText(copy.textRequired, { exact: true })).toHaveCount(0);
  // Save changes sends both edits with the prompt: the selection is unchanged, each text is an update.
  const next = mark(api);
  const body = await save(page, api, next, false);
  expect(body).toEqual({
    prompt_block_ids: savedIds,
    block_mutations: [
      { action: "update", block_id: "tone", body: toneText },
      { action: "update", block_id: "account_context", expected_revision: 3, body: "The account is on the Team plan." },
    ],
    expected_revision: 7, expected_catalog_revision: catalogRevision,
  });
  await expect(page.getByRole("main").getByText("Changes saved.", { exact: true })).toBeVisible();await reopen(page);await openDetails(library(page), "Account context");
  expect(savedBlock(api, "tone")?.body).toBe(toneText);
  expect(savedBlock(api, "account_context")?.body).toBe("The account is on the Team plan.");
  expect(savedBlock(api, "account_context")?.revision).toBe(4);
  // The saved text is the new baseline: the field shows it, and a further edit carries the new revision.
  await expect(editor(page)).toHaveValue("The account is on the Team plan.");
  await expect(saveAll(page)).toBeDisabled();
  await editor(page).fill("The account is on the Enterprise plan.");
  const third = mark(api);
  const again = await save(page, api, third);
  expect(again.block_mutations).toEqual([{ action: "update", block_id: "account_context", expected_revision: 4, body: "The account is on the Enterprise plan." }]);
  expect(again.expected_revision).toBe(8);
  // Leaving a block out changes the selection only: the text typed for it is kept, shown as its source, and saved with the prompt.
  await openDetails(library(page), "Tone");
  await editor(page).fill("Kept while left out.");
  await choice(page, "Tone").uncheck();
  await expect(editor(page)).toHaveCount(0);
  await expect(source(page, "Tone")).toHaveText("Kept while left out.");
  const fourth = mark(api), catalogBefore = promptOf(api).config.catalog_revision;
  const without = await save(page, api, fourth);
  // Tone was a shared block until this agent's first edit above; Core then gave the agent its own copy at revision 1, and a second edit must carry that revision.
  expect(without).toEqual({ prompt_block_ids: ["instructions", "account_context"], block_mutations: [{ action: "update", block_id: "tone", expected_revision: 1, body: "Kept while left out." }], expected_revision: 9, expected_catalog_revision: catalogBefore });
  expect([savedBlock(api, "tone")?.ownership, savedBlock(api, "tone")?.owner_agent_id, savedBlock(api, "tone")?.revision]).toEqual(["agent", specialistId, 2]);
  expect(savedBlock(api, "tone")?.body).toBe("Kept while left out.");
  const saved = await reloadAndReadBack(page, api, async reloaded => { await reopen(reloaded);await openDetails(library(reloaded), "Account context");return editor(reloaded).inputValue(); });
  expect(saved).toBe("The account is on the Enterprise plan.");
  expect(warnings).toEqual([]);
});

// ---- The two rows P10 left open: Generate previews staged block changes ----------------------------

test("p11/config.agents.prompt.preview: Generate previews staged block changes without saving them", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const agentName = promptOf(api).config.agent_name;
  // A staged text edit. The page's own preview has it first; Refresh asks AgentFlow for the draft.
  await openDetails(library(page), "Tone");
  await editor(page).fill("Be direct.");
  await closePanel(page).click();
  await view(page, "Preview").click();
  await expect(draftPreview(page)).toContainText("Be direct.");
  let since = mark(api);
  await expect(refresh(page)).toBeEnabled();
  await refresh(page).click();
  // One request: the draft's blocks and its pending changes, to the preview that applies them.
  await expectCalls(api, fullPreview, 1, since);
  expect(callsTo(api, fullPreview, since)[0].body).toEqual({ prompt_config: { prompt_block_ids: savedIds, block_mutations: [{ action: "update", block_id: "tone", body: "Be direct." }] } });
  expect(callsTo(api, postPreview, since)).toHaveLength(1);
  // AgentFlow's preview has the unsaved text, and what only AgentFlow can render: the block filled in when the agent runs.
  await expect(serverPreview(page)).toHaveText([savedText, "Be direct.", text.account, text.safety, renderedRuntime("Current date")].join("\n\n"));
  await expect(draftPreview(page)).toHaveCount(0);
  // Nothing was saved.
  expectNoWrites(api, since);
  expect(savedBlock(api, "tone")?.body).toBe(text.tone);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // A new block, a removed block and a new order with it. A template's value is rendered by AgentFlow.
  await view(page, "Build").click();
  await openForm(page);
  await idField(page).fill("agent_intro");await textField(page).fill("You are {{ agent_name }}.");
  await blockType(page, "Dynamic template").check();
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await choice(page, "Account context").uncheck();
  await view(page, "Preview").click();
  since = mark(api);
  await refresh(page).click();
  await expectCalls(api, fullPreview, 1, since);
  expect(callsTo(api, fullPreview, since)[0].body).toEqual({ prompt_config: {
    prompt_block_ids: ["instructions", "tone", "agent_intro"],
    block_mutations: [{ action: "update", block_id: "tone", body: "Be direct." }, created("agent_intro", "You are {{ agent_name }}.", { block_type: "dynamic" })],
  } });
  await expect(serverPreview(page)).toHaveText([savedText, "Be direct.", text.safety, `You are ${agentName}.`, renderedRuntime("Current date")].join("\n\n"));
  await expect(serverPreview(page)).not.toContainText(text.account);
  expectNoWrites(api);
  expect(savedBlock(api, "agent_intro")).toBeUndefined();
  expect(promptOf(api).config.prompt_block_ids).toEqual(savedIds);
  // A draft AgentFlow would refuse is not sent: the view says which block, and Refresh waits.
  await view(page, "Build").click();
  await openDetails(library(page), "Tone");
  await editor(page).fill(" ");
  await closePanel(page).click();
  await view(page, "Preview").click();
  await expect(refresh(page)).toBeDisabled();
  await expect(builder(page).getByText("Tone has no prompt text. Add text in Build to preview.", { exact: true })).toBeVisible();
  await view(page, "Build").click();
  await openDetails(library(page), "Tone");
  await editor(page).fill("Be direct.");
  await closePanel(page).click();
  // Saved, nothing is pending: Refresh asks for the saved selection as before.
  since = mark(api);
  await save(page, api, since);
  await view(page, "Preview").click();
  const after = mark(api);
  await refresh(page).click();
  await expectCalls(api, postPreview, 1, after);
  expect(callsTo(api, postPreview, after)[0].body.prompt_config).toEqual({ prompt_block_ids: ["instructions", "tone", "agent_intro"] });
  expect(callsTo(api, fullPreview, after).filter(call => call.body.prompt_config)).toHaveLength(1);
  expect(warnings).toEqual([]);
});

test("p11/config.agents.prompt.preview.stale: a staged block change marks the returned preview out of date", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await view(page, "Preview").click();
  await refresh(page).click();
  await expect(serverPreview(page)).toContainText(text.tone);
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  // A block's text changes after the preview came back: it is still shown, and labelled as out of date.
  await view(page, "Build").click();
  await openDetails(library(page), "Tone");
  await editor(page).fill("Be direct.");
  await closePanel(page).click();
  await view(page, "Preview").click();
  await expect(builder(page).getByText(copy.stale, { exact: true })).toBeVisible();
  await expect(serverPreview(page)).toContainText(text.tone);await expect(serverPreview(page)).not.toContainText("Be direct.");
  // The text typed back to what was previewed is not out of date.
  await view(page, "Build").click();
  await openDetails(library(page), "Tone");
  await editor(page).fill(text.tone);
  await view(page, "Preview").click();
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  await view(page, "Build").click();
  await editor(page).fill("Be direct.");
  await closePanel(page).click();
  await view(page, "Preview").click();
  await expect(builder(page).getByText(copy.stale, { exact: true })).toBeVisible();
  // Refresh replaces it and the label goes.
  let since = mark(api);
  await refresh(page).click();
  await expectCalls(api, fullPreview, 1, since);
  await expect(serverPreview(page)).toContainText("Be direct.");await expect(serverPreview(page)).not.toContainText(text.tone);
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  // A further edit of the same block, and a new block, each make it out of date again.
  await view(page, "Build").click();
  await openDetails(library(page), "Tone");
  await editor(page).fill("Be direct and brief.");
  await closePanel(page).click();
  await view(page, "Preview").click();
  await expect(builder(page).getByText(copy.stale, { exact: true })).toBeVisible();
  await expect(serverPreview(page)).not.toContainText("and brief");
  since = mark(api);
  await refresh(page).click();
  await expectCalls(api, fullPreview, 1, since);
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  await view(page, "Build").click();
  await openForm(page);
  await idField(page).fill("late_block");await textField(page).fill("Added after the preview.");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await view(page, "Preview").click();
  await expect(builder(page).getByText(copy.stale, { exact: true })).toBeVisible();
  await expect(serverPreview(page)).not.toContainText("Added after the preview.");
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

// ---- Beyond the registry rows ------------------------------------------------------------------

test("p11/a staged block and a staged text edit are draft changes: Cancel discards both, and nothing is written", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await openForm(page);
  await idField(page).fill("draft_only");await textField(page).fill("Never saved.");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await openDetails(library(page), "Tone");
  await editor(page).fill("Never saved either.");
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // The page's Cancel is the only discard there is: it drops the block and the text.
  await builder(page).getByRole("button", { name: "Discard agent changes", exact: true }).click();
  await expectAgentReadState(page);
  await expect(page.getByRole("main").getByText("Changes discarded.", { exact: true })).toBeVisible();
  expectNoWrites(api, since);
  expect(savedBlock(api, "draft_only")).toBeUndefined();expect(savedBlock(api, "tone")?.body).toBe(text.tone);
  // A new Edit starts from the saved prompt.
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();await showBuilder(page);
  await expect(choice(page, "Draft Only")).toHaveCount(0);await expect(choices(page)).toHaveCount(7);
  await openDetails(library(page), "Tone");
  await expect(editor(page)).toHaveValue(text.tone);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("p11/a save whose confirming read failed is not sent twice, and one that was not applied is sent once more", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const unconfirmed = "Couldn’t confirm the save. Your changes are still available; save again to check what was saved.";
  // Accepted, but the read that confirms it fails. The text has outer whitespace and a line break: the
  // next Save reads the prompt, finds exactly that text and a new block saved, and sends nothing.
  const api = await open(browserContext, page);
  const edited = "  Be direct.\nUse plain words.  ";
  await openDetails(library(page), "Tone");
  await editor(page).fill(edited);
  await openForm(page);
  await idField(page).fill("retry_block");await textField(page).fill("  Created once.\n");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  api.failAfter({ write: putConfig, read: getConfig });
  let since = mark(api);
  await saveAll(page).click();
  await expect(alerts(page).first()).toContainText(unconfirmed);
  await expectCalls(api, putConfig, 1, since);
  expect(savedBlock(api, "tone")?.body).toBe(edited);
  await saveAll(page).click();
  await expectSavedAndRead(page);
  await expect(alerts(page)).toHaveCount(0);
  expect(callsTo(api, putConfig, since)).toHaveLength(1);
  // Written once: the shared block's first edit by this agent is the agent's own copy, at revision 1 (a second write would have made it 2, or been refused).
  expect([savedBlock(api, "tone")?.ownership, savedBlock(api, "tone")?.revision]).toEqual(["agent", 1]);
  expect(promptOf(api).blocks.filter(block => block.id === "retry_block")).toHaveLength(1);
  await reopen(page);await openDetails(library(page), "Tone");await expect(editor(page)).toHaveValue(edited);
  expect(warnings).toEqual([]);
  // No answer, and nothing was applied: the next Save reads, finds the saved text unchanged, and sends the edit once more.
  const second = await another(browser);
  await openDetails(library(second.page), "Account context");
  await editor(second.page).fill("The account is on the Team plan.");
  second.api.failNth(putConfig, 1, 503);
  since = mark(second.api);
  await saveAll(second.page).click();
  await expect(alerts(second.page).first()).toContainText(unconfirmed);
  await expect(status(second.page, "Unsaved changes")).toBeVisible();
  await expect(editor(second.page)).toHaveValue("The account is on the Team plan.");
  await saveAll(second.page).click();
  await expectSavedAndRead(second.page);
  const sent = callsTo(second.api, putConfig, since);
  expect(sent).toHaveLength(2);
  expect(sent[1].body.block_mutations).toEqual([{ action: "update", block_id: "account_context", expected_revision: 3, body: "The account is on the Team plan." }]);
  expect(savedBlock(second.api, "account_context")?.revision).toBe(4);
  expect(second.warnings).toEqual([]);
  await second.context.close();
});

test("p11/Add to prompt is one request however it is pressed: twice at once, or with Enter in a field", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  // Two presses at once stage one block.
  await openForm(page);
  await idField(page).fill("pressed_twice");await textField(page).fill("Once.");
  await addToPrompt(page).dblclick();
  await expect(form(page)).toHaveCount(0);
  await expect(library(page).getByRole("checkbox", { name: "Pressed Twice", exact: true })).toHaveCount(1);
  // Enter in a one-line field is Add to prompt; in the text it is a line break.
  await openForm(page);
  await textField(page).fill("First line.");await textField(page).press("End");await textField(page).press("Enter");await page.keyboard.type("Second line.");
  await expect(form(page)).toBeVisible();
  await idField(page).fill("by_keyboard");await idField(page).press("Enter");
  await expect(form(page)).toHaveCount(0);
  await expect(createBlock(page)).toBeFocused();
  await expect(choice(page, "By Keyboard")).toBeChecked();
  // Enter with something to fix keeps the form, as the button does.
  await openForm(page);
  await idField(page).fill("by_keyboard");await idField(page).press("Enter");
  await expect(form(page).getByText(copy.idTaken, { exact: true })).toBeVisible();
  await discardForm(page);
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([created("pressed_twice", "Once."), created("by_keyboard", "First line.\nSecond line.")]);
  expect(warnings).toEqual([]);
});

test("p11/while AgentFlow previews a draft with staged changes the draft cannot change, so the answer is never for an older draft", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await openDetails(library(page), "Tone");
  await editor(page).fill("Be direct.");
  await view(page, "Preview").click();
  const held = api.hold(fullPreview);
  const since = mark(api);
  await refresh(page).click();
  await held.held;
  // Pending: the text field, Create block and the library wait, and a second Refresh sends nothing.
  await expect(editor(page)).toBeDisabled();
  await view(page, "Build").click();
  await expect(createBlock(page)).toBeDisabled();
  await expect(choice(page, "Glossary")).toBeDisabled();
  await view(page, "Preview").click();
  await refresh(page).click({ force: true });
  expect(callsTo(api, fullPreview, since)).toHaveLength(1);
  held.release();
  // The answer is for the draft on screen: shown, and not called out of date.
  await expect(serverPreview(page)).toContainText("Be direct.");
  await expect(builder(page).getByText(copy.stale, { exact: true })).toHaveCount(0);
  await expect(editor(page)).toBeEnabled();
  // A change after it came back is what makes it out of date.
  await editor(page).fill("Be brief.");
  await expect(builder(page).getByText(copy.stale, { exact: true })).toBeVisible();
  await expect(serverPreview(page)).not.toContainText("Be brief.");
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

// ---- Review round 1 ------------------------------------------------------------------------------

test("p11/leaving a block out never drops what was typed for it: by its checkbox, by Deselect all, or from its details", async ({ page, context: browserContext }) => {
  // Rows config.agents.prompt.remove ("the blocks themselves stay in the library"), library-uncheck (no
  // confirmation) and save ("staged create/update mutations are submitted"): one behaviour for all three paths.
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  const deselectAll = library(page).getByRole("button", { name: "Deselect all optional blocks", exact: true });
  await openForm(page);
  await idField(page).fill("refund_policy");await descriptionField(page).fill("When refunds are allowed");await textField(page).fill("A long policy text, typed carefully.");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await openDetails(library(page), "Tone");
  await editor(page).fill("Edited tone text.");
  // 1. The library checkbox: no question (the row), and the new block is still in the library, unticked, with everything typed.
  await choice(page, "Refund Policy").uncheck();
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  await expect(choice(page, "Refund Policy")).not.toBeChecked();
  await expect(library(page).getByText("When refunds are allowed", { exact: true })).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions"]);
  await openDetails(library(page), "Refund Policy");
  await expect(source(page, "Refund Policy")).toHaveText("A long policy text, typed carefully.");
  await expect(panel(page).getByText(copy.newBlockLeftOut, { exact: true })).toBeVisible();
  // Ticked again it is as it was, text field and all.
  await choice(page, "Refund Policy").check();
  await expect(editor(page)).toHaveValue("A long policy text, typed carefully.");
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions", "Refund Policy"]);
  // 2. Deselect all optional blocks: the same for the new block and for the edited one.
  await deselectAll.click();
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  await expect(choice(page, "Refund Policy")).not.toBeChecked();await expect(choice(page, "Tone")).not.toBeChecked();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await openDetails(library(page), "Tone");
  await expect(source(page, "Tone")).toHaveText("Edited tone text.");
  await choice(page, "Tone").check();
  await expect(editor(page)).toHaveValue("Edited tone text.");
  // 3. Remove from prompt in the details asks first (P10's rule); confirmed, the text is kept all the same.
  await panel(page).getByRole("button", { name: "Remove from prompt", exact: true }).click();
  await page.getByRole("alertdialog", { name: "Remove Tone?", exact: true }).getByRole("button", { name: "Remove block", exact: true }).click();
  await expect(choice(page, "Tone")).not.toBeChecked();
  await expect(source(page, "Tone")).toHaveText("Edited tone text.");
  await choice(page, "Refund Policy").check();
  await openDetails(library(page), "Refund Policy");
  await panel(page).getByRole("button", { name: "Remove from prompt", exact: true }).click();
  await page.getByRole("alertdialog", { name: "Remove Refund Policy?", exact: true }).getByRole("button", { name: "Remove block", exact: true }).click();
  await expect(choice(page, "Refund Policy")).not.toBeChecked();
  await expect(source(page, "Refund Policy")).toHaveText("A long policy text, typed carefully.");
  expectNoWrites(api, since);
  // Save submits what is staged, for blocks that are left out too: the new block joins the library, and the edit is saved.
  const body = await save(page, api, since);
  expect(body).toEqual({
    prompt_block_ids: ["instructions"],
    block_mutations: [created("refund_policy", "A long policy text, typed carefully.", { description: "When refunds are allowed" }), { action: "update", block_id: "tone", body: "Edited tone text." }],
    expected_revision: 7, expected_catalog_revision: catalogRevision,
  });
  expect(savedBlock(api, "refund_policy")?.body).toBe("A long policy text, typed carefully.");expect(savedBlock(api, "tone")?.body).toBe("Edited tone text.");
  const saved = await reloadAndReadBack(page, api, async reloaded => {
    await reopen(reloaded);await expect(choice(reloaded, "Refund Policy")).not.toBeChecked();
    await openDetails(library(reloaded), "Refund Policy");
    return source(reloaded, "Refund Policy").textContent();
  });
  expect(saved).toBe("A long policy text, typed carefully.");
  expect(warnings).toEqual([]);
});

test("p11/a template with anything but plain values is refused in the form, in the text field and by the save check, as Core refuses it", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const syntax = "A template can use only plain values, such as {{ user_name }}.";
  const api = await open(browserContext, page, seed(undefined, ["instructions", "tone", "account_context", "recent_orders"]));
  const since = mark(api);
  // The form: a filter, attribute access, a tag, unclosed braces. Fixed text is not a template.
  await openForm(page);
  await idField(page).fill("shout");await blockType(page, "Dynamic template").check();
  for (const body of ["Hi {{ user_name | upper }}", "Hi {{ user.name }}", "{% if user_name %}Hi{% endif %}", "Hi {{ user_name"]) {
    await textField(page).fill(body);
    await addToPrompt(page).click();
    await expect(form(page).getByText(syntax, { exact: true }), body).toBeVisible();
    await expect(textField(page), body).toHaveAttribute("aria-invalid", "true");
  }
  await textField(page).fill("{# greeting #}Hi {{ user_name }}");
  await expect(form(page).getByText(syntax, { exact: true })).toHaveCount(0);
  await discardForm(page);
  // The text field of a saved template: said as it is typed, and Save changes writes nothing.
  await openDetails(library(page), "Recent orders");
  await editor(page).fill("Hi {{ user_name | upper }}");
  await expect(panel(page).getByText(syntax, { exact: true })).toBeVisible();
  await saveAll(page).click();
  await expect(alerts(page).filter({ hasText: `Recent orders can’t be saved: ${syntax}` })).toBeVisible();
  expectNoWrites(api, since);
  expect(savedBlock(api, "recent_orders")?.body).toBe(text.orders);
  // (That the synthetic Core answers such a template 400 is checked in tests/agents-p11-prompt-block.test.ts.)
  expect(savedBlock(api, "recent_orders")?.body).toBe(text.orders);
  expect(warnings).toEqual([]);
});

test("p11/a form with input is asked about before the page is left, and is gone when its agent or section is", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  const leave = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  await openForm(page);
  await idField(page).fill("half_typed");await textField(page).fill("Not added yet.");
  // Browser Back: the form is modal, so this is the one way out of the page. The leave dialog asks, and Keep editing stays.
  await page.goBack();
  await expect(leave).toBeVisible();
  await expect(leave).toContainText("the new prompt block");
  await leave.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(leave).toHaveCount(0);
  await expect(page).toHaveURL(/\/instructions(\?|$)/);
  await expect(form(page)).toBeVisible();
  await expect(idField(page)).toHaveValue("half_typed");await expect(textField(page)).toHaveValue("Not added yet.");
  // Discard leaves: the form is closed and cleared, and nothing of it reached the draft or the wire.
  await page.goBack();
  await expect(leave).toBeVisible();
  await leave.getByRole("button", { name: /^Discard/ }).click();
  await expect(page).toHaveURL(/\/config(\?|$)/);
  await expect(form(page)).toHaveCount(0);
  expectNoWrites(api, since);
  // Discard ended the Edit. In a new one there is no form, and a new one is fresh.
  const toInstructions = () => page.getByRole("navigation", { name: "Agent sections", exact: true }).locator('a[href$="/instructions"], a[href*="/instructions?"]').click();
  await toInstructions();
  await enterAgentEdit(page);await expect(box(page)).toBeVisible();await showBuilder(page);
  await expect(form(page)).toHaveCount(0);
  await expect(choice(page, "Half Typed")).toHaveCount(0);
  await openForm(page);
  await expect(idField(page)).toHaveValue("");await expect(textField(page)).toHaveValue("");
  await clickSettledClose(cancelForm(page));
  // An untouched open form does not hold a navigation: it closes with the page it belongs to.
  await openForm(page);
  await page.goBack();
  await expect(page).toHaveURL(/\/config(\?|$)/);
  await expect(leave).toHaveCount(0);
  await expect(form(page)).toHaveCount(0);
  await toInstructions();
  // Nothing was unsaved, so the Edit and the builder are as they were, without the form.
  await expect(createBlock(page)).toBeVisible();
  await expect(form(page)).toHaveCount(0);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("p11/a draft that is full says so: the 26th block, the 26th staged change, and a text edit that cannot be staged", async ({ page, context: browserContext }) => {
  test.setTimeout(120_000);
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  const add = async (id: string) => { await openForm(page);await idField(page).fill(id);await textField(page).fill("Text.");await addToPrompt(page).click(); };
  // Three blocks are selected: 22 more fill the prompt.
  for (let index = 1; index <= 22; index++) { await add(`extra_${String(index).padStart(2, "0")}`);await expect(form(page)).toHaveCount(0); }
  await expect(choices(page)).toHaveCount(29);
  // The 26th block: the form stays, with the reason and what to do, and nothing is added.
  await add("one_too_many");
  await expect(form(page)).toBeVisible();
  await expect(form(page).getByRole("alert")).toHaveText("A prompt can include up to 25 blocks. Remove one to add another.");
  await expect(form(page).getByRole("alert")).toBeInViewport();
  await expect(idField(page)).toHaveValue("one_too_many");
  await discardForm(page);
  await expect(choices(page)).toHaveCount(29);
  // Room in the prompt again (blocks left out keep what is staged for them), up to 25 staged changes.
  for (const name of ["Extra 01", "Extra 02", "Extra 03", "Extra 04"]) await choice(page, name).uncheck();
  for (const id of ["more_1", "more_2", "more_3"]) { await add(id);await expect(form(page)).toHaveCount(0); }
  // The 26th staged change: a new block is refused in the form …
  await add("change_26");
  await expect(form(page).getByRole("alert")).toHaveText("One save can add or change up to 25 blocks. Save, then continue.");
  await discardForm(page);
  // … and an edit of a saved block's text is not taken: the field keeps the saved text and says why.
  await openDetails(library(page), "Tone");
  await editor(page).pressSequentially("X");
  await expect(editor(page)).toHaveValue(text.tone);
  await expect(panel(page).getByRole("status").filter({ hasText: "One save can add or change up to 25 blocks. Save, then continue." })).toBeVisible();
  // A block that is already staged can still be edited.
  await openDetails(library(page), "More 1");
  await editor(page).fill("Edited.");
  await expect(editor(page)).toHaveValue("Edited.");
  expectNoWrites(api, since);
  // Saved, there is room again.
  const body = await save(page, api, since);
  expect(body.block_mutations).toHaveLength(25);expect(body.prompt_block_ids).toHaveLength(24);
  await openDetails(library(page), "Tone");
  await editor(page).fill("Be direct.");
  await expect(editor(page)).toHaveValue("Be direct.");
  await expect(panel(page).getByRole("status").filter({ hasText: "One save can add" })).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("p11/at 390px the form, its errors and both actions fit the screen, and the text field is reachable", { tag: '@responsive-only' }, async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  await page.setViewportSize({ width: 390, height: 844 });
  const since = mark(api);
  await createBlock(page).scrollIntoViewIfNeeded();
  await openForm(page);
  const fits = async (target: Locator, name: string) => {
    await expect(async () => {
      const box = (await target.boundingBox())!;
      expect(box.x, name).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width, name).toBeLessThanOrEqual(390);
    }).toPass({ timeout: 5_000 });
  };
  // The form fills the screen; its fields and both actions are inside it, with no sideways scroll.
  for (const [name, target] of [["Block ID", idField(page)], ["Description", descriptionField(page)], ["Prompt text", textField(page)], ["Cancel", cancelForm(page)], ["Add to prompt", addToPrompt(page)]] as const) await fits(target, name);
  await expect(cancelForm(page)).toBeInViewport();await expect(addToPrompt(page)).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
  // A refusal: the field that needs fixing is in view with its message.
  await textField(page).fill("Text.");
  await addToPrompt(page).click();
  await expect(idField(page)).toBeFocused();await expect(idField(page)).toBeInViewport();
  await expect(form(page).getByText(copy.idBlank, { exact: true })).toBeInViewport();
  // A dynamic template: each value's description is under its placeholder, inside the form; the advanced settings come into view when opened.
  await idField(page).fill("phone_block");await blockType(page, "Dynamic template").check();
  const first = values(page).getByRole("listitem").first();
  await fits(first, "first value");
  const [placeholder, description] = [await first.locator("span").first().boundingBox(), await first.locator("span").nth(1).boundingBox()];
  expect(description!.y).toBeGreaterThan(placeholder!.y);
  await advancedSummary(page).scrollIntoViewIfNeeded();await advancedSummary(page).click();
  await expect(resolution(page, "Real time")).toBeInViewport();
  await fits(resolutionGroup(page), "Resolution");
  // The actions stay in view however far the form is scrolled.
  await expect(addToPrompt(page)).toBeInViewport();
  await addToPrompt(page).click();
  await expect(form(page)).toHaveCount(0);
  await expect(createBlock(page)).toBeFocused();
  await expect(choice(page, "Phone Block")).toBeChecked();
  // The text field in the block's details is within the screen too.
  await viewDetails(library(page), "Phone Block").scrollIntoViewIfNeeded();
  await openDetails(library(page), "Phone Block");
  await editor(page).scrollIntoViewIfNeeded();
  await fits(editor(page), "text field");
  await editor(page).fill("Hi {{ user_name }}.");
  await expect(editor(page)).toHaveValue("Hi {{ user_name }}.");
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

// ---- Review round 2 ------------------------------------------------------------------------------

test("p11/text Core accepts is never refused here, and a template only Core can judge gets Core's reason beside its field", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const syntax = "A template can use only plain values, such as {{ user_name }}.";
  const api = await open(browserContext, page, seed(undefined, ["instructions", "tone", "account_context", "recent_orders"]));
  let since = mark(api);
  // Braces that are not a template value, constants, whitespace control and raw text are all Core's to accept: the form takes them.
  const accepted = 'JSON: {"a": {"b": 1}} · 5 %} off · a #} b · {{ \'text\' }} · {{ 42 }} · {{- user_name -}} · {{ (user_name) }} · {% raw %}{{ x | y }}{% endraw %}';
  await openForm(page);
  await idField(page).fill("literal_braces");await blockType(page, "Dynamic template").check();await textField(page).fill(accepted);
  await addToPrompt(page).click();
  await expect(form(page)).toHaveCount(0);
  const body = await save(page, api, since);
  expect(body.block_mutations).toEqual([created("literal_braces", accepted, { block_type: "dynamic" })]);
  expect(savedBlock(api, "literal_braces")?.body).toBe(accepted);
  // A conditional expression: the page cannot be sure, so it is sent, and Core refuses it. One request, nothing saved.
  await openDetails(library(page), "Recent orders");
  await editor(page).fill("Hi {{ user_name if user_name }}");
  await expect(editor(page)).not.toHaveAttribute("aria-invalid", "true");
  since = mark(api);
  await saveAll(page).click();
  await expectCalls(api, putConfig, 1, since);
  // Core's reason, in plain words: on the page's alert with the block's name, and beside the field.
  await expect(alerts(page).filter({ hasText: `Recent orders can’t be saved: ${syntax}` })).toBeVisible();
  await expect(panel(page).getByText(syntax, { exact: true })).toBeVisible();
  await expect(editor(page)).toHaveAttribute("aria-invalid", "true");
  await expect(editor(page)).toHaveAccessibleDescription(/A template can use only plain values/);
  await expect(builder(page)).not.toContainText("CondExpr");
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expect(savedBlock(api, "recent_orders")?.body).toBe(text.orders);
  // The message is about the text that was sent: it goes when the text changes, and the corrected text saves.
  await editor(page).fill("Hi {{ user_name }}");
  await expect(panel(page).getByText(syntax, { exact: true })).toHaveCount(0);
  await expect(editor(page)).not.toHaveAttribute("aria-invalid", "true");
  since = mark(api);
  await save(page, api, since);
  expect(savedBlock(api, "recent_orders")?.body).toBe("Hi {{ user_name }}");
  expect(warnings).toEqual([]);
});

test("p11/a block that was never saved can be discarded on its own, after a question; a saved block cannot", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  const discard = () => panel(page).getByRole("button", { name: "Discard new block", exact: true });
  const question = (name: string) => page.getByRole("alertdialog", { name: `Discard ${name}?`, exact: true });
  await choice(page, "Glossary").check();
  await openForm(page);
  await idField(page).fill("mistake");await descriptionField(page).fill("Typed by mistake");await textField(page).fill("Not wanted.");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  // A saved block has no such action.
  await openDetails(library(page), "Tone");
  await expect(discard()).toHaveCount(0);
  await openDetails(library(page), "Mistake");
  await discard().click();
  // It asks, and Keep block keeps everything.
  await expect(question("Mistake")).toContainText("This block isn’t saved yet. Its text and description will be discarded.");
  await expect(question("Mistake").getByRole("button", { name: "Keep block", exact: true })).toBeFocused();
  await question("Mistake").getByRole("button", { name: "Keep block", exact: true }).click();
  await expect(question("Mistake")).toHaveCount(0);
  await expect(discard()).toBeFocused();
  await expect(editor(page)).toHaveValue("Not wanted.");
  await expect(choice(page, "Mistake")).toBeChecked();
  // Left out, it is still in the library, and Save changes would still create it: it can be discarded from there too.
  await choice(page, "Mistake").uncheck();
  await expect(choice(page, "Mistake")).not.toBeChecked();
  await expect(editor(page)).toHaveCount(0);
  await expect(discard()).toBeVisible();
  await discard().click();
  await question("Mistake").getByRole("button", { name: "Keep block", exact: true }).click();
  await expect(choice(page, "Mistake")).not.toBeChecked();
  await choice(page, "Mistake").check();
  await discard().click();
  await question("Mistake").getByRole("button", { name: "Discard block", exact: true }).click();
  // Gone from the library and the prompt order; its details close and focus goes to the builder's heading.
  await expect(choice(page, "Mistake")).toHaveCount(0);
  await expect(panel(page)).toHaveCount(0);
  await expect(builder(page).getByRole("heading", { name: "Prompt Builder", exact: true })).toBeFocused();
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions"]);
  // The rest of the draft is untouched, and the save carries no block.
  await expect(choice(page, "Glossary")).toBeChecked();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body).toEqual({ prompt_block_ids: ["instructions", "tone", "account_context", "glossary"], expected_revision: 7, expected_catalog_revision: catalogRevision });
  expect(savedBlock(api, "mistake")).toBeUndefined();
  expect(warnings).toEqual([]);
});

// ---- Fix B: names, what is not saved yet, and the way to a refused text ---------------------------

const goSection = (page: Page, section: "config" | "instructions") => page.getByRole("navigation", { name: "Agent sections", exact: true }).locator(`a[href$="/${section}"], a[href*="/${section}?"]`).click();
/** The library's names, in order. */
const libraryNames = (page: Page) => library(page).locator("li [id*='-name-']").allTextContents();
/** What a library row says is not saved yet about its block. */
const unsaved = (page: Page, name: string) => library(page).locator("li").filter({ has: page.getByRole("checkbox", { name, exact: true }) }).locator("[data-p10-unsaved]");
const createdWarning = (page: Page) => library(page).locator("[data-p10-created]");

test("p11/a block has one name before and after it is saved: Core's, from its ID, and the ID itself is shown only in the Block ID field", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  // The agent's own instructions have one name: the field's, also for their block in the builder.
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions"]);
  await openDetails(order(page), "Agent instructions");
  await expect(panel(page).getByText("These are the agent’s own instructions. Edit or clear them in the Agent instructions field.", { exact: true })).toBeVisible();
  await expect(page.getByRole("main", { includeHidden: true })).not.toContainText(/Instruction text/i);await expect(panel(page)).not.toContainText(/instruction text/i);
  // The group it is listed in has a name of its own, which is not the block's and not its type's.
  await expect(lane(page, "Role and policies").getByRole("heading", { name: "Role and policies", exact: true })).toBeVisible();
  await expect(order(page).getByRole("group", { name: "Agent instructions", exact: true })).toHaveCount(0);
  await expect(panel(page).getByRole("definition").filter({ hasText: "Role and policies" })).toHaveCount(1);
  await expect(panel(page).getByRole("definition").filter({ hasText: "Fixed text" })).toHaveCount(1);
  await closePanel(page).click();
  await expect(panel(page)).toHaveCount(0);
  // A new block is named from its ID as Core names every block; a digit starts a new word, as in Core.
  await openForm(page);
  await idField(page).fill("walk_block2b");await textField(page).fill("Walk the customer through each step.");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await expect(choice(page, "Walk Block2B")).toBeChecked();
  await expect(library(page).getByText(copy.added("Walk Block2B"), { exact: true })).toBeVisible();
  // A copy is named the same way, from the ID it is given, not from its source's name.
  await openDetails(library(page), "Tone");
  await panel(page).getByRole("button", { name: "Duplicate", exact: true }).click();
  await expect(panel(page).getByRole("heading", { name: "Tone Copy", exact: true })).toBeVisible();
  await expect(choice(page, "Tone Copy")).toBeChecked();
  await expect(choice(page, "Tone copy")).toHaveCount(0);
  const orderBefore = await names(order(page)), libraryBefore = await libraryNames(page);
  expect(orderBefore).toEqual(expect.arrayContaining(["Walk Block2B", "Tone Copy"]));
  // No ID is shown anywhere: not in the builder, not in the details.
  for (const id of ["walk_block2b", "tone_copy"]) await expect(builder(page)).not.toContainText(id);
  await save(page, api, since);
  // Core named them by the same rule, and the builder shows what Core returned: nothing changed its name.
  expect([savedBlock(api, "walk_block2b")?.label, savedBlock(api, "tone_copy")?.label]).toEqual(["Walk Block2B", "Tone Copy"]);
  expect(await names(order(page))).toEqual(orderBefore);
  expect(await libraryNames(page)).toEqual(libraryBefore);
  await openDetails(library(page), "Tone Copy");
  for (const id of ["walk_block2b", "tone_copy"]) await expect(builder(page)).not.toContainText(id);
  await expectOrder(lane(page, "Role and policies"), ["Agent instructions", "Walk Block2B"]);
  expect(warnings).toEqual([]);
});

test("p11/the library marks a new block and unsaved text, included or not, and Save says what it created without including", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const since = mark(api);
  await expect(library(page).locator("[data-p10-unsaved]")).toHaveCount(0);
  await expect(createdWarning(page)).toHaveText("");
  // A new block is marked New on its row, and the mark is part of what its checkbox says.
  await openForm(page);
  await idField(page).fill("walk_block");await descriptionField(page).fill("Step by step");await textField(page).fill("Walk the customer through each step.");
  await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await expect(unsaved(page, "Walk Block")).toHaveText("New");
  await expect(choice(page, "Walk Block")).toHaveAccessibleDescription("New Step by step");
  // A saved block whose text was changed is marked Unsaved text; the saved text typed back removes the mark.
  await openDetails(library(page), "Tone");
  await editor(page).fill("Edited tone.");
  await expect(unsaved(page, "Tone")).toHaveText("Edited");
  await expect(choice(page, "Tone")).toHaveAccessibleDescription("Edited How the agent sounds");
  await editor(page).fill(text.tone);
  await expect(unsaved(page, "Tone")).toHaveCount(0);
  await editor(page).fill("Edited tone.");
  // Included, a new block is simply part of the prompt: nothing more to say.
  await expect(createdWarning(page)).toHaveText("");
  // Left out, both keep their marks, and the details say the text shown is not saved yet.
  await choice(page, "Tone").uncheck();
  await expect(unsaved(page, "Tone")).toHaveText("Edited");
  await expect(source(page, "Tone")).toHaveText("Edited tone.");
  await expect(panel(page).getByText("Edited", { exact: true })).toBeVisible();
  await expect(panel(page).getByText("This text has unsaved changes. Save changes keeps them, even though the block is not included.", { exact: true })).toBeVisible();
  await choice(page, "Walk Block").uncheck();
  await expect(unsaved(page, "Walk Block")).toHaveText("New");
  // A new block that is left out is still created by Save changes, for good: said before the Save, where the blocks are listed.
  await expect(createdWarning(page)).toHaveText("Walk Block is new and not included. Save changes will still create it, and a saved block can’t be deleted. To drop it, discard it from its details.");
  await openDetails(library(page), "Walk Block");
  await expect(panel(page).getByText(copy.newBlockLeftOut, { exact: true })).toBeVisible();
  // Nothing else is marked, and an untouched saved block's source carries no note.
  await expect(library(page).locator("[data-p10-unsaved]")).toHaveCount(2);
  await openDetails(library(page), "Escalation steps");
  await expect(panel(page).getByText("Edited", { exact: true })).toHaveCount(0);
  expectNoWrites(api, since);
  // Save changes: the selection without them, and both staged changes all the same.
  await saveAll(page).click();
  const body = await savedBody(api, since);
  expect(body.prompt_block_ids).toEqual(["instructions", "account_context"]);
  expect(body.block_mutations).toEqual([created("walk_block", "Walk the customer through each step.", { description: "Step by step" }), { action: "update", block_id: "tone", body: "Edited tone." }]);
  await expectSavedAndRead(page);
  // The confirmation says what was created besides.
  await expect(page.getByRole("main").getByText("Changes saved. Walk Block was created and is in the block library, not in the prompt.", { exact: true })).toBeVisible();
  expect(savedBlock(api, "walk_block")?.body).toBe("Walk the customer through each step.");
  // Saved, nothing is marked any more.
  await reopen(page);
  await expect(choice(page, "Walk Block")).not.toBeChecked();
  await expect(library(page).locator("[data-p10-unsaved]")).toHaveCount(0);
  await expect(createdWarning(page)).toHaveText("");
  // A Save that creates only what the prompt includes says only that it saved; two left out are both named.
  await choice(page, "Walk Block").check();
  await openDetails(library(page), "Walk Block");
  await panel(page).getByRole("button", { name: "Duplicate", exact: true }).click();
  await expect(choice(page, "Walk Block Copy")).toBeChecked();
  let next = mark(api);
  await saveAll(page).click();await savedBody(api, next);await expectSavedAndRead(page);
  await expect(page.getByRole("main").getByText("Changes saved.", { exact: true })).toBeVisible();
  await reopen(page);
  for (const id of ["first_extra", "second_extra"]) {
    await openForm(page);await idField(page).fill(id);await textField(page).fill("Extra text.");
    await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  }
  await choice(page, "First Extra").uncheck();await choice(page, "Second Extra").uncheck();
  await expect(createdWarning(page)).toHaveText("First Extra and Second Extra are new and not included. Save changes will still create them, and a saved block can’t be deleted. To drop one, discard it from its details.");
  next = mark(api);
  await saveAll(page).click();await savedBody(api, next);await expectSavedAndRead(page);
  await expect(page.getByRole("main").getByText("Changes saved. First Extra and Second Extra were created and are in the block library, not in the prompt.", { exact: true })).toBeVisible();
  expect(warnings).toEqual([]);
});

test("p11/AgentFlow's refusal of a block's text leads to its field, in view and with focus: from the page alert on another section, and at once where the builder is showing", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const syntax = "A template can use only plain values, such as {{ user_name }}.";
  const api = await open(browserContext, page, seed(undefined, ["instructions", "tone", "account_context", "recent_orders"]));
  // A template the page cannot judge, so it is sent and Core refuses it. Its details are closed, and Save is pressed on Config.
  await openDetails(library(page), "Recent orders");
  await editor(page).fill("Hi {{ user_name if user_name }}");
  await closePanel(page).click();await expect(panel(page)).toHaveCount(0);
  await backButton(page).click();
  await goSection(page, "config");
  let since = mark(api);
  await saveAll(page).click();
  await expectCalls(api, putConfig, 1, since);
  const alert = alerts(page).filter({ hasText: `Recent orders can’t be saved: ${syntax}` });
  await expect(alert).toBeVisible();
  // The alert's way there opens Instructions, the builder and the block's details, and puts focus in the field that holds the reason.
  await page.getByRole("main").getByRole("button", { name: "Go to Prompt Builder", exact: true }).click();
  await expect(panel(page).getByRole("heading", { name: "Recent orders", exact: true })).toBeVisible();
  await expect(editor(page)).toBeFocused();
  await expect(editor(page)).toBeInViewport();
  await expect(editor(page)).toHaveAttribute("aria-invalid", "true");
  await expect(editor(page)).toHaveAccessibleDescription(/A template can use only plain values/);
  await expect(panel(page).getByText(syntax, { exact: true })).toBeInViewport();
  // Focus stays there: the Panel's own heading does not take it back.
  await page.waitForTimeout(400);
  await expect(editor(page)).toBeFocused();
  // Pressed where the builder is showing, with the details closed: the same, with no detour.
  await closePanel(page).click();await expect(panel(page)).toHaveCount(0);
  since = mark(api);
  await saveAll(page).click();
  await expectCalls(api, putConfig, 1, since);
  await expect(editor(page)).toBeFocused();
  await expect(editor(page)).toBeInViewport();
  await expect(panel(page).getByText(syntax, { exact: true })).toBeVisible();
  // Refreshing the preview afterwards does not pull focus back to the field.
  await view(page, "Preview").click();
  await expect(draftPreview(page)).toBeVisible();
  await page.waitForTimeout(300);
  await expect(view(page, "Preview")).toHaveAttribute("aria-selected", "true");
  // Corrected, the text saves.
  await view(page, "Build").click();
  await editor(page).fill("Hi {{ user_name }}");
  since = mark(api);
  await save(page, api, since, false);
  expect(savedBlock(api, "recent_orders")?.body).toBe("Hi {{ user_name }}");
  expect(warnings).toEqual([]);
});

// ---- Fix B, review round 1 --------------------------------------------------------------------------

const refusedSyntax = "A template can use only plain values, such as {{ user_name }}.";
const leaveDialog = (page: Page) => page.getByRole("dialog", { name: "Unsaved changes", exact: true });

test("p11/a refused template leads to the block that holds it, not to another block with staged text; left out, its details give the reason", async ({ page, context: browserContext, browser }) => {
  const warnings = acornWarnings(page);
  const ids = ["instructions", "tone", "account_context", "recent_orders"];
  const api = await open(browserContext, page, seed(undefined, ids));
  // A valid edit of another dynamic block, staged first; then the text Core refuses.
  await openDetails(library(page), "Tone");await editor(page).fill("Edited tone for {{ user_name }}.");
  await openDetails(library(page), "Recent orders");await editor(page).fill("Hi {{ user_name if user_name }}");
  await closePanel(page).click();await expect(panel(page)).toHaveCount(0);
  let since = mark(api);
  await saveAll(page).click();
  await expectCalls(api, putConfig, 1, since);
  // The alert names the block at fault, and its field is in view, focused, with the reason. Tone, which the page can vouch for, is not blamed.
  await expect(alerts(page).filter({ hasText: `Recent orders can’t be saved: ${refusedSyntax}` })).toBeVisible();
  await expect(panel(page).getByRole("heading", { name: "Recent orders", exact: true })).toBeVisible();
  await expect(editor(page)).toBeFocused();
  await expect(editor(page)).toHaveValue("Hi {{ user_name if user_name }}");
  await expect(editor(page)).toHaveAccessibleDescription(/A template can use only plain values/);
  await openDetails(library(page), "Tone");
  await expect(editor(page)).not.toHaveAttribute("aria-invalid", "true");
  await expect(panel(page).getByText(refusedSyntax, { exact: true })).toHaveCount(0);
  // Left out, the refused block has no field: after the next refused Save its details open with the reason and the way to the field.
  await choice(page, "Recent orders").uncheck();
  await closePanel(page).click();await expect(panel(page)).toHaveCount(0);
  since = mark(api);
  await saveAll(page).click();
  await expectCalls(api, putConfig, 1, since);
  const heading = panel(page).getByRole("heading", { name: "Recent orders", exact: true });
  await expect(heading).toBeVisible();await expect(heading).toBeFocused();
  await expect(editor(page)).toHaveCount(0);
  await expect(panel(page).locator("[data-p10-refused]")).toHaveText(`AgentFlow didn’t accept this text. ${refusedSyntax} Add the block to the prompt to edit its text.`);
  await expect(source(page, "Recent orders")).toHaveText("Hi {{ user_name if user_name }}");
  // Added again, the reason is on the field, and the Panel's own alert is gone; a changed text ends it.
  await panel(page).getByRole("button", { name: "Add to prompt", exact: true }).click();
  await expect(panel(page).locator("[data-p10-refused]")).toHaveCount(0);
  await expect(editor(page)).toHaveAccessibleDescription(/A template can use only plain values/);
  await editor(page).fill("Hi {{ user_name }}");
  await expect(editor(page)).not.toHaveAttribute("aria-invalid", "true");
  since = mark(api);
  await save(page, api, since, false);
  expect([savedBlock(api, "recent_orders")?.body, savedBlock(api, "tone")?.body]).toEqual(["Hi {{ user_name }}", "Edited tone for {{ user_name }}."]);
  expect(warnings).toEqual([]);

  // Two texts the page cannot judge: Core does not say which, so the alert names both and each field has the reason.
  const second = await another(browser, seed(undefined, ids));
  await openDetails(library(second.page), "Tone");await editor(second.page).fill("{{ (user_name) }}");
  await openDetails(library(second.page), "Recent orders");await editor(second.page).fill("Hi {{ user_name if user_name }}");
  since = mark(second.api);
  await saveAll(second.page).click();
  await expectCalls(second.api, putConfig, 1, since);
  await expect(alerts(second.page).filter({ hasText: `One of Tone and Recent orders can’t be saved: ${refusedSyntax}` })).toBeVisible();
  // The first of them is shown; the other says the same on its own field.
  await expect(panel(second.page).getByRole("heading", { name: "Tone", exact: true })).toBeVisible();
  await expect(editor(second.page)).toBeFocused();
  await expect(editor(second.page)).toHaveAccessibleDescription(/A template can use only plain values/);
  await openDetails(library(second.page), "Recent orders");
  await expect(editor(second.page)).toHaveAccessibleDescription(/A template can use only plain values/);
  expect(second.warnings).toEqual([]);
  await second.context.close();
});

test("p11/a refusal found by the leave dialog's Save is not shown under the dialog: the field comes up when the dialog closes", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(undefined, ["instructions", "tone", "account_context", "recent_orders"]));
  await openDetails(library(page), "Recent orders");await editor(page).fill("Hi {{ user_name if user_name }}");
  await closePanel(page).click();await expect(panel(page)).toHaveCount(0);
  // Leaving the agent asks; its Save is refused by Core.
  await backButton(page).click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(leaveDialog(page)).toBeVisible();
  const since = mark(api);
  await leaveDialog(page).getByRole("button", { name: "Save changes", exact: true }).click();
  await expectCalls(api, putConfig, 1, since);
  await expect(leaveDialog(page)).toBeVisible();
  // Nothing opens behind the dialog and focus is not taken out of it.
  await page.waitForTimeout(500);
  await expect(panel(page)).toHaveCount(0);
  expect(await page.evaluate(() => document.activeElement?.closest("acorn-dialog") !== null)).toBe(true);
  // Keep editing: now the field that holds the refused text comes up.
  await leaveDialog(page).getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(panel(page).getByRole("heading", { name: "Recent orders", exact: true })).toBeVisible();
  await expect(editor(page)).toBeFocused();
  await expect(editor(page)).toHaveAccessibleDescription(/A template can use only plain values/);
  expect(warnings).toEqual([]);
});

test("p11/what a Save created without including is said once, in the Edit it belongs to: by the library after a partial Save, never by a later Edit's confirmation", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const createdNote = "Walk Block was created and is in the block library, not in the prompt.";
  await backButton(page).click();
  await box(page).fill("My draft.");
  await showBuilder(page);
  await openForm(page);await idField(page).fill("walk_block");await textField(page).fill("Walk.");await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await choice(page, "Walk Block").uncheck();
  // The builder's save lands; the instructions then conflict, so the Save stops there and Edit stays open.
  const changed = instructionsChangeWithBuilderSave(api, specialistId, wirePaths.specialist, "Saved by someone else.");
  await saveAll(page).click();
  await expect.poll(() => changed()).toBe(true);api.setBeforeRequest(null);
  expect(savedBlock(api, "walk_block")?.body).toBe("Walk.");
  // No confirmation was shown, so the library says what that Save created; the block is saved now, so it is no longer marked New.
  await expect(page.getByRole("button", { name: "Reload instructions", exact: true })).toBeVisible();
  await showBuilder(page);
  await expect(createdWarning(page)).toHaveText(createdNote);
  await expect(unsaved(page, "Walk Block")).toHaveCount(0);
  await expect(page.getByRole("main").getByText(/Changes saved/)).toHaveCount(0);
  // The Edit ends without a confirmation. A new Edit, an unrelated change, a Save that creates nothing: it does not claim the block.
  await backButton(page).click();
  await page.getByRole("button", { name: "Reload instructions", exact: true }).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).first().click();
  await enterAgentEdit(page);await box(page).fill("Later text.");
  await saveAll(page).click();await expectSavedAndRead(page);
  await expect(page.getByRole("main").getByText(/Changes saved/)).toHaveText("Changes saved.");
  await reopen(page);
  await expect(createdWarning(page)).toHaveText("");
  expect(warnings).toEqual([]);
});

// ---- Fix B, review round 2 --------------------------------------------------------------------------

test("p11/while a refusal stands, the refused block's field takes focus once: typing elsewhere, ticking another block and editing another block's text stay where they are", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page, seed(undefined, ["instructions", "tone", "account_context", "recent_orders"]));
  await openDetails(library(page), "Recent orders");
  await editor(page).fill("Hi {{ user_name if user_name }}");
  const since = mark(api);
  await saveAll(page).click();
  await expectCalls(api, putConfig, 1, since);
  // The refusal brings its field up, once.
  await expect(editor(page)).toBeFocused();
  // Typing in Agent instructions: every character goes there, and focus stays there.
  await backButton(page).click();
  await box(page).click();await box(page).press("ControlOrMeta+a");
  await page.keyboard.type("abc def", { delay: 30 });
  await expect(box(page)).toHaveValue("abc def");await expect(box(page)).toBeFocused();
  await showBuilder(page);
  await openDetails(library(page), "Recent orders");
  await expect(editor(page)).toHaveValue("Hi {{ user_name if user_name }}");
  // The details closed, another block ticked by keyboard: the refused block's details do not come back.
  await closePanel(page).click();await expect(panel(page)).toHaveCount(0);
  await choice(page, "Glossary").focus();await page.keyboard.press("Space");
  await expect(choice(page, "Glossary")).toBeChecked();
  await page.waitForTimeout(500);
  await expect(panel(page)).toHaveCount(0);await expect(choice(page, "Glossary")).toBeFocused();
  // Another block's text edited: its details stay, and the text goes into its field.
  await openDetails(library(page), "Tone");
  await editor(page).click();await editor(page).press("ControlOrMeta+a");
  await page.keyboard.type("XYZ", { delay: 30 });
  await page.waitForTimeout(300);
  await expect(panel(page).getByRole("heading", { name: "Tone", exact: true })).toBeVisible();
  await expect(editor(page)).toHaveValue("XYZ");await expect(editor(page)).toBeFocused();
  // The refused text was not touched by any of it, and its reason is still beside its field.
  await openDetails(library(page), "Recent orders");
  await expect(editor(page)).toHaveValue("Hi {{ user_name if user_name }}");
  await expect(editor(page)).toHaveAttribute("aria-invalid", "true");
  expect(warnings).toEqual([]);
});

test("p11/a section's own Save does not claim what an earlier partial Save created: the library goes on saying it, and the whole Save's confirmation says it once", async ({ page, context: browserContext }) => {
  const warnings = acornWarnings(page);
  const api = await open(browserContext, page);
  const createdNote = "Walk Block was created and is in the block library, not in the prompt.";
  await backButton(page).click();
  await box(page).fill("My draft.");
  await showBuilder(page);
  await openForm(page);await idField(page).fill("walk_block");await textField(page).fill("Walk.");await addToPrompt(page).click();await expect(form(page)).toHaveCount(0);
  await choice(page, "Walk Block").uncheck();
  // The builder's save lands; the instructions then conflict, so the Save stops there and Edit stays open.
  const changed = instructionsChangeWithBuilderSave(api, specialistId, wirePaths.specialist, "Saved by someone else.");
  await saveAll(page).click();
  await expect.poll(() => changed()).toBe(true);api.setBeforeRequest(null);
  await expect(page.getByRole("button", { name: "Reload instructions", exact: true })).toBeVisible();
  await showBuilder(page);
  await expect(createdWarning(page)).toHaveText(createdNote);
  // Config is saved on its own. Its confirmation is about Config only.
  await backButton(page).click();
  await goSection(page, "config");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Saved on its own.");
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByText("Config saved.", { exact: true })).toBeVisible();
  await expect(page.getByRole("main")).not.toContainText("was created");
  // The library still says what the earlier Save created.
  await goSection(page, "instructions");
  await showBuilder(page);
  await expect(createdWarning(page)).toHaveText(createdNote);
  // The whole Save, once it succeeds, says it with its confirmation.
  await backButton(page).click();
  await page.getByRole("button", { name: "Reload instructions", exact: true }).click();
  await expect(box(page)).toHaveValue("Saved by someone else.");
  await box(page).fill("Text after the reload.");
  await saveAll(page).click();await expectSavedAndRead(page);
  await expect(page.getByRole("main").getByText(/Changes saved/)).toHaveText(`Changes saved. ${createdNote}`);
  expect(warnings).toEqual([]);
});
