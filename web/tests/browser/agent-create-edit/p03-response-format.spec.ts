import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import type { Browser, BrowserContext, Locator, Page } from "@playwright/test";
import { grantAccessToken } from "../auth0-fixture";
import { acornWarnings, agentsReady, callsTo, connect, expect, expectBody, expectNoWrites, mark, openSpecialist, reloadAndReadBack, specialistId, test, wirePaths } from "./helpers";
import type { SdkApiFixture } from "./helpers";

// P03 · Response format — 36 behaviors, listed in docs/workflows/scenes/p03.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// The editor is local: each test proves that opening, editing, Apply and Cancel write nothing, and
// a test that saves checks the one request and reads the saved value back after a reload.

type Api = SdkApiFixture;
type Json = Record<string, unknown>;

// ---- Wire --------------------------------------------------------------------------------------
const agentPatch = /^PATCH \/api\/v1\/agents\//;
const configRead = `GET ${wirePaths.specialist}`;
const object = (properties: Json) => ({ type: "object", additionalProperties: false, properties, required: Object.keys(properties) });
const schemaFormat = (schema: Json, name = "agent_response") => ({ type: "json_schema", json_schema: { name, strict: true, schema } });
const defined = (properties: Json, name?: string) => schemaFormat(object(properties), name);
const validJson = { type: "json_object" };
const optional = (schema: Json) => ({ anyOf: [schema, { type: "null" }] });
/** A schema Core accepts that the field builder cannot show (a string format). */
const advanced = schemaFormat(object({ email: { type: "string", format: "email" } }), "contact");
const seed = (format: Json | null) => (api: Api) => { const llm = api.state.configs[specialistId].llm_config as Json;if (format) llm.response_format = structuredClone(format);else delete llm.response_format; };
const savedFormat = (api: Api, id = specialistId) => (api.state.configs[id].llm_config as Json).response_format;

// ---- Landmarks ---------------------------------------------------------------------------------
const main = (page: Page) => page.getByRole("main");
// The editor is modal, so while it is open the page behind it is hidden from the accessibility tree.
// `includeHidden` lets a test read the parent draft's summary behind the open editor.
const section = (page: Page) => page.getByRole("region", { name: "Response format", exact: true, includeHidden: true });
const toggle = (page: Page) => section(page).getByRole("switch", { name: "Require JSON responses", exact: true });
const editFormat = (page: Page) => section(page).getByRole("button", { name: "Edit response format", exact: true });
const dialog = (page: Page) => page.getByRole("dialog", { name: "Response format", exact: true });
const format = (page: Page, name: "Valid JSON" | "Defined fields") => dialog(page).getByRole("radio", { name: new RegExp(`^${name}`) });
const schemaName = (page: Page) => dialog(page).getByRole("textbox", { name: "Schema name", exact: true });
const button = (page: Page, name: string) => dialog(page).getByRole("button", { name, exact: true });
const apply = (page: Page) => button(page, "Apply");
const cancel = (page: Page) => dialog(page).getByRole("button", { name: "Close dialog", exact: true });
const alert = (page: Page) => dialog(page).getByRole("alert");
/** A field's Remove button names the field ("Remove details, field 3"), or its position when it has no name ("Remove field 3"). */
const removeField = (page: Page, path: string) => dialog(page).getByRole("button", { name: new RegExp(`(^Remove |, )field ${path.replaceAll(".", "\\.")}$`) });
/** The format in use, shown under the switch while the setting is on. */
const formatRow = (page: Page) => section(page).getByText("Format", { exact: true });
async function expectOff(page: Page) { await expect(toggle(page)).not.toBeChecked();await expect(formatRow(page)).toHaveCount(0); }
async function expectEditableOff(page: Page) {
  await expectOff(page);
  await expect(editFormat(page)).toBeVisible();
  await expect(editFormat(page)).toBeDisabled();
}
/** One field of the builder. `path` is its position: "1", "2", and "1.1" for a nested field. */
const field = (page: Page, path: string) => dialog(page).getByRole("group", { name: `Field ${path}`, exact: true });
const fieldGroups = (page: Page) => dialog(page).getByRole("group", { name: /^Field \d+(\.\d+)*$/ });
const nameOf = (page: Page, path: string) => field(page, path).getByRole("textbox", { name: "Name (required)", exact: true });
const typeOf = (page: Page, path: string) => field(page, path).getByRole("combobox", { name: "Type", exact: true });
const descriptionOf = (page: Page, path: string) => field(page, path).getByRole("textbox", { name: "Description", exact: true });
const requiredOf = (page: Page, path: string) => field(page, path).getByRole("checkbox", { name: "Require this property", exact: true });
const itemTypeOf = (page: Page, path: string) => field(page, path).getByRole("combobox", { name: "List item type", exact: true });
const allowedValue = (page: Page, path: string, index: number) => field(page, path).getByRole("textbox", { name: `Allowed value ${index} (required)`, exact: true });
const allowedValues = (page: Page, path: string) => field(page, path).getByRole("textbox", { name: /^Allowed value \d+ \(required\)$/ });
const preview = (page: Page) => dialog(page).getByRole("group", { name: "Schema JSON preview", exact: true });
const jsonBox = (page: Page) => dialog(page).getByRole("textbox", { name: "Schema JSON", exact: true });
const confirmEdit = (page: Page) => page.getByRole("alertdialog", { name: "Edit JSON directly?", exact: true });
const confirmReset = (page: Page) => page.getByRole("alertdialog", { name: "Switch to field builder?", exact: true });
const status = (page: Page, text: "Unsaved changes" | "No unsaved changes") => page.getByRole("main", { includeHidden: true }).getByText(text, { exact: true });
const editAgent = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const saveConfig = (page: Page) => page.getByRole("button", { name: "Save config", exact: true });

// ---- Hosts -------------------------------------------------------------------------------------
async function another(browser: Browser) { const context = await browser.newContext({ baseURL: test.info().project.use.baseURL });return { context, page: await context.newPage() }; }
/** The saved specialist's Config. `editing` enters Edit mode; a seeded format is what Core has saved. */
async function openEdit(page: Page, context: BrowserContext, saved: Json | null = null, editing = true) {
  const { api } = await connect(context, page, undefined, seed(saved));
  await openSpecialist(page);
  if (editing) { await enterAgentEdit(page);await expect(saveConfig(page)).toHaveCount(0); }
  await expect(section(page)).toBeVisible();
  return api;
}
// ---- Actions -----------------------------------------------------------------------------------
/** Turn the format on (Valid JSON) if needed and open the editor. */
async function openEditor(page: Page) {
  if (!await toggle(page).isChecked()) await toggle(page).check();
  await openSaved(page);
}
/**
 * Open the editor from the section. A draft that already has fields opens with each field as a
 * one-line row; they are expanded so a test can read and change their controls.
 */
async function openSaved(page: Page) {
  await editFormat(page).click();
  await expect(dialog(page)).toBeVisible();
  const expand = button(page, "Expand all fields");
  if (await expand.count()) { await expand.click();await expect(button(page, "Collapse all fields")).toBeVisible(); }
}
/** Open the editor on Defined fields with an empty or seeded builder. */
async function openBuilder(page: Page) { await openEditor(page);await format(page, "Defined fields").check();await expect(button(page, "Add field")).toBeVisible(); }
async function pick(page: Page, select: Locator, option: string) {
  await select.click();await page.getByRole("option", { name: option, exact: true }).click();
  // The list has closed before the next action, so nothing it covered is clicked through it.
  await expect(page.getByRole("option")).toHaveCount(0);await expect(select).toContainText(option);
}
/** The choices a select offers, read from its open list; the list is closed by choosing `keep`. */
async function choicesOf(page: Page, select: Locator, keep: string) {
  await select.click();
  // The selected option also carries Acorn's check mark; the label is its first line.
  const labels = (await page.getByRole("option").allInnerTexts()).map(text => text.trim().split("\n")[0].trim());
  await page.getByRole("option", { name: keep, exact: true }).click();
  await expect(page.getByRole("option")).toHaveCount(0);
  return labels;
}
/** Add a top-level field, or a nested one under `parent`, and give it a name and type. Returns its path. */
async function addField(page: Page, name: string, type = "Text", parent?: string) {
  const before = await fieldGroups(page).count();
  await button(page, parent ? `Add nested field to field ${parent}` : "Add field").click();
  await expect(fieldGroups(page)).toHaveCount(before + 1);
  const prefix = parent ? `${parent}.` : "";
  let index = 1;
  while (await field(page, `${prefix}${index + 1}`).count()) index++;
  const path = `${prefix}${index}`;
  await nameOf(page, path).fill(name);
  if (type !== "Text") await pick(page, typeOf(page, path), type);
  return path;
}
async function addValues(page: Page, path: string, values: string[]) {
  for (const value of values) {
    const next = await allowedValues(page, path).count() + 1;
    await button(page, `Add allowed value to field ${path}`).click();
    await allowedValue(page, path, next).fill(value);
  }
}
/** The schema the builder would apply, read from the read-only JSON view; returns to the builder. */
async function readPreview(page: Page) {
  await button(page, "View as JSON").click();
  await expect(preview(page)).toBeVisible();
  const schema = JSON.parse(await preview(page).locator("code").innerText()) as Json;
  await button(page, "Back to field builder").click();
  await expect(button(page, "Add field")).toBeVisible();
  return schema;
}
async function applyEditor(page: Page) { await apply(page).click();await expect(dialog(page)).toBeHidden(); }
/** Open editable JSON from the builder or the read-only view. */
async function openJson(page: Page) { await button(page, "Edit JSON").click();await confirmEdit(page).getByRole("button", { name: "Edit JSON directly", exact: true }).click();await expect(jsonBox(page)).toBeEditable(); }
/**
 * Apply must be refused: the editor stays open, the refusal is announced, and the reason is shown,
 * on the control it is about (marked invalid) or in the alert when it has no control. The alert
 * announces it, except when the one problem is the JSON: then focus moves to the JSON field, whose
 * description is the reason, and no second message repeats it.
 */
