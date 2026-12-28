import { enterAgentEdit } from "../agent-edit-actions";
import type { Browser, BrowserContext, Page } from "@playwright/test";
import { acornWarnings, callsTo, connect, expect, expectBody, expectCalls, expectNoWrites, expectSavedAndRead, mark, openSpecialist, reloadAndReadBack, rootId, specialistId, test, wirePaths, writeSequence } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { savedOverride, seedChips, wireChipIcons } from "../../fixtures/sdk/chips";
import type { WireChip } from "../../fixtures/sdk/chips";

// P05 · Suggested starting prompts — 17 behaviors, listed in docs/workflows/scenes/p05.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// Chip edits are local until Save (or Create): each test proves what was sent and reads it back.

type Api = SdkApiFixture;
const patch = `PATCH ${wirePaths.specialist}`;
/** The first agent a synthetic create returns (state.nextId). */
const createdId = "90000000-0000-4000-8000-000000000101";

const chip = (icon: string, label: string, prompt: string): WireChip => ({ icon, label, prompt });
const defaults = [chip("calendar", "Plan my week", "Help me plan my week from my open requests."), chip("email", "Draft an email", "Draft an email to my team about this week’s priorities.")];
const accounts = chip("star_outline", "Top accounts", "List my top accounts by revenue.");
const summary = chip("bolt", "Quick summary", "Summarize today’s activity.");
const policy = chip("book", "Find a policy", "Find the policy about travel.");
const custom = [accounts, summary, policy];
/** Icon names as the app shows them. */
const iconNames: Record<string, string> = { label: "Label", "label-3": "Labels", flag: "Flag", star_outline: "Star", person: "Person", group: "Group", contacts: "Contacts", event: "Event", calendar: "Calendar", clipboard_document_check: "Checklist", clock: "Clock", email: "Email", bolt: "Bolt", filter: "Filter", "keyword-tag": "Keyword", database: "Database", dashboard: "Dashboard", insights: "Insights", kpi: "KPI", book: "Book", chat: "Chat" };

const usingDefaults = "Using the default prompts.";
const customPrompts = "Custom prompts for this agent.";
const noneByDefault = "New chats with this agent show no starting prompts.";
const noneByOverride = "New chats with this agent show no starting prompts. The default prompts are turned off for this agent.";
/** What a refused Save or Create says: the first field to fix, by name. */
const needs = { label: (n: number) => `Prompt ${n} needs a label.`, prompt: (n: number) => `Prompt ${n} needs a prompt.`, longLabel: (n: number) => `Prompt ${n} has a label over 120 characters.`, longPrompt: (n: number) => `Prompt ${n} has a prompt over 4,000 characters.` };

// ---- Landmarks ---------------------------------------------------------------------------------
const region = (page: Page) => page.getByRole("region", { name: "Suggested starting prompts", exact: true });
/** Saved prompts in read mode: one list item per chip, in order. */
const savedItems = (page: Page) => region(page).getByRole("list", { name: "Starting prompts", exact: true }).getByRole("listitem");
const rows = savedItems;
const row = (page: Page, n: number) => rows(page).nth(n - 1);
const labelBox = (page: Page, n: number) => row(page, n).getByRole("textbox", { name: "Label (required)", exact: true });
const promptBox = (page: Page, n: number) => row(page, n).getByRole("textbox", { name: "Prompt (required)", exact: true });
const iconSelect = (page: Page, n: number) => row(page, n).getByRole("combobox", { name: "Icon", exact: true });
const addPrompt = (page: Page) => region(page).getByRole("button", { name: "Add prompt", exact: true });
const useDefaults = (page: Page) => region(page).getByRole("button", { name: "Use defaults", exact: true });
const move = (page: Page, n: number, direction: "up" | "down") => row(page, n).getByRole("button", { name: new RegExp(`^Move .+ ${direction}$`) });
const remove = (page: Page, n: number) => row(page, n).getByRole("button", { name: /^Remove / });
const keepPromptChanges = (page: Page) => region(page).getByRole("button", { name: "Keep prompt changes", exact: true });

async function openPromptEditor(page: Page, n: number) {
  if (await labelBox(page, n).isVisible()) return;
  if (await keepPromptChanges(page).isVisible()) await keepPromptChanges(page).click();
  await row(page, n).getByRole("button", { name: /^Edit / }).click();
  await expect(labelBox(page, n)).toBeVisible();
}
const status = (page: Page, text: "Unsaved changes" | "No unsaved changes") => page.getByRole("main").getByText(text, { exact: true });
const saveConfig = (page: Page) => page.getByRole("button", { name: "Save config", exact: true });