const refusal = (page: Page) => alert(page).or(dialog(page).locator("textarea[aria-invalid='true']:focus")).first();
async function expectRefused(page: Page, reason: RegExp) {
  await apply(page).click();
  await expect(refusal(page)).toBeVisible();await expect(dialog(page)).toBeVisible();
  await expect(dialog(page).getByText(reason).first()).toBeVisible();
}
/** The control a refusal marks: invalid, described by the reason. */
async function expectInvalid(control: Locator, reason: RegExp) { await expect(control).toHaveAttribute("aria-invalid", "true");await expect(control).toHaveAccessibleDescription(reason); }
/** Save Config in the edit host: exactly one agent PATCH, confirmed. Returns the response format it carried. */
async function saveAndReadSent(page: Page, api: Api) {
  const since = mark(api);
  await saveConfig(page).click();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  const patches = callsTo(api, agentPatch, since);
  expect(patches.map(call => call.path), "one Config PATCH").toHaveLength(1);
  return (patches[0].body.llm_config as Json | undefined)?.response_format;
}
async function expectConfiguredFormat(page: Page, expected: "Valid JSON" | number) {
  await openSaved(page);
  await expect(format(page, expected === "Valid JSON" ? "Valid JSON" : "Defined fields")).toBeChecked();
  if (typeof expected === "number") {
    if (await preview(page).isVisible()) {
      const schema = JSON.parse(await preview(page).locator("code").innerText()) as { properties: Json };
      expect(Object.keys(schema.properties)).toHaveLength(expected);
    } else await expect(dialog(page).getByRole("group", { name: /^Field \d+$/ })).toHaveCount(expected);
  }
  await cancel(page).click();
  await expect(dialog(page)).toBeHidden();
}
const shows = (expected: "Valid JSON" | number) => (page: Page) => expectConfiguredFormat(page, expected);

// ================================================================================================
// P03.A — open, inspect and reopen
// ================================================================================================

test("sdk/config.agents.response.modal", async ({ page, context }) => {
  const warnings = acornWarnings(page), api = await openEdit(page, context), since = mark(api);
  await toggle(page).check();
    const launcher = editFormat(page);
    await expect(formatRow(page)).toHaveCount(0);
    await expect(launcher).toHaveAttribute("aria-haspopup", "dialog");
    await expect(launcher.locator("svg[data-acorn-button-icon]")).toBeVisible();
    await toggle(page).focus();
    await page.keyboard.press("Tab");
    await expect(launcher).toBeFocused();
    await launcher.press("Enter");
  // The form offers the two formats, starting from the parent draft (Valid JSON).
  await expect(dialog(page)).toBeVisible();
  await expect(format(page, "Valid JSON")).toBeChecked();
  await expect(format(page, "Defined fields")).not.toBeChecked();
  // Apply updates the Config draft.
  await format(page, "Defined fields").check();
  await addField(page, "summary");
  await applyEditor(page);
  await expectConfiguredFormat(page, 1);
  // Cancel leaves it unchanged.
  await openSaved(page);await format(page, "Valid JSON").check();
  await cancel(page).click();await expect(dialog(page)).toBeHidden();
  await expect(toggle(page)).toBeChecked();
  await expect(editFormat(page)).toBeFocused();
  await expectConfiguredFormat(page, 1);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.response.open.saved", async ({ browser }) => {
  const supported = defined({ summary: { type: "string", description: "One line" }, score: optional({ type: "number" }) }, "review");
  const cases: { saved: Json; check(page: Page): Promise<void> }[] = [
    { saved: validJson, async check(page) { await expect(format(page, "Valid JSON")).toBeChecked();await expect(schemaName(page)).toHaveCount(0); } },
    { saved: supported, async check(page) {
      await expect(format(page, "Defined fields")).toBeChecked();await expect(schemaName(page)).toHaveValue("review");
      await expect(fieldGroups(page)).toHaveCount(2);
      await expect(nameOf(page, "1")).toHaveValue("summary");await expect(descriptionOf(page, "1")).toHaveValue("One line");await expect(requiredOf(page, "1")).toBeChecked();
      await expect(nameOf(page, "2")).toHaveValue("score");await expect(typeOf(page, "2")).toContainText("Number");await expect(requiredOf(page, "2")).not.toBeChecked();
    } },
    { saved: advanced, async check(page) {
      // An advanced schema is placed in the read-only JSON view, with its exact content.
      await expect(format(page, "Defined fields")).toBeChecked();await expect(schemaName(page)).toHaveValue("contact");
      await expect(preview(page)).toBeVisible();await expect(jsonBox(page)).toHaveCount(0);await expect(fieldGroups(page)).toHaveCount(0);
      expect(JSON.parse(await preview(page).locator("code").innerText())).toEqual((advanced.json_schema as Json).schema);
      await expect(dialog(page)).toContainText("field builder can’t show");
    } },
  ];
  // Schemas the builder could show but would rewrite on Apply (the order of `required`, padded text,
  // an object with no `required`) open as read-only JSON instead, so a no-op Apply changes nothing.
  const rewritten: Json[] = [
    { type: "object", additionalProperties: false, properties: { a: { type: "string" }, b: { type: "string" } }, required: ["b", "a"] },
    object({ a: { type: "string", description: " padded " } }),
    object({ a: { type: "object", additionalProperties: false, properties: {} } }),
  ];
  for (const schema of rewritten) cases.push({ saved: schemaFormat(schema), async check(page) {
    await expect(preview(page)).toBeVisible();await expect(fieldGroups(page)).toHaveCount(0);
    expect(JSON.parse(await preview(page).locator("code").innerText())).toEqual(schema);
    await applyEditor(page);
    await expect(status(page, "No unsaved changes")).toBeVisible();
    await openSaved(page);
  } });
  for (const item of cases) {
    const { page, context } = await another(browser), warnings = acornWarnings(page);
    const api = await openEdit(page, context, item.saved), since = mark(api);
    await openSaved(page);await expect(dialog(page)).toBeVisible();
    await item.check(page);
    // Opening and closing never writes or changes the draft.
    await cancel(page).click();await expect(dialog(page)).toBeHidden();
    await expect(status(page, "No unsaved changes")).toBeVisible();
    expectNoWrites(api, since);expect(savedFormat(api)).toEqual(item.saved);
    expect(warnings).toEqual([]);
    await context.close();
  }
});

test("sdk/config.agents.response.reopen-draft", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);await addField(page, "summary");await applyEditor(page);
  // A new modal session starts from the applied parent draft.
  await openSaved(page);
  await expect(format(page, "Defined fields")).toBeChecked();await expect(nameOf(page, "1")).toHaveValue("summary");
  // Cancel discards only the unapplied edits.
  await nameOf(page, "1").fill("changed");await addField(page, "extra");
  await cancel(page).click();await expect(dialog(page)).toBeHidden();
  await openSaved(page);
  await expect(fieldGroups(page)).toHaveCount(1);await expect(nameOf(page, "1")).toHaveValue("summary");
  // So does dismissing with Escape.
  await nameOf(page, "1").fill("dismissed");
  await page.keyboard.press("Escape");await expect(dialog(page)).toBeHidden();
  await openSaved(page);await expect(nameOf(page, "1")).toHaveValue("summary");
  // Apply supplies the next parent draft.
  await nameOf(page, "1").fill("headline");await applyEditor(page);
  await openSaved(page);await expect(nameOf(page, "1")).toHaveValue("headline");
  await cancel(page).click();
  expectNoWrites(api, since);
});

test("sdk/config.agents.response.open.read-only", async ({ browser }) => {
  const cases = [
    { saved: null, summary: "" },
    { saved: validJson, summary: "Valid JSON" },
    { saved: defined({ summary: { type: "string" }, score: { type: "number" } }), summary: "2 defined fields: summary, score" },
    { saved: advanced, summary: "1 defined field: email" },
  ];
  for (const { saved, summary } of cases) {
    const { page, context } = await another(browser), warnings = acornWarnings(page);
    grantAccessToken(context, { scope: "openid profile email", permissions: ["agentflow:conversations"] });
    const api = await openEdit(page, context, saved, false), since = mark(api);
    await expect(formatRow(page)).toHaveCount(0);
    const before = await toggle(page).isChecked();
    expect(before).toBe(saved !== null);
    await expect(toggle(page)).toHaveAttribute("aria-readonly", "true");
    await toggle(page).click({ force: true });await toggle(page).press("Space");
    expect(await toggle(page).isChecked()).toBe(before);
    await expect(formatRow(page)).toHaveCount(0);
    await expect(editFormat(page)).toHaveCount(0);
    const view = section(page).getByRole("button", { name: "View response format", exact: true });
    await expect(view).toBeVisible();
    if (saved) {
      await view.press("Enter");
      await expect(dialog(page).getByText(summary, { exact: true })).toBeVisible();
      await expect(dialog(page).getByRole("button", { name: "Apply", exact: true })).toHaveCount(0);
      await expect(dialog(page).getByRole("radio")).toHaveCount(0);
      await cancel(page).click();
      await expect(view).toBeFocused();
    } else {
      await expect(view).toBeDisabled();
    }
    await expect(dialog(page)).toHaveCount(0);
    expectNoWrites(api, since);expect(warnings).toEqual([]);
    await context.close();
  }
});

// ================================================================================================
// P03.B — enable, format, schema name and fields
// ================================================================================================

test("sdk/config.agents.response.enable", async ({ page, context }) => {
  const warnings = acornWarnings(page), api = await openEdit(page, context, null, false), since = mark(api);
  await expectEditableOff(page);
  // On sets the draft to Valid JSON; nothing is sent until Config is saved.
  await toggle(page).scrollIntoViewIfNeeded();
  const track = (await toggle(page).boundingBox())!;
  const center = { x: track.x + track.width / 2, y: track.y + track.height / 2 };
  await page.mouse.click(center.x, center.y);
  await expect(toggle(page)).toBeChecked();
  await expect(editFormat(page)).toBeEnabled();
  await page.mouse.click(center.x, center.y);
  await expect(dialog(page)).toHaveCount(0);
  await expectEditableOff(page);
  await section(page).getByText("Require JSON responses", { exact: true }).click();
  await expect(toggle(page)).toBeChecked();
  await expectConfiguredFormat(page, "Valid JSON");await expect(editFormat(page)).toBeVisible();
  await expect(status(page, "Unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  await saveConfig(page).click();
  await expect(status(page, "Unsaved changes")).toHaveCount(0);
  const initialPatches = callsTo(api, agentPatch, since);
  expect(initialPatches).toHaveLength(1);
  expect((initialPatches[0].body.llm_config as Json).response_format).toEqual(validJson);
  await reloadAndReadBack(page, api, shows("Valid JSON"));
  expect(savedFormat(api)).toEqual(validJson);
  // Off removes the format: the save sends an explicit null.
  await enterAgentEdit(page);await expect(toggle(page)).toBeChecked();
  await toggle(page).uncheck();
  await expectEditableOff(page);
  expect(await saveAndReadSent(page, api)).toBeNull();
  await reloadAndReadBack(page, api, expectEditableOff);
  expect(savedFormat(api)).toBeUndefined();
  expect(warnings).toEqual([]);


});

test("p03/reversing an unsaved off switch restores the response schema", async ({ page, context }) => {
  const saved = defined({ summary: { type: "string" } });
  const api = await openEdit(page, context, saved, false), since = mark(api);

  await toggle(page).uncheck();
  await expect(editFormat(page)).toBeDisabled();
  await toggle(page).press("Space");
  await openSaved(page);
  await expect(nameOf(page, "1")).toHaveValue("summary");
  await cancel(page).click();
  await expect(status(page, "Unsaved changes")).toHaveCount(0);
  expectNoWrites(api, since);

  await openSaved(page);
  await nameOf(page, "1").fill("headline");
  await applyEditor(page);
  await toggle(page).uncheck();
  await toggle(page).check();
  await openSaved(page);
  await expect(nameOf(page, "1")).toHaveValue("headline");
  await cancel(page).click();
  let beforeSave = mark(api);
  await saveConfig(page).click();
  await expect(status(page, "Unsaved changes")).toHaveCount(0);
  expect(((await expectBody(api, `PATCH ${wirePaths.specialist}`, beforeSave)).llm_config as Json).response_format).toEqual(defined({ headline: { type: "string" } }));

  await toggle(page).uncheck();
  beforeSave = mark(api);
  await saveConfig(page).click();
  await expect(status(page, "Unsaved changes")).toHaveCount(0);
  expect(((await expectBody(api, `PATCH ${wirePaths.specialist}`, beforeSave)).llm_config as Json).response_format).toBeNull();
  await toggle(page).check();
  await expectConfiguredFormat(page, "Valid JSON");
});

test("sdk/config.agents.response.mode", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openEditor(page);
  await expect(schemaName(page)).toHaveCount(0);await expect(button(page, "Add field")).toHaveCount(0);
  // The mode changes locally.
  await format(page, "Defined fields").check();
  await expect(schemaName(page)).toBeVisible();await expect(button(page, "Add field")).toBeVisible();
  await addField(page, "summary");
  await expect(section(page).getByRole("switch", { name: "Require JSON responses", includeHidden: true })).toBeChecked();
  await format(page, "Valid JSON").check();
  await expect(schemaName(page)).toHaveCount(0);await expect(fieldGroups(page)).toHaveCount(0);
  // Switching back keeps the fields entered in this session.
  await format(page, "Defined fields").check();await expect(nameOf(page, "1")).toHaveValue("summary");
  // Cancel preserves the prior Config draft.
  await cancel(page).click();await expectConfiguredFormat(page, "Valid JSON");
  // Apply commits the selected format.
  await openSaved(page);await format(page, "Defined fields").check();await addField(page, "summary");await applyEditor(page);
  await expectConfiguredFormat(page, 1);
  await openSaved(page);await format(page, "Valid JSON").check();await applyEditor(page);
  await expectConfiguredFormat(page, "Valid JSON");
  expectNoWrites(api, since);
  expect(await saveAndReadSent(page, api)).toEqual(validJson);
});

test("sdk/config.agents.response.schema-name", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);await addField(page, "summary");
  // Invalid input stays in the modal with an error.
  for (const invalid of ["has space", "dots.are.out", "x".repeat(65)]) {
    await schemaName(page).fill(invalid);
    await expectRefused(page, /Schema name must be/);
    await expectInvalid(schemaName(page), /Schema name must be/);
    await expect(schemaName(page)).toHaveValue(invalid);
  }
  expectNoWrites(api, since);
  // A valid name is sent as entered.
  await schemaName(page).fill("order_summary-2");await applyEditor(page);
  expect(await saveAndReadSent(page, api)).toEqual(defined({ summary: { type: "string" } }, "order_summary-2"));
  // A blank name uses agent_response.
  await openSaved(page);await expect(schemaName(page)).toHaveValue("order_summary-2");
  await schemaName(page).fill("   ");await applyEditor(page);
  expect(await saveAndReadSent(page, api)).toEqual(defined({ summary: { type: "string" } }, "agent_response"));
  // 64 characters is the longest name accepted.
  await openSaved(page);await schemaName(page).fill("n".repeat(64));await applyEditor(page);
  expect(await saveAndReadSent(page, api)).toEqual(defined({ summary: { type: "string" } }, "n".repeat(64)));
  await reloadAndReadBack(page, api, shows(1));
  expect(savedFormat(api)).toEqual(defined({ summary: { type: "string" } }, "n".repeat(64)));
});

test("sdk/config.agents.response.fields", async ({ page, context }) => {
  const warnings = acornWarnings(page), api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  // Primitive, object and list structures, with nesting.
  await addField(page, "summary");await descriptionOf(page, "1").fill("One line");
  await addField(page, "score", "Number");
  await addField(page, "count", "Whole number");
  await addField(page, "done", "Yes/no");
  const details = await addField(page, "details", "Object");
  await addField(page, "note", "Text", details);
  const inner = await addField(page, "address", "Object", details);
  await addField(page, "city", "Text", inner);
  const tags = await addField(page, "tags", "List");
  await expect(itemTypeOf(page, tags)).toContainText("Text");
  const items = await addField(page, "items", "List");
  await pick(page, itemTypeOf(page, items), "Object");
  await addField(page, "id", "Whole number", items);
  // Edit and remove.
  await nameOf(page, "2").fill("rating");
  await removeField(page, "3").click();
  await expect(fieldGroups(page).filter({ has: page.getByRole("textbox", { name: "Name (required)", exact: true }) })).toHaveCount(10);
  await applyEditor(page);
  await expectConfiguredFormat(page, 6);
  expectNoWrites(api, since);
  const expected = defined({
    summary: { type: "string", description: "One line" }, rating: { type: "number" }, done: { type: "boolean" },
    details: object({ note: { type: "string" }, address: object({ city: { type: "string" } }) }),
    tags: { type: "array", items: { type: "string" } },
    items: { type: "array", items: object({ id: { type: "integer" } }) },
  });
  // The applied definition strictly matches the chosen fields.
  expect(await saveAndReadSent(page, api)).toEqual(expected);
  await reloadAndReadBack(page, api, shows(6));
  expect(savedFormat(api)).toEqual(expected);
  // Reopening shows the saved structure in the builder.
  await enterAgentEdit(page);await openSaved(page);
  await expect(nameOf(page, "4.2.1")).toHaveValue("city");await expect(itemTypeOf(page, "6")).toContainText("Object");await expect(typeOf(page, "6.1")).toContainText("Whole number");
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.response.optional", async ({ page, context }) => {
  const api = await openEdit(page, context);
  await openBuilder(page);
  await addField(page, "note");await addField(page, "owner", "Object");await addField(page, "name", "Text", "2");
  await expect(requiredOf(page, "1")).toBeChecked();
  await requiredOf(page, "1").uncheck();await requiredOf(page, "2").uncheck();
  // Preview keeps the field optional: it may return null, and stays listed as a property.
  const expected = object({ note: optional({ type: "string" }), owner: optional(object({ name: { type: "string" } })) });
  expect(await readPreview(page)).toEqual(expected);
  await expect(requiredOf(page, "1")).not.toBeChecked();
  // So do Apply and saving.
  await applyEditor(page);
  expect(await saveAndReadSent(page, api)).toEqual(schemaFormat(expected));
  await reloadAndReadBack(page, api, shows(2));
  // And reopening.
  await enterAgentEdit(page);await openSaved(page);
  await expect(requiredOf(page, "1")).not.toBeChecked();await expect(requiredOf(page, "2")).not.toBeChecked();await expect(requiredOf(page, "2.1")).toBeChecked();
});

test("sdk/config.agents.response.field-name", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  await addField(page, "first");await addField(page, "second");
  // The local name changes.
  await nameOf(page, "1").fill("title");
  expect(Object.keys((await readPreview(page)).properties as Json)).toEqual(["title", "second"]);
  // Blank and duplicate names in one object are rejected, including in a nested object.
  await nameOf(page, "2").fill("title");
  await expectRefused(page, /must be unique/);
  await nameOf(page, "2").fill("");
  await expectRefused(page, /Field 2 needs a name/);
  await nameOf(page, "2").fill("meta");await pick(page, typeOf(page, "2"), "Object");
  await addField(page, "id", "Text", "2");await addField(page, "id", "Text", "2");
  await expectRefused(page, /must be unique/);
  await nameOf(page, "2.2").fill(" ");
  await expectRefused(page, /Field 2\.2 needs a name/);
  await expect(section(page).getByRole("switch", { name: "Require JSON responses", includeHidden: true })).toBeChecked();
  // The same name in different objects is allowed.
  await nameOf(page, "2.2").fill("title");
  await applyEditor(page);
  await expectConfiguredFormat(page, 2);
  expectNoWrites(api, since);
  expect(await saveAndReadSent(page, api)).toEqual(defined({ title: { type: "string" }, meta: object({ id: { type: "string" }, title: { type: "string" } }) }));
});

test("sdk/config.agents.response.field-description", async ({ page, context }) => {
  const api = await openEdit(page, context);
  await openBuilder(page);
  await addField(page, "summary");
  await descriptionOf(page, "1").fill("What changed, in one line");
  // The description is kept whatever happens to the name, type and required state.
  await nameOf(page, "1").fill("headline");
  await pick(page, typeOf(page, "1"), "Number");await pick(page, typeOf(page, "1"), "List");await pick(page, typeOf(page, "1"), "Text");
  await requiredOf(page, "1").uncheck();
  await expect(descriptionOf(page, "1")).toHaveValue("What changed, in one line");
  await addField(page, "plain");
  await expect(descriptionOf(page, "2")).toHaveValue("");
  await applyEditor(page);
  // It is included when the schema is applied, and only where one was entered.
  const expected = defined({ headline: optional({ type: "string", description: "What changed, in one line" }), plain: { type: "string" } });
  expect(await saveAndReadSent(page, api)).toEqual(expected);
  await reloadAndReadBack(page, api, shows(2));
  await enterAgentEdit(page);await openSaved(page);
  await expect(descriptionOf(page, "1")).toHaveValue("What changed, in one line");
});