const seed = (override: WireChip[] | null, defaultChips: WireChip[] = []) => (api: Api) => seedChips(api.state, specialistId, { override, defaults: defaultChips });
/** Opens the seeded specialist's Config and waits for the starting prompts section (asserts in callers too). */
async function open(context: BrowserContext, page: Page, prepare?: (api: Api) => void) {
  const { api } = await connect(context, page, undefined, prepare);await openSpecialist(page);
  await expect(region(page)).toBeVisible();
  return api;
}
/** A second signed-in page with its own fixture, for the next case of a matrix. */
async function another(browser: Browser, prepare?: (api: Api) => void) {
  const context = await browser.newContext({ baseURL: test.info().project.use.baseURL }), page = await context.newPage();
  const warnings = acornWarnings(page);
  return { context, page, warnings, api: await open(context, page, prepare) };
}
async function edit(page: Page) {
  await enterAgentEdit(page);
  await expect(addPrompt(page)).toBeVisible();
}
/** Read mode shows exactly these chips, in order, each with its label, prompt and icon. */
async function expectSaved(page: Page, chips: WireChip[]) {
  await expect(savedItems(page)).toHaveCount(chips.length);
  for (const [index, item] of chips.entries()) {
    const shown = savedItems(page).nth(index);
    await expect(shown.getByText(item.label, { exact: true })).toBeVisible();
    await expect(shown.getByText(item.prompt, { exact: true })).toBeVisible();
    await expect(shown.locator(`[data-app-icon="chip.${item.icon}"]`)).toBeVisible();
    await expect(shown).toContainText(`${iconNames[item.icon]} icon`);
  }
}
async function expectRows(page: Page, chips: WireChip[]) {
  await expect(rows(page)).toHaveCount(chips.length);
  for (const [index, item] of chips.entries()) {
    const number = index + 1, shown = row(page, number);
    await expect(shown.locator(`[data-app-icon="chip.${item.icon}"]`)).toBeVisible();
    if (await labelBox(page, number).isVisible()) {
      await expect(labelBox(page, number)).toHaveValue(item.label);
      await expect(promptBox(page, number)).toHaveValue(item.prompt);
      await expect(iconSelect(page, number)).toContainText(iconNames[item.icon]);
    } else {
      await expect(shown.getByText(item.label || "New prompt", { exact: true })).toBeVisible();
      if (item.prompt) await expect(shown.getByText(item.prompt, { exact: true })).toBeVisible();
    }
  }
}
async function chooseIcon(page: Page, n: number, name: string) {
  await openPromptEditor(page, n);
  await iconSelect(page, n).click();
  await page.getByRole("option", { name, exact: true }).click();
  await expect(iconSelect(page, n)).toContainText(name);
}
/** Saves Config and returns the one PATCH body. */
async function save(page: Page, api: Api, since = mark(api)) {
  await saveConfig(page).click();
  const body = await expectBody(api, patch, since);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await expectCalls(api, patch, 1, since);
  return body;
}
/** The page's save alert, where Save was pressed. It is the one place a refused Save is explained. */
const saveAlert = (page: Page) => page.getByRole("main").getByRole("alert").filter({ hasText: "Nothing was saved." });
const refusal = (message: string) => `${message} Nothing was saved. Your unsaved changes are still available.`;
/** A save that must not leave: one alert names the field to fix, nothing is written and the draft stays. */
async function expectBlocked(page: Page, api: Api, since: number, message: string) {
  await saveConfig(page).click();
  await expect(saveAlert(page)).toHaveText(new RegExp(`^${refusal(message).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
  // One owner, and a refusal is not called a failed save.
  await expect(saveAlert(page)).toHaveCount(1);await expect(region(page).getByRole("alert")).toHaveCount(0);
  await expect(page.getByRole("main").getByText(/Couldn’t save/)).toHaveCount(0);
  expectNoWrites(api, since);
  await expect(status(page, "Unsaved changes")).toBeVisible();
}
const reloaded = (page: Page, api: Api, chips: WireChip[]) => reloadAndReadBack(page, api, async next => { await expect(region(next)).toBeVisible();await expectSaved(next, chips); });
const onlyChipKeys = (chips: unknown) => { for (const item of chips as object[]) expect(Object.keys(item).sort()).toEqual(["icon", "label", "prompt"]); };

// ---- P05.A · Inspect ---------------------------------------------------------------------------

test("sdk/config.agents.chips.view", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed(custom, defaults));
  // Each chip shows its label, the prompt it sends and its icon, in saved order.
  await expectSaved(page, custom);
  await expect(region(page).getByText(customPrompts, { exact: true })).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
  // None: the section says new chats will show no starting prompts.
  const empty = await another(browser, seed(null, []));
  await expect(savedItems(empty.page)).toHaveCount(0);
  await expect(region(empty.page).getByText(noneByDefault, { exact: true })).toBeVisible();
  expectNoWrites(empty.api);
  expect(empty.warnings).toEqual([]);
  await empty.context.close();
});

test("sdk/config.agents.chips.source", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  // Defaults: the default objects are shown and named as defaults; there is no override to clear.
  const api = await open(context, page, seed(null, defaults));
  await expectSaved(page, defaults);
  await expect(region(page).getByText(usingDefaults, { exact: true })).toBeVisible();
  await edit(page);
  await expect(useDefaults(page)).toHaveCount(0);
  await expectRows(page, defaults);
  expectNoWrites(api);
  expect(warnings).toEqual([]);

  // Custom override: the agent's own chips, named as custom; the defaults stay known and can be restored locally.
  const own = await another(browser, seed(custom, defaults));
  await expectSaved(own.page, custom);
  await expect(region(own.page).getByText(customPrompts, { exact: true })).toBeVisible();
  await expect(region(own.page).getByText(usingDefaults, { exact: true })).toHaveCount(0);
  await edit(own.page);await expectRows(own.page, custom);
  await useDefaults(own.page).click();
  await expectRows(own.page, defaults);
  await expect(region(own.page).getByText(usingDefaults, { exact: true })).toBeVisible();
  await expect(status(own.page, "Unsaved changes")).toBeVisible();
  expectNoWrites(own.api);
  expect(own.warnings).toEqual([]);
  await own.context.close();

  // Explicit empty override: it suppresses the inherited defaults, and says so.
  const none = await another(browser, seed([], defaults));
  await expect(savedItems(none.page)).toHaveCount(0);
  await expect(region(none.page).getByText(noneByOverride, { exact: true })).toBeVisible();
  for (const item of defaults) await expect(region(none.page).getByText(item.label, { exact: true })).toHaveCount(0);
  await edit(none.page);await expect(rows(none.page)).toHaveCount(0);
  // The default source restores the default objects.
  await useDefaults(none.page).click();
  await expectRows(none.page, defaults);
  expectNoWrites(none.api);
  expect(none.warnings).toEqual([]);
  await none.context.close();
});

// ---- P05.B · Add, edit, reorder, remove ----------------------------------------------------------

test("sdk/config.agents.chips.add", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  // From zero chips.
  const api = await open(context, page, seed(null, []));
  await edit(page);
  await expect(rows(page)).toHaveCount(0);
  await addPrompt(page).click();
  // A blank chip: an icon, a visible label field and a field for the prompt it sends.
  await expect(rows(page)).toHaveCount(1);
  await expect(labelBox(page, 1)).toHaveValue("");await expect(labelBox(page, 1)).toBeEditable();
  await expect(promptBox(page, 1)).toHaveValue("");await expect(promptBox(page, 1)).toBeEditable();
  await expect(labelBox(page, 1)).toHaveAttribute("placeholder", "e.g. Weekly summary");
  await expect(promptBox(page, 1)).toHaveAttribute("placeholder", "e.g. Summarize my team’s work this week.");
  await expect(iconSelect(page, 1)).toContainText("Chat");
  await expect(row(page, 1).locator('[data-app-icon="chip.chat"]')).toBeVisible();
  // It is part of the Config draft: unsaved, and nothing has been written.
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);

  // From a nonempty list below the limit: the new chip goes last and the others are untouched.
  for (const [override, base] of [[[accounts, summary], defaults], [null, defaults]] as const) {
    const next = await another(browser, seed(override ? [...override] : null, [...base]));
    const before = override ?? base;
    await edit(next.page);await expectRows(next.page, [...before]);
    await addPrompt(next.page).click();
    await expect(rows(next.page)).toHaveCount(before.length + 1);
    await expectRows(next.page, [...before, chip("chat", "", "")]);
    await expect(status(next.page, "Unsaved changes")).toBeVisible();
    expectNoWrites(next.api);
    expect(next.warnings).toEqual([]);
    await next.context.close();
  }
});

test("sdk/config.agents.chips.edit", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed([accounts, summary], defaults));
  await edit(page);
  await chooseIcon(page, 1, "Flag");
  await labelBox(page, 1).fill("  Renewals due  ");
  await promptBox(page, 1).fill("\n Which renewals are due this month? ");
  const since = mark(api);
  const body = await save(page, api, since);
  // The selected icon and trimmed text, in order, with no client-only keys.
  const sent = [chip("flag", "Renewals due", "Which renewals are due this month?"), summary];
  expect(body.prompt_chips).toEqual(sent);
  onlyChipKeys(body.prompt_chips);
  expect(writeSequence(api, since)).toEqual([patch]);
  expect(savedOverride(api.state, specialistId)).toEqual(sent);
  // Reopening uses the saved full chip objects.
  await reloaded(page, api, sent);
  await edit(page);await expectRows(page, sent);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.chips.reorder", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed(custom, defaults));
  await edit(page);
  // The first chip cannot move up and the last cannot move down.
  await expect(move(page, 1, "up")).toBeDisabled();await expect(move(page, 3, "down")).toBeDisabled();
  await expect(move(page, 1, "down")).toBeEnabled();await expect(move(page, 2, "up")).toBeEnabled();await expect(move(page, 2, "down")).toBeEnabled();await expect(move(page, 3, "up")).toBeEnabled();
  const since = mark(api);
  await move(page, 3, "up").click();
  await expectRows(page, [accounts, policy, summary]);
  await move(page, 1, "down").press("Enter");
  await expectRows(page, [policy, accounts, summary]);
  await expect(move(page, 1, "up")).toBeDisabled();await expect(move(page, 3, "down")).toBeDisabled();

  await page.setViewportSize({ width: 1280, height: 1000 });
  const grip = row(page, 3).locator("[data-reorderable-drag-handle]");
  await grip.scrollIntoViewIfNeeded();
  const start = (await grip.boundingBox())!;
  const destination = (await row(page, 2).boundingBox())!;
  await page.mouse.move(start.x + start.width / 2, start.y + start.height / 2);
  await page.mouse.down();
  await page.mouse.move(destination.x + 32, destination.y + 8, { steps: 12 });
  await page.mouse.up();
  const order = [policy, summary, accounts];
  await expectRows(page, order);
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body.prompt_chips).toEqual(order);
  expect(savedOverride(api.state, specialistId)).toEqual(order);
  await reloaded(page, api, order);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.chips.remove", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed(custom, defaults));
  await edit(page);
  const since = mark(api);
  await remove(page, 2).click();
  await expectRows(page, [accounts, policy]);
  await expect(remove(page, 2)).toBeFocused();
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body.prompt_chips).toEqual([accounts, policy]);
  expect(savedOverride(api.state, specialistId)).toEqual([accounts, policy]);
  await reloaded(page, api, [accounts, policy]);
  await expect(region(page).getByText(summary.label, { exact: true })).toHaveCount(0);
  expect(warnings).toEqual([]);
});

// ---- P05.D · Empty override, defaults and confirmation -------------------------------------------

test("sdk/config.agents.chips.empty-override", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed([accounts, summary], defaults));
  await edit(page);
  const since = mark(api);
  await remove(page, 2).click();await remove(page, 1).click();
  await expect(rows(page)).toHaveCount(0);
  await expect(addPrompt(page)).toBeFocused();
  await addPrompt(page).press("Enter");
  await labelBox(page, 1).press("Escape");
  await expect(rows(page)).toHaveCount(0);
  await expect(addPrompt(page)).toBeFocused();
  await expect(region(page).getByText(noneByOverride, { exact: true })).toBeVisible();
  const body = await save(page, api, since);
  // An explicit empty list, never null and never a missing field.
  expect(body.prompt_chips).toEqual([]);
  expect(savedOverride(api.state, specialistId)).toEqual([]);
  // The defaults do not come back.
  await reloaded(page, api, []);
  await expect(region(page).getByText(noneByOverride, { exact: true })).toBeVisible();
  for (const item of defaults) await expect(region(page).getByText(item.label, { exact: true })).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.chips.defaults", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed(custom, defaults));
  await edit(page);
  const since = mark(api);
  await useDefaults(page).click();
  await expectRows(page, defaults);
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  // Clearing the override is null, not a copy of the defaults.
  expect(body.prompt_chips).toBeNull();
  expect(savedOverride(api.state, specialistId)).toBeNull();
  await reloaded(page, api, defaults);
  await expect(region(page).getByText(usingDefaults, { exact: true })).toBeVisible();
  expect(warnings).toEqual([]);

  // With no defaults, Use defaults still clears the override.
  const bare = await another(browser, seed([accounts], []));
  await edit(bare.page);
  const from = mark(bare.api);
  await useDefaults(bare.page).click();
  await expect(rows(bare.page)).toHaveCount(0);
  const cleared = await save(bare.page, bare.api, from);
  expect(cleared.prompt_chips).toBeNull();
  expect(savedOverride(bare.api.state, specialistId)).toBeNull();
  await reloaded(bare.page, bare.api, []);
  await expect(region(bare.page).getByText(noneByDefault, { exact: true })).toBeVisible();
  expect(bare.warnings).toEqual([]);
  await bare.context.close();
});

// ---- P05.C · Limits, validation and feedback -------------------------------------------------------

test("sdk/config.agents.chips.limit", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const seven = Array.from({ length: 7 }, (_, index) => chip("label", `Shortcut ${index + 1}`, `Run shortcut ${index + 1}.`));
  const api = await open(context, page, seed(seven, defaults));
  await edit(page);
  // The eighth is allowed.
  await expect(addPrompt(page)).toBeEnabled();
  await addPrompt(page).click();
  await expect(rows(page)).toHaveCount(8);
  // A ninth is not: Add prompt is disabled and says why.
  await expect(addPrompt(page)).toBeDisabled();
  await expect(addPrompt(page)).toHaveAccessibleDescription(/8 of 8/);
  await expect(region(page).getByText("8 of 8 starting prompts. Remove one to add another.", { exact: true })).toBeVisible();
  await labelBox(page, 8).fill("Shortcut 8");await promptBox(page, 8).fill("Run shortcut 8.");
  const since = mark(api);
  const body = await save(page, api, since);
  const eight = [...seven, chip("chat", "Shortcut 8", "Run shortcut 8.")];
  expect(body.prompt_chips).toEqual(eight);
  await reloaded(page, api, eight);
  // Reopened with eight saved chips, a ninth still cannot be added; removing one allows it again.
  await edit(page);
  await expect(rows(page)).toHaveCount(8);await expect(addPrompt(page)).toBeDisabled();
  await remove(page, 8).click();
  await expect(addPrompt(page)).toBeEnabled();
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.chips.invalid", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed([accounts], defaults));
  await edit(page);
  await openPromptEditor(page, 1);
  const since = mark(api);
  const atLimit = { label: "L".repeat(120), prompt: "P".repeat(4000) };
  const cases: { name: string; label: string; prompt: string; message: string }[] = [
    { name: "blank label", label: "", prompt: accounts.prompt, message: needs.label(1) },
    { name: "whitespace-only label", label: "   ", prompt: accounts.prompt, message: needs.label(1) },
    { name: "blank prompt", label: accounts.label, prompt: "", message: needs.prompt(1) },
    { name: "whitespace-only prompt", label: accounts.label, prompt: " \n ", message: needs.prompt(1) },
    { name: "label over 120", label: "L".repeat(121), prompt: accounts.prompt, message: needs.longLabel(1) },
    { name: "prompt over 4,000", label: accounts.label, prompt: "P".repeat(4001), message: needs.longPrompt(1) },
    { name: "label at the limit, prompt over", label: atLimit.label, prompt: "P".repeat(4001), message: needs.longPrompt(1) },
    { name: "label over, prompt at the limit", label: "L".repeat(121), prompt: atLimit.prompt, message: needs.longLabel(1) },
  ];
  for (const item of cases) {
    await test.step(item.name, async () => {
      await labelBox(page, 1).fill(item.label);await promptBox(page, 1).fill(item.prompt);
      await expectBlocked(page, api, since, item.message);
      // The draft stays available exactly as typed.
      await expect(labelBox(page, 1)).toHaveValue(item.label);await expect(promptBox(page, 1)).toHaveValue(item.prompt);
    });
  }
  // Both at their limits is valid and saves.
  await labelBox(page, 1).fill(atLimit.label);await promptBox(page, 1).fill(atLimit.prompt);
  const body = await save(page, api, since);
  expect(body.prompt_chips).toEqual([chip(accounts.icon, atLimit.label, atLimit.prompt)]);
  await expect(saveAlert(page)).toHaveCount(0);await expect(region(page).getByRole("alert")).toHaveCount(0);
  await reloaded(page, api, [chip(accounts.icon, atLimit.label, atLimit.prompt)]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.chips.edit-label", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed([accounts, summary], defaults));
  await edit(page);
  await openPromptEditor(page, 1);
  // "Top accounts" is 12 characters.
  await expect(row(page, 1).getByText("108 of 120 characters remaining", { exact: false })).toBeVisible();
  const since = mark(api);
  await labelBox(page, 1).fill("  Key accounts this quarter  ");
  // The raw text stays in the field; the count follows the trimmed text (25 characters).
  await expect(labelBox(page, 1)).toHaveValue("  Key accounts this quarter  ");
  await expect(row(page, 1).getByText("95 of 120 characters remaining", { exact: false })).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  const sent = [chip(accounts.icon, "Key accounts this quarter", accounts.prompt), summary];
  expect(body.prompt_chips).toEqual(sent);
  await reloaded(page, api, sent);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.chips.edit-prompt", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed([accounts, summary], defaults));
  await edit(page);
  await openPromptEditor(page, 1);
  // "List my top accounts by revenue." is 32 characters.
  await expect(row(page, 1).getByText("3,968 of 4,000 characters remaining", { exact: false })).toBeVisible();
  const since = mark(api);
  const typed = "\n  Show my ten largest accounts and what changed this month.  \n";
  await promptBox(page, 1).fill(typed);
  await expect(promptBox(page, 1)).toHaveValue(typed);
  // 57 characters once trimmed.
  await expect(row(page, 1).getByText("3,943 of 4,000 characters remaining", { exact: false })).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  const sent = [chip(accounts.icon, accounts.label, typed.trim()), summary];
  expect(body.prompt_chips).toEqual(sent);
  await reloaded(page, api, sent);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.chips.edit-icon", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed([accounts, summary], defaults));
  await edit(page);
  const since = mark(api);
  // Every supported icon is offered, and nothing else.
  await openPromptEditor(page, 2);
  await iconSelect(page, 2).click();
  await expect(page.getByRole("listbox")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("listbox")).toBeHidden();
  await expect(labelBox(page, 2)).toBeVisible();
  await iconSelect(page, 2).click();
  // (By accessible name: Acorn's Select puts its own selection mark in each option's text.)
  await expect(page.getByRole("option")).toHaveCount(wireChipIcons.length);
  for (const [index, icon] of wireChipIcons.entries()) await expect(page.getByRole("option").nth(index)).toHaveAccessibleName(iconNames[icon]);
  await page.getByRole("option", { name: "Calendar", exact: true }).click();
  // Only that chip's icon changes in the draft.
  await expectRows(page, [accounts, chip("calendar", summary.label, summary.prompt)]);
  await expect(row(page, 2).locator('[data-app-icon="chip.calendar"]')).toBeVisible();
  await expect(row(page, 1).locator('[data-app-icon="chip.star_outline"]')).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  // Choosing an icon is local: no approval, assignment or any other request is written.
  expectNoWrites(api, since);
  const body = await save(page, api, since);
  expect(body.prompt_chips).toEqual([accounts, chip("calendar", summary.label, summary.prompt)]);
  expect(writeSequence(api, since)).toEqual([patch]);
  expect(Object.keys(body)).toEqual(["prompt_chips"]);
  await reloaded(page, api, [accounts, chip("calendar", summary.label, summary.prompt)]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.chips.save-confirm", async ({ page, context, browser }) => {
  const warnings = acornWarnings(page);
  // Saved and reopened: trimmed text, icons, order and the override meaning are what was read back.
  const api = await open(context, page, seed([accounts, summary], defaults));
  await edit(page);
  await addPrompt(page).click();
  await chooseIcon(page, 3, "Insights");await labelBox(page, 3).fill(" Trends ");await promptBox(page, 3).fill(" What changed this week? ");
  await keepPromptChanges(page).click();
  await move(page, 3, "up").click();
  const since = mark(api);
  const body = await save(page, api, since);
  const sent = [accounts, chip("insights", "Trends", "What changed this week?"), summary];
  expect(body.prompt_chips).toEqual(sent);onlyChipKeys(body.prompt_chips);
  // Confirmed by a read after the write, not by the write's answer.
  await expectCalls(api, `GET ${wirePaths.specialist}`, { atLeast: 1 }, since);
  expect(savedOverride(api.state, specialistId)).toEqual(sent);onlyChipKeys(savedOverride(api.state, specialistId));
  await reloaded(page, api, sent);
  await expect(region(page).getByText(customPrompts, { exact: true })).toBeVisible();
  await edit(page);await expectRows(page, sent);
  expect(warnings).toEqual([]);

  // A save Core answers but does not apply is not reported as saved, and the draft stays.
  const ignored = await another(browser, seed([accounts], defaults));
  await edit(ignored.page);await openPromptEditor(ignored.page, 1);await labelBox(ignored.page, 1).fill("Not applied");
  ignored.api.setWritesEnabled(false);
  let from = mark(ignored.api);
  await saveConfig(ignored.page).click();
  await expectCalls(ignored.api, patch, 1, from);
  await expect(ignored.page.getByRole("main").getByText("Your changes weren’t saved. They’re still available; save again to retry.", { exact: true })).toBeVisible();
  await expect(status(ignored.page, "Unsaved changes")).toBeVisible();
  await expect(labelBox(ignored.page, 1)).toHaveValue("Not applied");
  // The retry sends the same change, and a read then confirms it.
  ignored.api.setWritesEnabled(true);from = mark(ignored.api);
  expect((await save(ignored.page, ignored.api, from)).prompt_chips).toEqual([chip(accounts.icon, "Not applied", accounts.prompt)]);
  await reloaded(ignored.page, ignored.api, [chip(accounts.icon, "Not applied", accounts.prompt)]);
  await ignored.context.close();

  // The write is accepted but the confirming read fails: unconfirmed, not saved and not failed.
  const unread = await another(browser, seed([accounts], defaults));
  await edit(unread.page);await openPromptEditor(unread.page, 1);await labelBox(unread.page, 1).fill("Maybe saved");
  unread.api.failAfter({ write: patch, read: `GET ${wirePaths.specialist}` });
  from = mark(unread.api);
  await saveConfig(unread.page).click();
  await expectCalls(unread.api, patch, 1, from);
  await expect(unread.page.getByRole("main").getByText("Couldn’t confirm the save. Your changes are still available; save again to check what was saved.", { exact: true })).toBeVisible();
  await expect(labelBox(unread.page, 1)).toHaveValue("Maybe saved");
  // Saving again reads first, finds the write applied and sends nothing more.
  from = mark(unread.api);
  await saveConfig(unread.page).click();
  await expect(status(unread.page, "No unsaved changes")).toBeVisible();
  expect(callsTo(unread.api, patch, from)).toHaveLength(0);
  await reloaded(unread.page, unread.api, [chip(accounts.icon, "Maybe saved", accounts.prompt)]);
  await unread.context.close();

  // Default meaning is preserved: saving another Config field sends no chips and the agent keeps the defaults.
  const inherited = await another(browser, seed(null, defaults));
  await edit(inherited.page);
  await inherited.page.getByRole("textbox", { name: "Description", exact: true }).fill("Changed beside the default prompts");
  from = mark(inherited.api);
  const other = await save(inherited.page, inherited.api, from);
  expect("prompt_chips" in other).toBe(false);
  expect(savedOverride(inherited.api.state, specialistId)).toBeNull();
  await reloaded(inherited.page, inherited.api, defaults);
  await expect(region(inherited.page).getByText(usingDefaults, { exact: true })).toBeVisible();
  await inherited.context.close();
});

test("sdk/config.agents.chips.trim", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed([accounts, summary], defaults));
  await edit(page);
  // Outer whitespace does not count toward the limits: 120 and 4,000 characters once trimmed.
  const label = "L".repeat(120), prompt = "P".repeat(4000);
  await chooseIcon(page, 2, "Clock");
  await labelBox(page, 2).fill(`   ${label}   `);await promptBox(page, 2).fill(`\n\n${prompt}  \n`);
  await expect(row(page, 2).getByText("0 of 120 characters remaining", { exact: false })).toBeVisible();
  await expect(labelBox(page, 2)).not.toHaveAttribute("aria-invalid", "true");
  await expect(promptBox(page, 2)).not.toHaveAttribute("aria-invalid", "true");
  const since = mark(api);
  const body = await save(page, api, since);
  // Trimmed text, with the chosen icon and the order kept.
  const sent = [accounts, chip("clock", label, prompt)];
  expect(body.prompt_chips).toEqual(sent);
  expect(savedOverride(api.state, specialistId)).toEqual(sent);
  await reloaded(page, api, sent);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.chips.feedback", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed([accounts], defaults));
  await edit(page);
  await openPromptEditor(page, 1);
  const since = mark(api);
  for (const field of [
    { box: labelBox, limit: "120", over: "L".repeat(125), ok: "Within the limit", error: "The label can be at most 120 characters.", blocked: needs.longLabel(1) },
    { box: promptBox, limit: "4,000", over: "P".repeat(4010), ok: "Within the limit.", error: "The prompt can be at most 4,000 characters.", blocked: needs.longPrompt(1) },
  ]) {
    const box = field.box(page, 1);
    await box.fill(field.over);
    // The count stops at zero, the text is kept, and the field is marked invalid with its reason.
    await expect(row(page, 1).getByText(`0 of ${field.limit} characters remaining`, { exact: false })).toBeVisible();
    await expect(box).toHaveValue(field.over);
    await expect(box).toHaveAttribute("aria-invalid", "true");
    await expect(row(page, 1).getByText(field.error, { exact: true })).toBeVisible();
    await expect(box).toHaveAccessibleDescription(new RegExp(field.error.replace(/[.]/g, "\\.")));
    await expectBlocked(page, api, since, field.blocked);
    // The refused Save leads to the field to fix.
    await page.getByRole("main").getByRole("button", { name: "Go to Prompt 1", exact: true }).click();
    await expect(box).toBeFocused();
    await expect(box).toHaveValue(field.over);
    // Back within the limit, the feedback clears.
    await box.fill(field.ok);
    await expect(box).not.toHaveAttribute("aria-invalid", "true");
    await expect(row(page, 1).getByText(field.error, { exact: true })).toHaveCount(0);
  }
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

// ---- P05.C · Creation ---------------------------------------------------------------------------

// ---- Review round 1: reconciliation, confirmation and states ---------------------------------------
// Extra tests beside the 17 behavior tests; titled `p05/…` so scene coverage stays one test per ID.

test("p05/an unconfirmed chip save is not sent again once a read shows it was applied", async ({ page, context, browser }) => {
  // A new row, and text typed with outer whitespace: neither may keep the draft apart from the saved value.
  const api = await open(context, page, seed([accounts], defaults));
  await edit(page);
  await addPrompt(page).click();
  await chooseIcon(page, 2, "Insights");await labelBox(page, 2).fill("  Trends ");await promptBox(page, 2).fill(" What changed this week?\n");
  await openPromptEditor(page, 1);
  await labelBox(page, 1).fill("Top accounts   ");
  api.failAfter({ write: patch, read: `GET ${wirePaths.specialist}` });
  const since = mark(api);
  await saveConfig(page).click();
  await expectCalls(api, patch, 1, since);
  await expect(page.getByRole("main").getByText("Couldn’t confirm the save. Your changes are still available; save again to check what was saved.", { exact: true })).toBeVisible();
  const sent = [accounts, chip("insights", "Trends", "What changed this week?")];
  expect(callsTo(api, patch, since)[0].body.prompt_chips).toEqual(sent);
  // Saving again reads the agent, finds the write applied and sends nothing more.
  await saveConfig(page).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await expectCalls(api, patch, 1, since);
  await reloaded(page, api, sent);

  // Outer whitespace alone is not a change: nothing to save, nothing sent.
  const spaced = await another(browser, seed([accounts], defaults));
  await edit(spaced.page);
  await openPromptEditor(spaced.page, 1);
  await labelBox(spaced.page, 1).fill("  Top accounts  ");
  await expect(labelBox(spaced.page, 1)).toHaveValue("  Top accounts  ");
  await expect(status(spaced.page, "No unsaved changes")).toBeVisible();
  await expect(saveConfig(spaced.page)).toHaveCount(0);
  expectNoWrites(spaced.api);
  expect(spaced.warnings).toEqual([]);
  await spaced.context.close();
});

test("p05/a save Core answers but does not apply is never confirmed by a list that equals the defaults", async ({ page, context, browser }) => {
  // The agent's own list is a copy of the defaults. Use defaults sends null; unapplied, the list reads the same.
  const api = await open(context, page, seed([...defaults], defaults));
  await expect(region(page).getByText(customPrompts, { exact: true })).toBeVisible();
  await edit(page);
  await useDefaults(page).click();
  await expect(region(page).getByText(usingDefaults, { exact: true })).toBeVisible();
  api.setWritesEnabled(false);
  let since = mark(api);
  await saveConfig(page).click();
  await expectCalls(api, patch, 1, since);
  expect(callsTo(api, patch, since)[0].body.prompt_chips).toBeNull();
  await expect(page.getByRole("main").getByText("Your changes weren’t saved. They’re still available; save again to retry.", { exact: true })).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expect(savedOverride(api.state, specialistId)).toEqual(defaults);
  // Applied on the retry, it is confirmed, and the agent is on the defaults.
  api.setWritesEnabled(true);since = mark(api);
  expect((await save(page, api, since)).prompt_chips).toBeNull();
  expect(savedOverride(api.state, specialistId)).toBeNull();
  await reloaded(page, api, defaults);
  await expect(region(page).getByText(usingDefaults, { exact: true })).toBeVisible();

  // The other direction: an agent on the defaults gets its own list that Core does not keep.
  const pinned = await another(browser, seed(null, defaults));
  await edit(pinned.page);
  await openPromptEditor(pinned.page, 1);
  await labelBox(pinned.page, 1).fill("Plan my week ahead");
  pinned.api.setWritesEnabled(false);
  since = mark(pinned.api);
  await saveConfig(pinned.page).click();
  await expectCalls(pinned.api, patch, 1, since);
  await expect(pinned.page.getByRole("main").getByText("Your changes weren’t saved. They’re still available; save again to retry.", { exact: true })).toBeVisible();
  await expect(status(pinned.page, "Unsaved changes")).toBeVisible();
  await expect(labelBox(pinned.page, 1)).toHaveValue("Plan my week ahead");
  await pinned.context.close();
});

test("p05/an edit that lands back on the saved prompts is not a change", async ({ page, context, browser }) => {
  // On the defaults: touching a default and putting it back does not pin a copy of the defaults.
  const api = await open(context, page, seed(null, defaults));
  await edit(page);
  await expect(region(page).getByText("Changing a prompt or adding one gives this agent its own list.", { exact: true })).toBeVisible();
  await openPromptEditor(page, 1);
  await labelBox(page, 1).fill("Plan my month");
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await expect(region(page).getByText(customPrompts, { exact: true })).toBeVisible();
  await labelBox(page, 1).fill(defaults[0].label);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await expect(region(page).getByText(usingDefaults, { exact: true })).toBeVisible();
  await expect(useDefaults(page)).toHaveCount(0);
  await keepPromptChanges(page).click();
  await addPrompt(page).click();await expect(status(page, "Unsaved changes")).toBeVisible();
  await region(page).getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(addPrompt(page)).toBeFocused();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await move(page, 1, "down").click();await expect(status(page, "Unsaved changes")).toBeVisible();
  await move(page, 2, "up").click();await expect(status(page, "No unsaved changes")).toBeVisible();
  await expect(saveConfig(page)).toHaveCount(0);
  expectNoWrites(api);

  // On its own list: removing a prompt and adding the same content again is not a change either.
  const own = await another(browser, seed([accounts, summary], defaults));
  await edit(own.page);
  await remove(own.page, 2).click();await expect(status(own.page, "Unsaved changes")).toBeVisible();
  await addPrompt(own.page).click();
  await chooseIcon(own.page, 2, "Bolt");await labelBox(own.page, 2).fill(summary.label);await promptBox(own.page, 2).fill(summary.prompt);
  await expect(status(own.page, "No unsaved changes")).toBeVisible();
  expectNoWrites(own.api);
  await own.context.close();
});

test("p05/Use defaults can be undone before saving", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed(custom, defaults));
  await edit(page);
  await openPromptEditor(page, 1);
  await labelBox(page, 1).fill("Key accounts");
  await keepPromptChanges(page).click();
  const edited = [chip(accounts.icon, "Key accounts", accounts.prompt), summary, policy];
  await useDefaults(page).click();
  await expectRows(page, defaults);
  await expect(region(page).getByText("Your own prompts were replaced by the defaults.", { exact: true })).toBeVisible();
  const undo = region(page).getByRole("button", { name: "Undo", exact: true });
  await expect(undo).toBeFocused();
  await undo.click();
  // The list comes back as it was, unsaved edit included.
  await expectRows(page, edited);
  await expect(region(page).getByText(customPrompts, { exact: true })).toBeVisible();
  await expect(undo).toHaveCount(0);
  await useDefaults(page).click();await openPromptEditor(page, 1);
  await expect(undo).toHaveCount(0);
  await labelBox(page, 1).fill("Throwaway draft");
  await labelBox(page, 1).press("Escape");
  await expectRows(page, defaults);
  await undo.click();
  await expectRows(page, edited);
  // Once the defaults are edited, there is nothing left to undo.
  await useDefaults(page).click();await addPrompt(page).click();
  await expect(undo).toHaveCount(0);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("p05/a refused Save names the first prompt to fix and its alert leads to that field", async ({ page, context }) => {
  const api = await open(context, page, seed(custom, defaults));
  await edit(page);
  await openPromptEditor(page, 2);
  await promptBox(page, 2).fill("");
  await openPromptEditor(page, 3);
  await labelBox(page, 3).fill("");
  const since = mark(api);
  await expectBlocked(page, api, since, "Prompt 2 needs a prompt. 1 more field needs fixing.");
  await expect(row(page, 2).getByText("Enter a prompt.", { exact: true })).toBeVisible();
  await page.getByRole("main").getByRole("button", { name: "Go to Prompt 2", exact: true }).click();
  await expect(promptBox(page, 2)).toBeFocused();await expect(promptBox(page, 2)).toBeInViewport();
  // Fixing the first leaves the second: the next Save names it and leads to it.
  await promptBox(page, 2).fill(summary.prompt);
  await expectBlocked(page, api, since, "Prompt 3 needs a label.");
  await page.getByRole("main").getByRole("button", { name: "Go to Prompt 3", exact: true }).click();
  await expect(labelBox(page, 3)).toBeFocused();
  await expect(row(page, 3).getByText("Enter a label.", { exact: true })).toBeVisible();
  await labelBox(page, 3).fill(policy.label);
  expectNoWrites(api, since);
  // Back on what is saved: nothing is unsaved, and the refusal is gone with the edit.
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await labelBox(page, 3).fill("Find a rule");
  const body = await save(page, api, since);
  expect(body.prompt_chips).toEqual([accounts, summary, chip(policy.icon, "Find a rule", policy.prompt)]);
  await expect(saveAlert(page)).toHaveCount(0);
});

test("p05/an incomplete prompt refuses the whole Save before Instructions is written", async ({ page, context }) => {
  // Review A1: Instructions and Config both unsaved, Save pressed on Instructions.
  const warnings = acornWarnings(page);
  const api = await open(context, page, seed(custom, defaults));
  await edit(page);
  await addPrompt(page).click();
  await labelBox(page, 4).fill("Fourth");await promptBox(page, 4).fill("Fourth prompt.");
  await keepPromptChanges(page).click();
  await addPrompt(page).click();
  await labelBox(page, 5).fill("Fifth");
  const sections = page.getByRole("navigation", { name: "Agent sections", exact: true });
  await sections.getByRole("link", { name: /^Instructions/ }).click();
  const instructions = page.getByRole("textbox", { name: "Agent instructions", exact: true });
  const savedInstructions = api.state.block.body;
  await instructions.fill("New instructions.");
  const since = mark(api);
  await page.getByRole("button", { name: "Save changes", exact: true }).click();
  // The reason is shown where Save was pressed, once, and is not called a failed save.
  await expect(saveAlert(page)).toHaveText(new RegExp(`^${refusal("Prompt 5 needs a prompt.").replace(/[.]/g, "\\.")}`));
  await expect(saveAlert(page)).toHaveCount(1);
  await expect(page.getByRole("main").getByText(/Couldn’t save/)).toHaveCount(0);
  // Nothing left: no Instructions PUT and no Config PATCH.
  expectNoWrites(api, since);
  expect(api.state.block.body, "the saved instructions are untouched").toBe(savedInstructions);
  expect(savedOverride(api.state, specialistId)).toEqual(custom);
  await expect(status(page, "Unsaved changes")).toBeVisible();
  await expect(instructions).toHaveValue("New instructions.");
  // The alert leads to the field on Config, which says what is missing.
  await page.getByRole("main").getByRole("button", { name: "Go to Prompt 5", exact: true }).click();
  await expect(promptBox(page, 5)).toBeFocused();await expect(promptBox(page, 5)).toBeInViewport();
  await expect(row(page, 5).getByText("Enter a prompt.", { exact: true })).toBeVisible();
  // Completed, the same Save writes both, Instructions first.
  await promptBox(page, 5).fill("Fifth prompt.");
  const retry = mark(api);
  await sections.getByRole("link", { name: /^Instructions/ }).click();
  await page.getByRole("button", { name: "Save changes", exact: true }).click();
  await expectSavedAndRead(page);
  expect(api.calls.slice(retry).filter(call => call.method !== "GET" && !/effective-config|prompts\/(preview|validate)/.test(call.path)).map(call => `${call.method} ${call.path}`)).toEqual([`PUT ${wirePaths.specialist}/prompt-blocks`, patch]);
  expect(savedOverride(api.state, specialistId)).toEqual([...custom, chip("chat", "Fourth", "Fourth prompt."), chip("chat", "Fifth", "Fifth prompt.")]);
  expect(api.state.block.body).toBe("New instructions.");
  expect(warnings).toEqual([]);
});

test("p05/preview shows the demo prompts and offers no editor", async ({ page }) => {
  const warnings = acornWarnings(page);
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
  await page.goto("/configuration/agents");
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(region(page)).toBeVisible();
  await expect(savedItems(page)).toHaveText(["Help me get started", "Find an appointment time"]);
  await enterAgentEdit(page);
  await expect(page.getByRole("textbox", { name: "Name (required)", exact: true })).toBeEditable();
  await expect(savedItems(page)).toHaveText(["Help me get started", "Find an appointment time"]);
  await expect(addPrompt(page)).toHaveCount(0);
  expect(warnings).toEqual([]);
});