test("sdk/config.agents.response.field-type", async ({ page, context }) => {
  const warnings = acornWarnings(page), api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  await addField(page, "value");
  // Exactly the eight types are offered.
  expect(await choicesOf(page, typeOf(page, "1"), "Text")).toEqual(["Text", "Number", "Whole number", "Yes/no", "Single choice", "Multiple choice", "Object", "List"]);
  const primitives: [string, Json][] = [["Text", { type: "string" }], ["Number", { type: "number" }], ["Whole number", { type: "integer" }], ["Yes/no", { type: "boolean" }]];
  for (const [label, schema] of primitives) {
    await pick(page, typeOf(page, "1"), label);
    expect(await readPreview(page), label).toEqual(object({ value: schema }));
  }
  // Nullable rendering applies to every type.
  await requiredOf(page, "1").uncheck();
  expect(await readPreview(page)).toEqual(object({ value: optional({ type: "boolean" }) }));
  await requiredOf(page, "1").check();
  // Choices are kept in the field while another type is selected.
  await pick(page, typeOf(page, "1"), "Single choice");await addValues(page, "1", ["Open", "Closed"]);
  expect(await readPreview(page)).toEqual(object({ value: { type: "string", enum: ["Open", "Closed"] } }));
  await pick(page, typeOf(page, "1"), "Text");await expect(allowedValues(page, "1")).toHaveCount(0);
  await pick(page, typeOf(page, "1"), "Multiple choice");
  await expect(allowedValue(page, "1", 1)).toHaveValue("Open");await expect(allowedValue(page, "1", 2)).toHaveValue("Closed");
  expect(await readPreview(page)).toEqual(object({ value: { type: "array", items: { type: "string", enum: ["Open", "Closed"] } } }));
  // So are nested fields, for Object and for a List of objects.
  await pick(page, typeOf(page, "1"), "Object");await addField(page, "child", "Number", "1");
  expect(await readPreview(page)).toEqual(object({ value: object({ child: { type: "number" } }) }));
  await pick(page, typeOf(page, "1"), "Yes/no");await expect(field(page, "1.1")).toHaveCount(0);
  await pick(page, typeOf(page, "1"), "List");
  expect(await readPreview(page)).toEqual(object({ value: { type: "array", items: { type: "string" } } }));
  await pick(page, itemTypeOf(page, "1"), "Object");await expect(nameOf(page, "1.1")).toHaveValue("child");
  expect(await readPreview(page)).toEqual(object({ value: { type: "array", items: object({ child: { type: "number" } }) } }));
  await pick(page, typeOf(page, "1"), "Object");await expect(nameOf(page, "1.1")).toHaveValue("child");
  // Hidden data is not applied: only what the selected type uses.
  await pick(page, typeOf(page, "1"), "Text");
  await applyEditor(page);
  expectNoWrites(api, since);
  expect(await saveAndReadSent(page, api)).toEqual(defined({ value: { type: "string" } }));
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.response.list-item-type", async ({ page, context }) => {
  const api = await openEdit(page, context);
  await openBuilder(page);
  await addField(page, "rows", "List");
  // Only the five item types are offered.
  expect(await choicesOf(page, itemTypeOf(page, "1"), "Text")).toEqual(["Text", "Number", "Whole number", "Yes/no", "Object"]);
  await expect(button(page, "Add nested field to field 1")).toHaveCount(0);
  const items: [string, string][] = [["Number", "number"], ["Whole number", "integer"], ["Yes/no", "boolean"], ["Text", "string"]];
  for (const [label, type] of items) {
    await pick(page, itemTypeOf(page, "1"), label);
    expect(await readPreview(page), label).toEqual(object({ rows: { type: "array", items: { type } } }));
  }
  // Object exposes nested child fields.
  await pick(page, itemTypeOf(page, "1"), "Object");
  await expect(button(page, "Add nested field to field 1")).toBeVisible();
  await addField(page, "label", "Text", "1");await addField(page, "amount", "Number", "1");
  // A field that is not a List has no item type.
  await addField(page, "plain");await expect(itemTypeOf(page, "2")).toHaveCount(0);
  await removeField(page, "2").click();
  await applyEditor(page);
  const expected = defined({ rows: { type: "array", items: object({ label: { type: "string" }, amount: { type: "number" } }) } });
  expect(await saveAndReadSent(page, api)).toEqual(expected);
  await reloadAndReadBack(page, api, shows(1));
  expect(savedFormat(api)).toEqual(expected);
});

test("sdk/config.agents.response.field-add", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  await expect(fieldGroups(page)).toHaveCount(0);
  // One field is appended: required Text with an empty name and description.
  await button(page, "Add field").click();
  await expect(fieldGroups(page)).toHaveCount(1);
  await expect(nameOf(page, "1")).toHaveValue("");await expect(descriptionOf(page, "1")).toHaveValue("");
  await expect(typeOf(page, "1")).toContainText("Text");await expect(requiredOf(page, "1")).toBeChecked();
  await expect(nameOf(page, "1")).toBeFocused();
  // Adding another appends and leaves the first as it is.
  await nameOf(page, "1").fill("first");
  await button(page, "Add field").click();
  await expect(fieldGroups(page)).toHaveCount(2);
  await expect(nameOf(page, "1")).toHaveValue("first");await expect(nameOf(page, "2")).toHaveValue("");
  await nameOf(page, "2").fill("second");
  // A field keeps its identity: removing the one before it moves it up with its values.
  await removeField(page, "1").click();
  await expect(fieldGroups(page)).toHaveCount(1);await expect(nameOf(page, "1")).toHaveValue("second");
  // Add nested field appends one field to that object only.
  await pick(page, typeOf(page, "1"), "Object");
  await button(page, "Add nested field to field 1").click();
  await expect(nameOf(page, "1.1")).toHaveValue("");await expect(typeOf(page, "1.1")).toContainText("Text");await expect(requiredOf(page, "1.1")).toBeChecked();
  await expect(nameOf(page, "1.1")).toBeFocused();
  await button(page, "Add nested field to field 1").click();
  await expect(field(page, "1.2")).toBeVisible();await expect(field(page, "2")).toHaveCount(0);
  await cancel(page).click();
  expectNoWrites(api, since);
});

test("sdk/config.agents.response.field-remove", async ({ page, context }) => {
  const saved = defined({ summary: { type: "string" }, details: object({ note: { type: "string" }, more: object({ deep: { type: "boolean" } }) }), score: { type: "number" } });
  const api = await openEdit(page, context, saved), since = mark(api);
  await openSaved(page);
  await expect(fieldGroups(page)).toHaveCount(6);
  // Removing a field removes its nested children with it.
  await removeField(page, "2").click();
  await expect(fieldGroups(page)).toHaveCount(2);
  await expect(nameOf(page, "1")).toHaveValue("summary");await expect(nameOf(page, "2")).toHaveValue("score");
  await expect(field(page, "2.1")).toHaveCount(0);
  // Nothing saved changes until Apply and Config Save.
  expect(savedFormat(api)).toEqual(saved);
  await applyEditor(page);
  await expectConfiguredFormat(page, 2);
  expectNoWrites(api, since);expect(savedFormat(api)).toEqual(saved);
  const expected = defined({ summary: { type: "string" }, score: { type: "number" } });
  expect(await saveAndReadSent(page, api)).toEqual(expected);
  await reloadAndReadBack(page, api, shows(2));
  expect(savedFormat(api)).toEqual(expected);
});

// ================================================================================================
// P03.C — choices
// ================================================================================================

test("sdk/config.agents.response.choices", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  await addField(page, "status", "Single choice");await addValues(page, "1", ["Open", "Closed, for now"]);
  await addField(page, "labels", "Multiple choice");await addValues(page, "2", ["a", "b", "c"]);
  await button(page, "Remove allowed value 2 from field 2").click();
  await expect(allowedValues(page, "2")).toHaveCount(2);
  // Single choice returns one of the entered values; Multiple choice returns a list of them.
  const expected = object({ status: { type: "string", enum: ["Open", "Closed, for now"] }, labels: { type: "array", items: { type: "string", enum: ["a", "c"] } } });
  expect(await readPreview(page)).toEqual(expected);
  await applyEditor(page);
  await expectConfiguredFormat(page, 2);
  expectNoWrites(api, since);
  expect(await saveAndReadSent(page, api)).toEqual(schemaFormat(expected));
  await reloadAndReadBack(page, api, shows(2));
});

test("sdk/config.agents.response.invalid-choices", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  for (const [index, type] of ["Single choice", "Multiple choice"].entries()) {
    const path = await addField(page, `choice${index}`, type);
    // No choices.
    await expectRefused(page, new RegExp(`Field ${path} needs at least one allowed value`));
    await expectInvalid(typeOf(page, path), /needs at least one allowed value/);
    // A blank choice.
    await addValues(page, path, ["Open", "  "]);
    await expectRefused(page, /can’t be blank/);
    await expectInvalid(allowedValue(page, path, 2), /can’t be blank/);await expect(allowedValue(page, path, 1)).not.toHaveAttribute("aria-invalid", "true");
    // A duplicate choice, compared after trimming.
    await allowedValue(page, path, 2).fill(" Open ");
    await expectRefused(page, /must be unique/);
    await expectInvalid(allowedValue(page, path, 2), /must be unique/);
    await expect(allowedValue(page, path, 2)).toHaveValue(" Open ");
    await allowedValue(page, path, 2).fill("Closed");
  }
  expectNoWrites(api, since);
  // Once every choice is valid, Apply goes through.
  await applyEditor(page);
  await expectConfiguredFormat(page, 2);
});

test("sdk/config.agents.response.choice-add", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  await addField(page, "status", "Single choice");await addField(page, "tags", "Multiple choice");
  await expect(allowedValues(page, "1")).toHaveCount(0);
  // One blank input is appended to that field's list only.
  await button(page, "Add allowed value to field 1").click();
  await expect(allowedValues(page, "1")).toHaveCount(1);await expect(allowedValue(page, "1", 1)).toHaveValue("");
  await expect(allowedValue(page, "1", 1)).toBeFocused();
  await expect(allowedValues(page, "2")).toHaveCount(0);
  await allowedValue(page, "1", 1).fill("Open");
  await button(page, "Add allowed value to field 1").click();
  await expect(allowedValues(page, "1")).toHaveCount(2);
  await expect(allowedValue(page, "1", 1)).toHaveValue("Open");await expect(allowedValue(page, "1", 2)).toHaveValue("");
  await button(page, "Add allowed value to field 2").click();
  await expect(allowedValues(page, "2")).toHaveCount(1);await expect(allowedValues(page, "1")).toHaveCount(2);
  await cancel(page).click();
  expectNoWrites(api, since);
});

test("sdk/config.agents.response.choice-edit", async ({ page, context }) => {
  const saved = defined({ status: { type: "string", enum: ["Open", "Closed"] }, tags: { type: "array", items: { type: "string", enum: ["a", "b"] } } });
  const api = await openEdit(page, context, saved), since = mark(api);
  await openSaved(page);
  await expect(allowedValue(page, "1", 2)).toHaveValue("Closed");
  // Only that option's text changes.
  await allowedValue(page, "1", 2).fill("Resolved");
  await expect(allowedValue(page, "1", 1)).toHaveValue("Open");await expect(allowedValue(page, "2", 1)).toHaveValue("a");await expect(allowedValue(page, "2", 2)).toHaveValue("b");
  // Blank or duplicate trimmed choices prevent Apply.
  await allowedValue(page, "1", 2).fill("");
  await expectRefused(page, /can’t be blank/);
  await allowedValue(page, "1", 2).fill("Open  ");
  await expectRefused(page, /must be unique/);
  expectNoWrites(api, since);expect(savedFormat(api)).toEqual(saved);
  await allowedValue(page, "1", 2).fill("Resolved");
  await applyEditor(page);
  const expected = defined({ status: { type: "string", enum: ["Open", "Resolved"] }, tags: { type: "array", items: { type: "string", enum: ["a", "b"] } } });
  expect(await saveAndReadSent(page, api)).toEqual(expected);
  await reloadAndReadBack(page, api, shows(2));
  expect(savedFormat(api)).toEqual(expected);
});

test("sdk/config.agents.response.choice-remove", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  await addField(page, "status", "Single choice");await addValues(page, "1", ["Open", "Closed", "Parked"]);
  // That option is removed; the others keep their values and move up.
  await button(page, "Remove allowed value 1 from field 1").click();
  await expect(allowedValues(page, "1")).toHaveCount(2);
  await expect(allowedValue(page, "1", 1)).toHaveValue("Closed");await expect(allowedValue(page, "1", 2)).toHaveValue("Parked");
  expect(await readPreview(page)).toEqual(object({ status: { type: "string", enum: ["Closed", "Parked"] } }));
  // An empty option list remains invalid.
  await button(page, "Remove allowed value 2 from field 1").click();await button(page, "Remove allowed value 1 from field 1").click();
  await expect(allowedValues(page, "1")).toHaveCount(0);
  await expectRefused(page, /Field 1 needs at least one allowed value/);
  await expect(section(page).getByRole("switch", { name: "Require JSON responses", includeHidden: true })).toBeChecked();
  expectNoWrites(api, since);
});

// ================================================================================================
// P03.D — JSON view, JSON editing and returning to the builder
// ================================================================================================

test("sdk/config.agents.response.view-json", async ({ page, context }) => {
  const warnings = acornWarnings(page), api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  await addField(page, "summary");await descriptionOf(page, "1").fill("One line");await addField(page, "score", "Number");
  await button(page, "View as JSON").click();
  // The preview shows the schema and cannot be edited.
  await expect(preview(page)).toBeVisible();
  expect(JSON.parse(await preview(page).locator("code").innerText())).toEqual(object({ summary: { type: "string", description: "One line" }, score: { type: "number" } }));
  await expect(jsonBox(page)).toHaveCount(0);await expect(preview(page).getByRole("textbox")).toHaveCount(0);
  await expect(fieldGroups(page)).toHaveCount(0);await expect(button(page, "View as JSON")).toHaveCount(0);
  // Switching back keeps the current fields, with no confirmation.
  await button(page, "Back to field builder").click();
  await expect(confirmReset(page)).toHaveCount(0);
  await expect(fieldGroups(page)).toHaveCount(2);
  await expect(nameOf(page, "1")).toHaveValue("summary");await expect(descriptionOf(page, "1")).toHaveValue("One line");await expect(typeOf(page, "2")).toContainText("Number");
  // Applying from the preview applies the fields.
  await button(page, "View as JSON").click();await applyEditor(page);
  await expectConfiguredFormat(page, 2);
  expectNoWrites(api, since);expect(warnings).toEqual([]);
});

test("sdk/config.agents.response.edit-json", async ({ page, context }) => {
  const warnings = acornWarnings(page), api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);await addField(page, "summary");
  await button(page, "Edit JSON").click();
  // A confirmation explains that JSON editing is a separate editor.
  await expect(confirmEdit(page)).toBeVisible();
  await expect(confirmEdit(page)).toContainText("separate from the field builder");
  // Canceling keeps the current editor.
  await confirmEdit(page).getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(confirmEdit(page)).toBeHidden();
  await expect(dialog(page)).toBeVisible();await expect(nameOf(page, "1")).toHaveValue("summary");await expect(jsonBox(page)).toHaveCount(0);
  // Confirming opens editable JSON.
  await button(page, "Edit JSON").click();
  await confirmEdit(page).getByRole("button", { name: "Edit JSON directly", exact: true }).click();
  await expect(confirmEdit(page)).toBeHidden();
  await expect(jsonBox(page)).toBeEditable();await expect(fieldGroups(page)).toHaveCount(0);
  await expect(button(page, "Edit JSON")).toHaveCount(0);
  const edited = object({ email: { type: "string", format: "email" } });
  await jsonBox(page).fill(JSON.stringify(edited));
  await applyEditor(page);
  expectNoWrites(api, since);
  expect(await saveAndReadSent(page, api)).toEqual(schemaFormat(edited));
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.response.edit-json.confirm", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);await addField(page, "summary");await addField(page, "score", "Number");
  const schema = object({ summary: { type: "string" }, score: { type: "number" } });
  await openJson(page);
  // The same schema text becomes editable.
  expect(JSON.parse(await jsonBox(page).inputValue())).toEqual(schema);
  // The builder snapshot is still there: unchanged JSON returns to the fields with no reset.
  await button(page, "Back to field builder").click();
  await expect(confirmReset(page)).toHaveCount(0);
  await expect(fieldGroups(page)).toHaveCount(2);await expect(nameOf(page, "2")).toHaveValue("score");
  // Changed JSON differs from the snapshot, so returning asks first.
  await openJson(page);
  await jsonBox(page).fill(JSON.stringify(object({ other: { type: "string" } })));
  await button(page, "Back to field builder").click();
  await expect(confirmReset(page)).toBeVisible();
  await confirmReset(page).getByRole("button", { name: "Keep editing JSON", exact: true }).click();
  // The read-only view can also move to editing, keeping its text.
  await cancel(page).click();await openSaved(page);await format(page, "Defined fields").check();await addField(page, "summary");
  await button(page, "View as JSON").click();await openJson(page);
  expect(JSON.parse(await jsonBox(page).inputValue())).toEqual(object({ summary: { type: "string" } }));
  expectNoWrites(api, since);
});

test("sdk/config.agents.response.edit-json.cancel", async ({ browser }) => {
  // From the field builder.
  const first = await another(browser), api = await openEdit(first.page, first.context), since = mark(api);
  await openBuilder(first.page);await addField(first.page, "summary");
  await button(first.page, "Edit JSON").click();
  await confirmEdit(first.page).getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(confirmEdit(first.page)).toBeHidden();
  await expect(nameOf(first.page, "1")).toHaveValue("summary");await expect(jsonBox(first.page)).toHaveCount(0);await expect(preview(first.page)).toHaveCount(0);
  // From the read-only view of the builder's fields: Escape cancels too.
  await button(first.page, "View as JSON").click();
  await button(first.page, "Edit JSON").click();
  await first.page.keyboard.press("Escape");
  await expect(confirmEdit(first.page)).toBeHidden();
  await expect(dialog(first.page)).toBeVisible();await expect(preview(first.page)).toBeVisible();await expect(jsonBox(first.page)).toHaveCount(0);
  await button(first.page, "Back to field builder").click();await expect(nameOf(first.page, "1")).toHaveValue("summary");
  expectNoWrites(api, since);
  await first.context.close();
  // From the read-only view of an advanced saved schema.
  const second = await another(browser), saved = await openEdit(second.page, second.context, advanced), start = mark(saved);
  await openSaved(second.page);await expect(preview(second.page)).toBeVisible();
  await button(second.page, "Edit JSON").click();
  await confirmEdit(second.page).getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(preview(second.page)).toBeVisible();await expect(jsonBox(second.page)).toHaveCount(0);
  expect(JSON.parse(await preview(second.page).locator("code").innerText())).toEqual((advanced.json_schema as Json).schema);
  await cancel(second.page).click();
  await expect(status(second.page, "No unsaved changes")).toBeVisible();
  expectNoWrites(saved, start);
  await second.context.close();
});

test("sdk/config.agents.response.advanced", async ({ page, context }) => {
  const warnings = acornWarnings(page), api = await openEdit(page, context, advanced), since = mark(api);
  await openSaved(page);
  // Features the builder cannot show open as read-only JSON.
  await expect(preview(page)).toBeVisible();await expect(jsonBox(page)).toHaveCount(0);await expect(fieldGroups(page)).toHaveCount(0);
  await expect(dialog(page)).toContainText("field builder can’t show");
  await expect(button(page, "View as JSON")).toHaveCount(0);
  // Applying it keeps the original definition: nothing changed, so nothing is unsaved.
  await applyEditor(page);
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api, since);
  // Renaming the schema keeps the definition itself intact.
  await openSaved(page);await schemaName(page).fill("contact_card");await applyEditor(page);
  expect(await saveAndReadSent(page, api)).toEqual(schemaFormat((advanced.json_schema as Json).schema as Json, "contact_card"));
  await reloadAndReadBack(page, api, shows(1));
  expect(savedFormat(api)).toEqual(schemaFormat((advanced.json_schema as Json).schema as Json, "contact_card"));
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.response.reset-builder", async ({ browser }) => {
  // After opening an advanced schema.
  const first = await another(browser), api = await openEdit(first.page, first.context, advanced), since = mark(api);
  await openSaved(first.page);await expect(preview(first.page)).toBeVisible();
  await button(first.page, "Back to field builder").click();
  await expect(confirmReset(first.page)).toBeVisible();
  // The confirmation says what is discarded and that the saved format is not changed by it.
  await expect(confirmReset(first.page)).toContainText("empty field builder");
  await expect(confirmReset(first.page)).toContainText("only after you apply and save");
  // Keeping the JSON preserves it.
  await confirmReset(first.page).getByRole("button", { name: "Keep editing JSON", exact: true }).click();
  await expect(confirmReset(first.page)).toBeHidden();
  expect(JSON.parse(await preview(first.page).locator("code").innerText())).toEqual((advanced.json_schema as Json).schema);
  // Resetting changes nothing saved: not on reset, and not until Apply and saving Config.
  await button(first.page, "Back to field builder").click();
  await confirmReset(first.page).getByRole("button", { name: "Reset and switch", exact: true }).click();
  await expect(button(first.page, "Add field")).toBeVisible();
  expectNoWrites(api, since);expect(savedFormat(api)).toEqual(advanced);
  await addField(first.page, "summary");await applyEditor(first.page);
  expectNoWrites(api, since);expect(savedFormat(api)).toEqual(advanced);
  expect(await saveAndReadSent(first.page, api)).toEqual(defined({ summary: { type: "string" } }, "contact"));
  await reloadAndReadBack(first.page, api, shows(1));
  expect(savedFormat(api)).toEqual(defined({ summary: { type: "string" } }, "contact"));
  await first.context.close();
  // After changing JSON.
  const second = await another(browser), created = await openEdit(second.page, second.context), start = mark(created);
  await openBuilder(second.page);await addField(second.page, "summary");await openJson(second.page);
  await jsonBox(second.page).fill(JSON.stringify(object({ other: { type: "string" } })));
  await button(second.page, "Back to field builder").click();
  await expect(confirmReset(second.page)).toBeVisible();
  await confirmReset(second.page).getByRole("button", { name: "Keep editing JSON", exact: true }).click();
  expect(JSON.parse(await jsonBox(second.page).inputValue())).toEqual(object({ other: { type: "string" } }));
  expectNoWrites(created, start);
  await second.context.close();
});

test("sdk/config.agents.response.reset-builder.confirm", async ({ browser }) => {
  // An advanced schema was opened.
  const first = await another(browser), warnings = acornWarnings(first.page), api = await openEdit(first.page, first.context, advanced), since = mark(api);
  await openSaved(first.page);
  await button(first.page, "Back to field builder").click();
  await confirmReset(first.page).getByRole("button", { name: "Reset and switch", exact: true }).click();
  await expect(confirmReset(first.page)).toBeHidden();
  // An empty field builder; the JSON is gone from the modal.
  await expect(button(first.page, "Add field")).toBeVisible();
  await expect(fieldGroups(first.page)).toHaveCount(0);await expect(preview(first.page)).toHaveCount(0);await expect(jsonBox(first.page)).toHaveCount(0);
  await expect(schemaName(first.page)).toHaveValue("contact");
  // The parent draft is unchanged until Apply; an empty builder cannot be applied.
  await expectRefused(first.page, /Add at least one field/);
  await cancel(first.page).click();
  await expect(status(first.page, "No unsaved changes")).toBeVisible();
  await openSaved(first.page);await expect(preview(first.page)).toBeVisible();
  expectNoWrites(api, since);expect(savedFormat(api)).toEqual(advanced);expect(warnings).toEqual([]);
  await first.context.close();
  // JSON was changed after leaving the builder: the earlier fields are discarded too.
  const second = await another(browser), created = await openEdit(second.page, second.context), start = mark(created);
  await openBuilder(second.page);await addField(second.page, "summary");await openJson(second.page);
  await jsonBox(second.page).fill("{ not json");
  await button(second.page, "Back to field builder").click();
  await confirmReset(second.page).getByRole("button", { name: "Reset and switch", exact: true }).click();
  await expect(fieldGroups(second.page)).toHaveCount(0);await expect(jsonBox(second.page)).toHaveCount(0);
  await expect(section(second.page).getByRole("switch", { name: "Require JSON responses", includeHidden: true })).toBeChecked();
  expectNoWrites(created, start);
  await second.context.close();
});

test("sdk/config.agents.response.reset-builder.cancel", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);await addField(page, "summary");await openJson(page);
  const text = `{ "type": "object", "properties": { "half": `;
  await jsonBox(page).fill(text);
  await button(page, "Back to field builder").click();
  await confirmReset(page).getByRole("button", { name: "Keep editing JSON", exact: true }).click();
  await expect(confirmReset(page)).toBeHidden();
  // The JSON text and the editor mode are preserved, even when the text is not valid JSON.
  await expect(jsonBox(page)).toHaveValue(text);await expect(jsonBox(page)).toBeEditable();await expect(fieldGroups(page)).toHaveCount(0);
  // Escape keeps the JSON as well.
  await button(page, "Back to field builder").click();await expect(confirmReset(page)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(confirmReset(page)).toBeHidden();await expect(dialog(page)).toBeVisible();await expect(jsonBox(page)).toHaveValue(text);
  // Parent Config is unchanged.
  await expect(section(page).getByRole("switch", { name: "Require JSON responses", includeHidden: true })).toBeChecked();
  expectNoWrites(api, since);
});

// ================================================================================================
// P03.E — validation
// ================================================================================================

test("sdk/config.agents.response.invalid-names", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  // Blank, including whitespace only.
  await addField(page, "summary");await button(page, "Add field").click();
  await expectRefused(page, /Field 2 needs a name/);
  await nameOf(page, "2").fill("   ");
  await expectRefused(page, /Field 2 needs a name/);
  // Duplicate, compared after trimming.
  await nameOf(page, "2").fill("summary");
  await expectRefused(page, /must be unique/);
  // The problem is on the field it is about, which takes focus; the first field is not marked.
  await expectInvalid(nameOf(page, "2"), /must be unique.*“summary”/);await expect(nameOf(page, "2")).toBeFocused();
  await expect(nameOf(page, "1")).not.toHaveAttribute("aria-invalid", "true");
  await nameOf(page, "2").fill("  summary ");
  await expectRefused(page, /must be unique/);
  // Nested fields: blank and duplicate.
  await nameOf(page, "2").fill("details");await pick(page, typeOf(page, "2"), "Object");
  await button(page, "Add nested field to field 2").click();
  await expectRefused(page, /Field 2\.1 needs a name/);
  await nameOf(page, "2.1").fill("note");await addField(page, "note", "Text", "2");
  await expectRefused(page, /must be unique/);
  // And inside a list of objects.
  await nameOf(page, "2.2").fill("rows");await pick(page, typeOf(page, "2.2"), "List");await pick(page, itemTypeOf(page, "2.2"), "Object");
  await button(page, "Add nested field to field 2.2").click();
  await expectRefused(page, /Field 2\.2\.1 needs a name/);
  // Every problem is reported at once, each on its own field, and the alert counts them.
  await button(page, "Add field").click();
  await apply(page).click();
  await expectInvalid(nameOf(page, "2.2.1"), /Field 2\.2\.1 needs a name/);await expectInvalid(nameOf(page, "3"), /Field 3 needs a name/);
  await expect(alert(page)).toContainText("Fix the 2 highlighted fields");
  // A problem inside a collapsed field opens that field; fixing one field leaves the other marked.
  await button(page, "Collapse all fields").click();await expect(fieldGroups(page)).toHaveCount(0);
  await apply(page).click();
  await expect(nameOf(page, "2.2.1")).toBeFocused();
  await nameOf(page, "2.2.1").fill("cell");
  await expect(alert(page)).toHaveCount(0);await expect(nameOf(page, "2.2.1")).not.toHaveAttribute("aria-invalid", "true");await expectInvalid(nameOf(page, "3"), /Field 3 needs a name/);
  await removeField(page, "3").click();
  // No partial change reached the parent draft.
  await expect(section(page).getByRole("switch", { name: "Require JSON responses", includeHidden: true })).toBeChecked();
  await cancel(page).click();await expectConfiguredFormat(page, "Valid JSON");
  expectNoWrites(api, since);
  // A trimmed name is what is applied.
  await openSaved(page);await format(page, "Defined fields").check();await addField(page, "  padded  ");await applyEditor(page);
  expect(await saveAndReadSent(page, api)).toEqual(defined({ padded: { type: "string" } }));
});

test("sdk/config.agents.response.empty", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  await expect(dialog(page)).toContainText("Add the fields the agent should return.");
  // An empty builder cannot be applied.
  await expectRefused(page, /Add at least one field/);
  // Not even after viewing its JSON.
  await button(page, "View as JSON").click();
  await expect(preview(page)).toBeVisible();
  expect(JSON.parse(await preview(page).locator("code").innerText())).toEqual(object({}));
  await expectRefused(page, /Add at least one field/);
  await expect(section(page).getByRole("switch", { name: "Require JSON responses", includeHidden: true })).toBeChecked();
  // Adding a field unblocks Apply.
  await button(page, "Back to field builder").click();
  await addField(page, "summary");await expect(alert(page)).toHaveCount(0);
  await applyEditor(page);
  await expectConfiguredFormat(page, 1);
  expectNoWrites(api, since);
});

test("sdk/config.agents.response.incomplete", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);
  await expect(button(page, "View as JSON")).toBeEnabled();await expect(button(page, "Edit JSON")).toBeEnabled();
  const cases: [string, () => Promise<void>, RegExp, () => Promise<void>][] = [
    ["blank name", async () => { await button(page, "Add field").click(); }, /Field 1 needs a name/, async () => { await nameOf(page, "1").fill("status"); }],
    ["no choices", async () => { await pick(page, typeOf(page, "1"), "Single choice"); }, /Field 1 needs at least one allowed value/, async () => { await addValues(page, "1", ["Open"]); }],
    ["duplicate name", async () => { await addField(page, "status"); }, /must be unique/, async () => { await nameOf(page, "2").fill("other"); }],
  ];
  for (const [label, breakIt, reason, fixIt] of cases) {
    await breakIt();
    // Viewing or editing JSON is disabled, with the reason.
    await expect(button(page, "View as JSON"), label).toBeDisabled();await expect(button(page, "Edit JSON"), label).toBeDisabled();
    await expect(dialog(page)).toContainText(reason);
    await expect(button(page, "View as JSON")).toHaveAccessibleDescription(reason);
    // Until the incomplete field is fixed.
    await fixIt();
    await expect(button(page, "View as JSON"), label).toBeEnabled();await expect(button(page, "Edit JSON"), label).toBeEnabled();
    await expect(dialog(page)).not.toContainText(reason);
  }
  await cancel(page).click();
  expectNoWrites(api, since);
});

test("sdk/config.agents.response.invalid-json", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);await addField(page, "summary");await openJson(page);
  const cases: [string, RegExp][] = [
    ["{", /valid JSON/],
    ["", /valid JSON/],
    ["[]", /must be a JSON object/],
    ["\"text\"", /must be a JSON object/],
    ["null", /must be a JSON object/],
    // An object that does not define a response structure.
    ["{}", /type.*object/],
    [JSON.stringify({ type: "string" }), /type.*object/],
    [JSON.stringify({ type: "object", properties: { a: { type: "string" } } }), /required/],
    [JSON.stringify({ type: "object", properties: { a: { type: "string" } }, required: ["a"] }), /additionalProperties/],
    [JSON.stringify({ type: "object", properties: {}, required: [], additionalProperties: false }), /at least one field/],
  ];
  for (const [text, reason] of cases) {
    await jsonBox(page).fill(text);
    await expectRefused(page, reason);
    await expectInvalid(jsonBox(page), reason);
    // The form stays open with the entered JSON.
    await expect(jsonBox(page)).toHaveValue(text);
    // Editing again clears the earlier error.
    await jsonBox(page).fill(`${text} `);await expect(alert(page)).toHaveCount(0);
  }
  await expect(section(page).getByRole("switch", { name: "Require JSON responses", includeHidden: true })).toBeChecked();
  expectNoWrites(api, since);
});

test("sdk/config.agents.response.invalid-schema", async ({ page, context }) => {
  const api = await openEdit(page, context, defined({ summary: { type: "string" } })), since = mark(api);
  await openSaved(page);await openJson(page);
  const wrap = (property: Json, extra: Json = {}) => JSON.stringify({ ...object({ a: property }), ...extra });
  let deep: Json = { type: "string" };
  for (let level = 0; level < 9; level++) deep = { anyOf: [deep] };
  let deepest: Json = { type: "string" };
  for (let level = 0; level < 8; level++) deepest = { anyOf: [deepest] };
  const many = (count: number) => Array.from({ length: count }, (_, index) => `v${index}`);
  const wide = (count: number) => JSON.stringify(object(Object.fromEntries(Array.from({ length: count }, (_, index) => [`p${index}`, { type: "string" }]))));
  const cases: [string, string, RegExp][] = [
    // Unsupported constraints.
    ["keyword", wrap({ type: "string", minLength: 1 }), /minLength.*supported/],
    ["composition", wrap({ type: "string", allOf: [{ type: "string" }] }), /allOf.*supported/],
    ["regex", wrap({ type: "string", pattern: "^a" }), /regex/],
    ["format", wrap({ type: "string", format: "uri" }), /format/],
    ["format on a number", wrap({ type: "number", format: "date" }), /format/],
    ["optional property", JSON.stringify({ type: "object", properties: { a: { type: "string" }, b: { type: "string" } }, required: ["a"], additionalProperties: false }), /required.*every property/],
    ["open object", wrap({ type: "object", properties: { b: { type: "string" } }, required: ["b"] }), /additionalProperties/],
    ["list without items", wrap({ type: "array" }), /items is required/],
    ["items without a list", wrap({ type: "string", items: { type: "string" } }), /items needs the type/],
    ["negative count", wrap({ type: "array", items: { type: "string" }, minItems: -1 }), /minItems must be a whole number/],
    ["zero multiple", wrap({ type: "number", multipleOf: 0 }), /multipleOf must be greater than 0/],
    ["boolean subschema", JSON.stringify({ type: "object", properties: { a: true }, required: ["a"], additionalProperties: false }), /a.*JSON Schema object/],
    ["unknown type", wrap({ type: "text" }), /type/],
    // Unresolved references.
    ["missing definition", wrap({ $ref: "#/$defs/answer" }), /\$ref.*resolve/],
    ["external reference", wrap({ $ref: "https://example.com/schema.json" }), /\$ref.*resolve/],
    // Nesting and size.
    ["depth", wrap(deep), /nesting depth of 10/],
    ["enum count", wrap({ type: "string", enum: many(1001) }), /1,?000 enum values/],
    ["large enum text", wrap({ type: "string", enum: many(251).map(value => value.padEnd(70, "x")) }), /15,?000/],
    ["property count", wide(5001), /5,?000 properties/],
    ["text size", wrap({ type: "string", enum: many(200).map(value => value.padEnd(700, "x")) }), /120,?000 characters/],
  ];
  for (const [label, text, reason] of cases) {
    await jsonBox(page).fill(text);
    await apply(page).click();
    await expect(refusal(page), label).toBeVisible();await expect(alert(page), label).toHaveCount(0);
    await expect(jsonBox(page), label).toHaveAccessibleDescription(reason);
    await expect(dialog(page), label).toBeVisible();
  }
  // An invalid schema name blocks an otherwise valid schema.
  await jsonBox(page).fill(wrap({ $ref: "#/$defs/answer" }, { $defs: { answer: { type: "string" } } }));
  await schemaName(page).fill("bad name!");
  await expectRefused(page, /Schema name must be/);
  await schemaName(page).fill("n".repeat(65));
  await expectRefused(page, /Schema name must be/);
  // Nothing invalid was applied.
  await expect(status(page, "No unsaved changes")).toBeVisible();
  expectNoWrites(api, since);expect(savedFormat(api)).toEqual(defined({ summary: { type: "string" } }));
  // The supported boundaries apply: a resolved reference, depth 10, 1,000 enum values and a 64-character name.
  const boundary = { ...object({ a: { $ref: "#/$defs/answer" }, self: { $ref: "#" }, deep: deepest, pick: { type: "string", enum: many(1000) } }), $defs: { answer: { type: "string" } } };
  await jsonBox(page).fill(JSON.stringify(boundary));await schemaName(page).fill("n".repeat(64));
  await applyEditor(page);
  expect(await saveAndReadSent(page, api)).toEqual(schemaFormat(boundary, "n".repeat(64)));
});

// ================================================================================================
// P03.F — Apply, Cancel and saving
// ================================================================================================

test("sdk/config.agents.response.apply", async ({ page, context }) => {
  // Edit: an unrelated Config change made before and kept after.
  const warnings = acornWarnings(page), api = await openEdit(page, context), since = mark(api);
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  await description.fill("Changed before applying");
  await openBuilder(page);await addField(page, "summary");
  await apply(page).click();
  // The parent draft is replaced and the modal closes, with no SDK mutation.
  await expect(dialog(page)).toBeHidden();
  await expectConfiguredFormat(page, 1);
  await expect(editFormat(page)).toBeFocused();
  expectNoWrites(api, since);expect(savedFormat(api)).toBeUndefined();
  // Unrelated Config changes remain, and both are saved by the one Config save.
  await expect(description).toHaveValue("Changed before applying");
  await expect(status(page, "Unsaved changes")).toBeVisible();
  const mid = mark(api);
  expect(await saveAndReadSent(page, api)).toEqual(defined({ summary: { type: "string" } }));
  expect(callsTo(api, agentPatch, mid)[0].body.description).toBe("Changed before applying");
  expect(warnings).toEqual([]);

});

test("sdk/config.agents.response.cancel", async ({ page, context }) => {
  const api = await openEdit(page, context), since = mark(api);
  await openBuilder(page);await addField(page, "summary");await applyEditor(page);
  const draftMark = mark(api);
  // Cancel: unapplied changes are discarded.
  await openSaved(page);
  await nameOf(page, "1").fill("renamed");await addField(page, "extra");await schemaName(page).fill("other");
  await cancel(page).click();await expect(dialog(page)).toBeHidden();
  await expectConfiguredFormat(page, 1);
  await expect(editFormat(page)).toBeFocused();
  // Dismiss with Escape, from the JSON editor as well.
  await openSaved(page);await openJson(page);await jsonBox(page).fill("{}");
  await page.keyboard.press("Escape");await expect(dialog(page)).toBeHidden();
  await expectConfiguredFormat(page, 1);
  // A refused Apply followed by Cancel leaves the draft alone too.
  await openSaved(page);await nameOf(page, "1").fill("");
  await expectRefused(page, /Field 1 needs a name/);
  await cancel(page).click();
  // The previous Config draft is what the next session, and the save, see.
  await openSaved(page);
  await expect(schemaName(page)).toHaveValue("agent_response");await expect(fieldGroups(page)).toHaveCount(1);await expect(nameOf(page, "1")).toHaveValue("summary");
  await cancel(page).click();
  expectNoWrites(api, since);expect(mark(api) - draftMark, "the editor reads nothing").toBe(0);
  const sent = await saveAndReadSent(page, api);
  expect(sent).toEqual(defined({ summary: { type: "string" } }));
});

async function draftSchema(page: Page) {
  await openBuilder(page);await schemaName(page).fill("review");
  await addField(page, "summary");await addField(page, "score", "Number");await requiredOf(page, "2").uncheck();
  await applyEditor(page);
}

test("sdk/config.agents.response.save-confirm", async ({ browser }) => {
  const schema = defined({ summary: { type: "string" }, score: optional({ type: "number" }) }, "review");
  // Confirmed: the selected schema is persisted and verified by a saved read.
  const first = await another(browser), api = await openEdit(first.page, first.context);
  await draftSchema(first.page);
  // While the save is pending the setting cannot be changed or its editor opened, so nothing is activated twice.
  const pending = api.hold(agentPatch);
  let since = mark(api);
  await saveConfig(first.page).click();await pending.held;
  await expect(toggle(first.page)).toBeDisabled();await expect(editFormat(first.page)).toBeDisabled();
  await toggle(first.page).click({ force: true });await editFormat(first.page).click({ force: true });
  await expect(dialog(first.page)).toHaveCount(0);
  pending.release();
  await expect(status(first.page, "No unsaved changes")).toBeVisible();
  await expect(toggle(first.page)).toBeChecked();await expect(toggle(first.page)).toBeEnabled();
  expect(callsTo(api, agentPatch, since)).toHaveLength(1);
  expect((callsTo(api, agentPatch, since)[0].body.llm_config as Json).response_format).toEqual(schema);
  // Change one more thing so the next save has a write to confirm.
  await openSaved(first.page);await schemaName(first.page).fill("review2");await applyEditor(first.page);
  since = mark(api);
  expect(await saveAndReadSent(first.page, api)).toEqual({ ...schema, json_schema: { ...schema.json_schema, name: "review2" } });
  await openSaved(first.page);await schemaName(first.page).fill("review");await applyEditor(first.page);
  since = mark(api);
  expect(await saveAndReadSent(first.page, api)).toEqual(schema);
  expect(callsTo(api, configRead, since).length, "a confirming read follows the write").toBeGreaterThan(0);
  await expect(first.page.getByText("Changes saved and confirmed by AgentFlow.", { exact: true })).toBeVisible();
  await reloadAndReadBack(first.page, api, shows(2));
  expect(savedFormat(api)).toEqual(schema);
  // Confirmed: disabling persists a null reset.
  await enterAgentEdit(first.page);await toggle(first.page).uncheck();
  expect(await saveAndReadSent(first.page, api)).toBeNull();
  await reloadAndReadBack(first.page, api, expectEditableOff);
  expect(savedFormat(api)).toBeUndefined();
  await first.context.close();
});

test("p03/a rejected response format save retains its draft for an explicit retry", async ({ browser }) => {
  const schema = defined({ summary: { type: "string" }, score: optional({ type: "number" }) }, "review");

  // Rejected: Core refuses the write. Nothing is saved, nothing claims success, and the draft is kept.
  const second = await another(browser), refused = await openEdit(second.page, second.context);
  await draftSchema(second.page);
  refused.failures.set(`PATCH ${wirePaths.specialist}`, 422);
  let start = mark(refused);
  await saveConfig(second.page).click();
  await expect(main(second.page).getByRole("alert").filter({ hasText: "Couldn’t save changes. Your unsaved changes are still available." })).toBeVisible();
  await expect(status(second.page, "Unsaved changes")).toBeVisible();
  await expectConfiguredFormat(second.page, 2);
  expect(callsTo(refused, agentPatch, start)).toHaveLength(1);expect(savedFormat(refused)).toBeUndefined();
  // The same draft can be sent again once the write is accepted.
  refused.failures.delete(`PATCH ${wirePaths.specialist}`);
  expect(await saveAndReadSent(second.page, refused)).toEqual(schema);
  await reloadAndReadBack(second.page, refused, shows(2));
  await second.context.close();
});

test("p03/an unconfirmed response format save is reconciled without repeating its write", async ({ browser }) => {
  const schema = defined({ summary: { type: "string" }, score: optional({ type: "number" }) }, "review");

  // Unconfirmed: the write is accepted but the confirming read fails.
  const third = await another(browser), unsure = await openEdit(third.page, third.context);
  await draftSchema(third.page);
  unsure.failAfter({ write: agentPatch, read: configRead, status: 503, times: 1 });
  let start = mark(unsure);
  await saveConfig(third.page).click();
  await expect(main(third.page).getByRole("alert").filter({ hasText: "Couldn’t confirm the save." })).toBeVisible();
  await expect(third.page.getByText("Changes saved and confirmed by AgentFlow.", { exact: true })).toHaveCount(0);
  await expectConfiguredFormat(third.page, 2);
  expect(callsTo(unsure, agentPatch, start)).toHaveLength(1);
  // Saving again reads the agent back first and finds the format saved: no second write.
  start = mark(unsure);
  await saveConfig(third.page).click();
  await expect(status(third.page, "No unsaved changes")).toBeVisible();
  expect(callsTo(unsure, agentPatch, start)).toHaveLength(0);
  await reloadAndReadBack(third.page, unsure, shows(2));
  expect(savedFormat(unsure)).toEqual(schema);
  await third.context.close();
});

test("p03/an acknowledged but unapplied response format save retains its draft", async ({ browser }) => {
  const schema = defined({ summary: { type: "string" }, score: optional({ type: "number" }) }, "review");

  // Unconfirmed: the write is answered but not applied, so the read shows no format.
  const fourth = await another(browser), ignored = await openEdit(fourth.page, fourth.context);
  await draftSchema(fourth.page);
  ignored.setWritesEnabled(false);
  await saveConfig(fourth.page).click();
  await expect(main(fourth.page).getByRole("alert").filter({ hasText: "Your changes weren’t saved." })).toBeVisible();
  await expect(status(fourth.page, "Unsaved changes")).toBeVisible();
  await expectConfiguredFormat(fourth.page, 2);
  ignored.setWritesEnabled(true);
  expect(await saveAndReadSent(fourth.page, ignored)).toEqual(schema);
  await fourth.context.close();
});

test("p03/response format confirmation detects a removed schema key that was not saved", async ({ browser }) => {

  // Unconfirmed: a key is removed inside an existing schema and the write is ignored. Every key that
  // was sent is still in the saved schema, so only a whole-format comparison sees that it was not applied.
  const described = defined({ summary: { type: "string", description: "One line" } });
  const plain = defined({ summary: { type: "string" } });
  const sixth = await another(browser), stale = await openEdit(sixth.page, sixth.context, described);
  await openSaved(sixth.page);await descriptionOf(sixth.page, "1").fill("");await applyEditor(sixth.page);
  stale.setWritesEnabled(false);
  const start = mark(stale);
  await saveConfig(sixth.page).click();
  await expect(main(sixth.page).getByRole("alert").filter({ hasText: "Your changes weren’t saved." })).toBeVisible();
  await expect(status(sixth.page, "Unsaved changes")).toBeVisible();
  await expect(sixth.page.getByText("Changes saved and confirmed by AgentFlow.", { exact: true })).toHaveCount(0);
  expect((callsTo(stale, agentPatch, start)[0].body.llm_config as Json).response_format).toEqual(plain);
  expect(savedFormat(stale)).toEqual(described);
  stale.setWritesEnabled(true);
  expect(await saveAndReadSent(sixth.page, stale)).toEqual(plain);
  await reloadAndReadBack(sixth.page, stale, shows(1));
  expect(savedFormat(stale)).toEqual(plain);
  await sixth.context.close();
});

test("p03/a pending response-format save locks the editor and commits once", async ({ page, context }) => {
  const api = await openEdit(page, context);
  await draftSchema(page);
  const patch = `PATCH ${wirePaths.specialist}`;
  const pending = api.hold(patch), since = mark(api);
  await saveConfig(page).dblclick();
  await pending.held;
  await expect(toggle(page)).toBeDisabled();
  await expect(editFormat(page)).toBeDisabled();
  expect(callsTo(api, patch, since)).toHaveLength(1);
  pending.release();
  await expect(status(page, "No unsaved changes")).toBeVisible();
  await reloadAndReadBack(page, api, shows(2));
});

// ================================================================================================
// Beyond the 36 rows: leaving with unapplied editor work (review round 1, A3)
// ================================================================================================

test("p03/leaving asks about unapplied editor work, and the editor closes with its page", async ({ page, context }) => {
  const api = await openEdit(page, context, defined({ summary: { type: "string" } })), since = mark(api);
  const leave = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  const sections = page.getByRole("navigation", { name: "Agent sections", exact: true });
  await sections.getByRole("link", { name: /^Instructions/ }).click();await expect(page).toHaveURL(/\/instructions(\?|$)/);
  await sections.getByRole("link", { name: /^Agent Settings/ }).click();await expect(section(page)).toBeVisible();
  // An untouched editor is not work: Back leaves at once and the editor does not stay over the next page.
  await openSaved(page);
  await page.goBack();
  await expect(page).toHaveURL(/\/instructions(\?|$)/);
  await expect(dialog(page)).toHaveCount(0);await expect(leave).toHaveCount(0);
  await page.goForward();await expect(section(page)).toBeVisible();
  // Unapplied work is asked about, although the Config draft itself has no unsaved change.
  await openSaved(page);await nameOf(page, "1").fill("headline");
  await page.goBack();
  await expect(leave).toBeVisible();await expect(leave).toContainText("response format editor");
  await expect(page).toHaveURL(/\/config(\?|$)/);
  // Keep editing: the editor and what was typed are still there.
  await leave.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(leave).toBeHidden();await expect(nameOf(page, "1")).toHaveValue("headline");
  // Discard: the editor's work is dropped and the navigation happens.
  await page.goBack();
  await leave.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(page).toHaveURL(/\/instructions(\?|$)/);await expect(dialog(page)).toHaveCount(0);
  await page.goForward();
  // Discard left Edit mode, as it does for any discarded work; the saved format is untouched.
  await enterAgentEdit(page);
  await openSaved(page);await expect(nameOf(page, "1")).toHaveValue("summary");
  // A changed schema name alone is unapplied work too.
  await schemaName(page).fill("renamed");
  await page.goBack();
  await expect(leave).toBeVisible();await expect(page).toHaveURL(/\/config(\?|$)/);
  await leave.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(schemaName(page)).toHaveValue("renamed");
  await cancel(page).click();
  expectNoWrites(api, since);
});

test("p03/a saved schema opens as rows, focus starts on the chosen format, and a closed row counts its problems", async ({ page, context }) => {
  const warnings = acornWarnings(page), api = await openEdit(page, context, defined({ summary: { type: "string" }, details: object({ note: { type: "string" } }) })), since = mark(api);
  await editFormat(page).click();await expect(dialog(page)).toBeVisible();
  // Focus starts on the chosen format, not on the dialog itself.
  await expect(format(page, "Defined fields")).toBeFocused();
  // Every field is a closed row that says what it is; no field's controls are shown.
  await expect(fieldGroups(page)).toHaveCount(0);
  await expect(dialog(page)).toContainText("1. summary");await expect(dialog(page)).toContainText("Text · Required");
  await expect(dialog(page)).toContainText("2. details");await expect(dialog(page)).toContainText("Object · Required");
  await expect(button(page, "Expand all fields")).toBeVisible();
  const problems = dialog(page).getByText(/^\d+ problems?$/);
  await expect(problems).toHaveCount(0);
  // A refused Apply opens the field with the problem; closing the rows again keeps it counted on its row.
  await button(page, "Expand all fields").click();
  await nameOf(page, "2.1").fill("");await addField(page, "", "Text", "2");
  await apply(page).click();
  await expectInvalid(nameOf(page, "2.1"), /Field 2\.1 needs a name/);
  await button(page, "Collapse all fields").click();await expect(fieldGroups(page)).toHaveCount(0);
  await expect(problems.filter({ visible: true })).toHaveText(["2 problems"]);
  const summary = dialog(page).locator('acorn-disclosure > [slot="trailing"]').filter({ hasText: "2 problems" });
  await expect(summary.locator('acorn-badge[tone="danger"]')).toHaveText("2 problems");
  await expect(dialog(page).locator('acorn-disclosure > [slot="description"]')).toHaveCount(0);
  // Fixing one leaves one; fixing both removes the count.
  await button(page, "Expand all fields").click();await nameOf(page, "2.1").fill("note");
  await button(page, "Collapse all fields").click();
  await expect(problems.filter({ visible: true })).toHaveText(["1 problem"]);
  // A field's Remove names it, so a nested field's is not mistaken for its parent's; an unnamed field's says its position.
  await button(page, "Expand all fields").click();
  await expect(removeField(page, "1")).toHaveText("Remove summary");await expect(removeField(page, "2")).toHaveText("Remove details");
  await expect(removeField(page, "2.1")).toHaveText("Remove note");await expect(removeField(page, "2.2")).toHaveText("Remove field 2.2");
  await expect(button(page, "Remove details, field 2")).toHaveCount(1);await expect(button(page, "Remove field 2")).toHaveCount(0);
  await removeField(page, "2.2").click();
  await button(page, "Collapse all fields").click();
  await expect(problems.filter({ visible: true })).toHaveCount(0);
  await cancel(page).click();
  expectNoWrites(api, since);expect(warnings).toEqual([]);
});
