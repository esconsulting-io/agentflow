import { enterAgentEdit, expectAgentReadState } from "./agent-edit-actions";
import { readFile } from "node:fs/promises";
import type { Page } from "@playwright/test";
import { agentsReady, callsTo, connect, expect, expectBody, expectNoWrites, mark, openSpecialist, reloadAndReadBack, rootId, specialistId, test, wirePaths, writeSequence } from "./agent-create-edit/helpers";
import { clickSettledClose } from './drawer-actions';

// The agents table hides its Description column below this width, and these seams read that cell.
test.use({ viewport: { width: 1600, height: 1000 } });

// The foundation's scene seams, exercised by a test-only scene (tests/browser/probes/) that the
// local test server serves in place of two empty application modules. Nothing here is product
// behavior, and none of it is connected verification.
const fixture = JSON.parse(await readFile(new URL("../../public/demo/agents.json", import.meta.url), "utf8"));
const previewAgent = "10000000-0000-4000-8000-000000000002";
const skill = (fixture.resources[previewAgent].skills as { name: string; assigned: boolean }[]).find(item => item.assigned)!;

function watch(page: Page) {
  const diagnostics: string[] = [];
  page.on("console", message => { if (message.type() === "error" || message.type() === "warning" && /acorn-|Vue warn/.test(message.text())) diagnostics.push(message.text()); });
  page.on("pageerror", error => diagnostics.push(error.message));
  return diagnostics;
}
const probe = (page: Page, mode: true | string = true) => page.addInitScript(value => { (globalThis as { __agentSceneProbe?: boolean | string }).__agentSceneProbe = value; }, mode);
async function preview(page: Page) {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
}
// Every distinct save-outcome message, asserted with its exact text somewhere in this file.
const messages = {
  refused: "Couldn’t save changes. Your unsaved changes are still available.",
  notApplied: "Your changes weren’t saved. They’re still available; save again to retry.",
  unconfirmed: "Couldn’t confirm the save. Your changes are still available; save again to check what was saved.",
  notSent: "Couldn’t save Probe turns because settings it needs didn’t load. Save again to reload them. Your unsaved changes are still available.",
};
const scenePanel = (page: Page) => page.locator("#agent-scene-companion-panel"), probePanel = (page: Page) => page.locator("#agent-scene-companion-panel").filter({ has: page.getByRole("heading", { name: "Probe heading", exact: true }) }), resourceDrawer = (page: Page) => page.locator("#agent-resource-details-drawer");

test("foundation/seams without the probe the application registers nothing extra", async ({ page }) => {
  await preview(page);await page.goto("/configuration/agents");
  await expect(page.getByRole("link", { name: "Appointment Scheduler", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Create agent", exact: true })).toHaveCount(0);
  // The create route is P01's now (its own spec covers it). With the probe off, a saved agent shows no
  // probe group or field and no unclaimed seam: no scene companion Panel and no full-width preset.
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/${previewAgent}/config$`));
  await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Probe settings", exact: true })).toHaveCount(0);
  await expect(page.getByRole("switch", { name: "Probe turns", exact: true })).toHaveCount(0);
  await expect(scenePanel(page)).toHaveCount(0);
  await expect(page.locator("acorn-split-layout.agents-workspace-split")).toHaveAttribute("view", "primary");
  await expect(page.locator("acorn-main-content")).toHaveAttribute("variant", "constrained");
});

test("foundation/seams a contributed Config field hydrates, edits, discards on Done and saves through the registry", async ({ page, context }) => {
  const diagnostics = watch(page);await probe(page);
  const { api } = await connect(context, page);await openSpecialist(page);
  const field = page.getByRole("switch", { name: "Probe turns", exact: true }), edit = page.getByRole("button", { name: "Edit agent", exact: true });
  await expect(page.getByRole("heading", { name: "Probe settings", exact: true })).toBeVisible();
  await enterAgentEdit(page);
  await expect(field).not.toBeChecked();
  const since = mark(api);
  await field.check();
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();
  // Leaving Edit with a contributed field present must not throw (the form accepts every field's value).
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Unsaved changes", exact: true })).toBeVisible();
  await expect(page.getByText("You have unsaved changes in Config.", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: "Close dialog", exact: true }).click();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);expectNoWrites(api, since);
  await enterAgentEdit(page);await expect(field).not.toBeChecked();
  await field.check();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  expect(await expectBody(api, `PATCH ${wirePaths.specialist}`, since)).toEqual({ max_turns: 20 });
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);await expect(page.getByRole("heading", { name: "Unsaved changes", exact: true })).toHaveCount(0);
  expect(api.configs[specialistId].max_turns).toBe(20);
  await reloadAndReadBack(page, api, async reloaded => {
    await enterAgentEdit(reloaded);
    await expect(reloaded.getByRole("switch", { name: "Probe turns", exact: true })).toBeChecked();
  });
  expect(diagnostics).toEqual([]);
});

test("foundation/seams a save the server answers but does not apply says so, keeps the draft and can be retried", async ({ page, context }) => {
  await probe(page);
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const field = page.getByRole("switch", { name: "Probe turns", exact: true }), alert = page.getByRole("main").getByRole("alert");
  await field.check();api.setWritesEnabled(false);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(alert).toHaveText(messages.notApplied);
  await expect(field).toBeChecked();await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();
  // The read after the write already reconciled it, so the user is not stuck: the next Save sends again.
  api.setWritesEnabled(true);const since = mark(api);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  expect(await expectBody(api, `PATCH ${wirePaths.specialist}`, since)).toEqual({ max_turns: 20 });
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();await expect(alert).toHaveCount(0);
});

test("foundation/seams the same unapplied save gives the same message for a base Config field as for a contributed one", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const description = page.getByRole("textbox", { name: "Description", exact: true }), alert = page.getByRole("main").getByRole("alert");
  await description.fill("Not applied");api.setWritesEnabled(false);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(alert).toHaveText(messages.notApplied);await expect(description).toHaveValue("Not applied");
  api.setWritesEnabled(true);const since = mark(api);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  expect(await expectBody(api, `PATCH ${wirePaths.specialist}`, since)).toEqual({ description: "Not applied" });
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();await expect(alert).toHaveCount(0);
});

test("foundation/seams a Config save whose name landed and whose other fields did not says which", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Name (required)", exact: true }).fill("Renamed specialist");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Ignored description");
  // The name is its own request and is applied; the PATCH that carries the description is answered but ignored.
  api.setBeforeRequest(async call => { api.setWritesEnabled(!(call.method==="PATCH"&&!("display_name_override"in call.body))); });
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  const alert = page.getByRole("main").getByRole("alert");
  await expect(alert).toHaveText("Saved part of Config. Not saved: Description. Those changes are still available.");
  await expect(page.locator("#agents-page-heading")).toContainText("Renamed specialist");
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Ignored description");
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();
  // The list shows the name that was saved, not the one from before the save.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(page.getByRole("table", { name: "Agents", exact: true }).getByRole("link", { name: "Renamed specialist", exact: true })).toBeVisible();
});

test("foundation/seams a partial Config save lists a contributed field as saved when it was", async ({ page, context }) => {
  await probe(page, "text");
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Name (required)", exact: true }).fill("Ignored name");
  await page.getByRole("switch", { name: "Probe turns", exact: true }).check();
  await page.getByRole("textbox", { name: "Probe animation", exact: true }).fill("  Be precise.  ");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Applied description");
  // The name request is answered but ignored; the PATCH carrying the other fields is applied, and the server trims the contributed text.
  api.setBeforeRequest(async call => {
    api.setWritesEnabled(!(call.method==="PATCH"&&"display_name_override"in call.body));
    if (call.method === "PATCH" && typeof call.body.animation_type === "string") call.body.animation_type = call.body.animation_type.trim();
  });
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  // A value the server normalised counts as saved, so only the name is listed.
  await expect(page.getByRole("main").getByRole("alert")).toHaveText("Saved part of Config. Not saved: Name. Those changes are still available.");
  expect(api.configs[specialistId].max_turns).toBe(20);expect(api.configs[specialistId].animation_type).toBe("Be precise.");
  await expect(page.getByRole("switch", { name: "Probe turns", exact: true })).toBeChecked();
  // The list takes the description that read showed as saved, and keeps the name that was not.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("button", { name: "Discard changes", exact: true }).click();
  const row = page.getByRole("row", { name: /SDK Specialist/ });
  await expect(row.getByRole("cell", { name: "Applied description", exact: true })).toBeVisible();
});

test("foundation/seams an unapplied instructions save gives the same message and the next Save sends it", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page, "instructions");
  await enterAgentEdit(page);
  const text = page.getByRole("textbox", { name: "Agent instructions", exact: true }), alert = page.getByRole("main").getByRole("alert");
  await text.fill("Ignored at first.");api.setWritesEnabled(false);
  await page.getByRole("button", { name: "Save instructions", exact: true }).click();
  await expect(alert).toHaveText(messages.notApplied);await expect(text).toHaveValue("Ignored at first.");
  // The read that followed the save is adopted as the saved text: a second ignored save, made after the
  // saved text changed elsewhere, leaves that newer text as what Discard returns to.
  api.block.body = "Changed elsewhere.";
  await page.getByRole("button", { name: "Save instructions", exact: true }).click();
  await expect(alert).toHaveText(messages.notApplied);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByText("Changed elsewhere.", { exact: true })).toBeVisible();
  await enterAgentEdit(page);await text.fill("Ignored at first.");
  // That read already reconciled the save: the next Save writes once, with no re-read of the agent first.
  // A scene's pre-save check may read before the write (P09 reads the prompt's config and blocks); nothing else may precede the PUT.
  api.setWritesEnabled(true);const since = mark(api);
  await page.getByRole("button", { name: "Save instructions", exact: true }).click();
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();await expect(alert).toHaveCount(0);
  const sent = api.calls.slice(since), put = sent.findIndex(call => call.method === "PUT");
  expect(sent.filter(call => call.method === "PUT")).toHaveLength(1);expect(sent.slice(0, put).every(call => call.method === "GET" && /\/prompt-blocks$/.test(call.path))).toBe(true);expect(api.block.body).toBe("Ignored at first.");
});

test("foundation/seams a save with no definite answer says so, and saving again checks what was saved before sending", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Applied but unanswered");
  // The write is applied, then its answer is lost.
  api.failAfter({ write: `PATCH ${wirePaths.specialist}`, read: `GET ${wirePaths.specialist}` });
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  const alert = page.getByRole("main").getByRole("alert");
  await expect(alert).toHaveText(messages.unconfirmed);
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();
  const since = mark(api);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();await expect(alert).toHaveCount(0);
  expectNoWrites(api, since);expect(callsTo(api, call => call.method === "GET", since).length).toBeGreaterThan(0);
  expect(api.configs[specialistId].description).toBe("Applied but unanswered");
});

test("foundation/seams after an earlier domain saved, an unconfirmed or unapplied later one is named", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const sections = page.getByRole("navigation", { name: "Agent sections", exact: true }), dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  const editBoth = async (text: string) => {
    await sections.getByRole("link", { name: /^Agent Settings/ }).click();await page.getByRole("textbox", { name: "Description", exact: true }).fill(text);
    await sections.getByRole("link", { name: /^Instructions/ }).click();await page.getByRole("textbox", { name: "Agent instructions", exact: true }).fill(`${text} instructions.`);
    await page.getByRole("link", { name: "Back to agents", exact: true }).click();await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
  };
  api.failures.set(`PATCH ${wirePaths.specialist}`, 503);
  await editBoth("First");
  await expect(dialog.getByRole("alert")).toHaveText("Saved Instructions. Couldn’t confirm Config; those changes are still available. Save again to check what was saved.");
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  api.failures.clear();
  await sections.getByRole("link", { name: /^Agent Settings/ }).click();await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
  // The Config write is now answered but ignored, while the instructions write is applied.
  await page.waitForLoadState("networkidle");
  await context.unroute("**/api/agentflow/api/v1/**");
  await context.route("**/api/agentflow/api/v1/**", async route => {
    const request = route.request();
    if (request.method() === "PATCH") api.setWritesEnabled(false);
    const response = await api.fetcher(request.url(), { method: request.method(), headers: request.headers(), body: request.postData() });
    api.setWritesEnabled(true);
    await route.fulfill({ status: response.status, contentType: "application/json", body: await response.text() }).catch(() => {});
  });
  await editBoth("Second");
  await expect(dialog.getByRole("alert")).toHaveText("Saved Instructions. Config changes weren’t saved and are still available.");
  expect(api.block.body).toBe("Second instructions.");expect(api.configs[specialistId].description).toBe("First");
});

test("foundation/seams one Save sends the Config form and contributed fields in a single PATCH, after the instruction text", async ({ page, context }) => {
  await probe(page);
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("  Edited description  ");
  await page.getByRole("switch", { name: "Probe turns", exact: true }).check();
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: /^Instructions/ }).click();
  await page.getByRole("textbox", { name: "Agent instructions", exact: true }).fill("Edited instructions.");
  const since = mark(api);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("dialog", { name: "Unsaved changes", exact: true }).getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(page.getByRole("table", { name: "Agents", exact: true })).toBeVisible();
  expect(writeSequence(api, since)).toEqual([`PUT ${wirePaths.specialist}/prompt-blocks`, `PATCH ${wirePaths.specialist}`]);
  expect(callsTo(api, `PATCH ${wirePaths.specialist}`, since)[0].body).toEqual({ max_turns: 20, description: "Edited description" });
});

test("foundation/seams a failure after an earlier domain saved reports what was and was not saved", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Edited description");
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: /^Instructions/ }).click();
  await page.getByRole("textbox", { name: "Agent instructions", exact: true }).fill("Edited instructions.");
  api.failures.set(`PATCH ${wirePaths.specialist}`, 422);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(dialog.getByRole("alert")).toHaveText("Saved Instructions. Couldn’t save Config; those changes are still available. Save again to retry.");
  expect(api.block.body).toBe("Edited instructions.");expect(api.configs[specialistId].description).toBe("Authoritative saved description");
  // Part of this was saved, so the statement outlives the dialog, on the sections it is about and nowhere else.
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  const status = page.getByRole("main").getByRole("alert"), sections = page.getByRole("navigation", { name: "Agent sections", exact: true });
  await expect(status).toHaveText("Saved Instructions. Couldn’t save Config; those changes are still available. Save again to retry.");
  await expect(page.getByRole("textbox", { name: "Agent instructions", exact: true })).toHaveValue("Edited instructions.");
  await sections.getByRole("link", { name: /^Skills/ }).click();await expect(status).toHaveCount(0);
  await sections.getByRole("link", { name: /^Agent Settings/ }).click();await expect(status).toHaveText("Saved Instructions. Couldn’t save Config; those changes are still available. Save again to retry.");
  api.failures.clear();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();await expect(status).toHaveCount(0);
});

test("foundation/seams a contributed Config field works in preview mode", async ({ page }) => {
  const diagnostics = watch(page);await probe(page);await preview(page);
  await page.goto(`/configuration/agents/${previewAgent}/config`);
  await expect(page.getByRole("textbox", { name: "Name (required)", exact: true })).toBeVisible({ timeout: 20_000 });
  await enterAgentEdit(page);
  const field = page.getByRole("switch", { name: "Probe turns", exact: true });
  await expect(field).not.toBeChecked();
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Preview description");
  await field.check();
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Unsaved changes", exact: true })).toHaveCount(0);
  // The preview save is kept for the session: leaving the agent and returning shows it.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await enterAgentEdit(page);
  await expect(page.getByRole("switch", { name: "Probe turns", exact: true })).toBeChecked();
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Preview description");
  await page.getByRole("switch", { name: "Probe turns", exact: true }).uncheck();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);
  expect(diagnostics).toEqual([]);
});

test("foundation/seams a contributed Config field stays out of the form until its slice is loaded", async ({ page }) => {
  const diagnostics = watch(page);await probe(page, "no-preview");await preview(page);
  await page.goto(`/configuration/agents/${previewAgent}/config`);
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Probe settings", exact: true })).toHaveCount(0);
  await enterAgentEdit(page);
  await expect(page.getByRole("switch", { name: "Probe turns", exact: true })).toHaveCount(0);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Edited without the contributed field");
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);
  expect(diagnostics).toEqual([]);
});

test("foundation/seams a contributed change that could not be sent is never shown as saved", async ({ page, context }) => {
  const diagnostics = watch(page);await probe(page, "half-loaded");
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const field = page.getByRole("switch", { name: "Probe turns", exact: true }), since = mark(api);
  await field.check();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  // Not the bare refused text: it names the change, says why it cannot be sent and what Save does next.
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.notSent);
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();await expect(field).toBeChecked();
  expectNoWrites(api, since);expect(api.configs[specialistId].max_turns).toBe(10);
  // Saving again is a real retry: it reloads the agent's settings before trying to send.
  const retry = mark(api);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect.poll(() => callsTo(api, `GET ${wirePaths.specialist}`, retry).length).toBeGreaterThan(0);
  // The reload did not help, so the message stops offering it and names the way out.
  await expect(page.getByRole("main").getByRole("alert")).toHaveText("Still couldn’t save Probe turns: settings it needs didn’t load. Undo or discard that change to continue. Your unsaved changes are still available.");expectNoWrites(api, retry);
  // Saving again cannot help while that change is the only one, so Save is not offered: in the header, or as the dialog's main action.
  await expect(page.getByRole("button", { name: "Save config", exact: true })).toBeDisabled();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const stuck = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  await expect(stuck.getByRole("button", { name: "Save changes", exact: true })).toBeDisabled();
  await expect(stuck.locator('acorn-button[variant="primary"]').getByRole("button")).toHaveText("Discard changes");
  await stuck.getByRole("button", { name: "Close dialog", exact: true }).click();
  // Undoing the change is that way out: nothing is unsaved, and the message about unsaved changes goes with it.
  await field.uncheck();
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
  await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
  await field.check();await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText("Probe turns");
  // With another change in the same domain, that change is sent and saved; the unsent one is still reported and still dirty.
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Sent description");
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  expect(await expectBody(api, `PATCH ${wirePaths.specialist}`, since)).toEqual({ description: "Sent description" });
  // Something was saved, so this is never the refused text: it says part was saved and names what was not.
  const partial = "Saved part of Config. Still couldn’t save Probe turns: settings it needs didn’t load. Undo or discard that change to continue. Those changes are still available.";
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(partial);
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();await expect(field).toBeChecked();
  // The same when the server answers but ignores the write: the unsent switch keeps its draft.
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Ignored description");api.setWritesEnabled(false);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.notApplied);await expect(field).toBeChecked();
  api.setWritesEnabled(true);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
  // The save before this one failed for another reason, so this is a first report again and offers the reload.
  const firstReport = "Saved part of Config. Couldn’t save Probe turns because settings it needs didn’t load. Save again to reload them. Those changes are still available.";
  await expect(dialog.getByRole("alert")).toHaveText(firstReport);
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(firstReport);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Ignored description");
  expect(diagnostics).toEqual([]);
});

test("foundation/seams saving again after an unsendable change reloads the settings, and then sends it once they load", async ({ page, context }) => {
  await probe(page, "late-slice");
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const field = page.getByRole("switch", { name: "Probe turns", exact: true }), since = mark(api);
  await field.check();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.notSent);expectNoWrites(api, since);
  // The second Save re-reads the agent; this time the missing settings load, so the change is sent.
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  expect(await expectBody(api, `PATCH ${wirePaths.specialist}`, since)).toEqual({ max_turns: 20 });
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
  await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
});

test("foundation/seams messages that cannot name a part, or that follow an earlier saved domain, read correctly", async ({ page, context }) => {
  await probe(page, "half-loaded,unlabelled");
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const sections = page.getByRole("navigation", { name: "Agent sections", exact: true }), alert = page.getByRole("main").getByRole("alert");
  await page.getByRole("switch", { name: "Probe turns", exact: true }).check();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(alert).toHaveText("Couldn’t save some changes because settings they need didn’t load. Save again to reload them. Your unsaved changes are still available.");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Sent description");
  await sections.getByRole("link", { name: /^Instructions/ }).click();await page.getByRole("textbox", { name: "Agent instructions", exact: true }).fill("Sent instructions.");
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(dialog.getByRole("alert")).toHaveText("Saved Instructions and part of Config. Still couldn’t save some changes: settings they need didn’t load. Undo or discard those changes to continue. Those changes are still available.");
  expect(api.block.body).toBe("Sent instructions.");expect(api.configs[specialistId].description).toBe("Sent description");
});

test("foundation/seams a fault while taking a loaded agent into the session does not become a load error", async ({ page, context }) => {
  const errors: string[] = [];page.on("pageerror", error => errors.push(error.message));
  await probe(page, "uncloneable");
  await connect(context, page);await openSpecialist(page);
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toHaveCount(0);
  await enterAgentEdit(page);
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toBeEditable();
  expect(errors).toEqual([]);
});

for (const part of ["Config", "Instructions"] as const) test(`foundation/seams an unconfirmed ${part} save is not forgotten when the original value is typed back, and leaving reads it back first`, async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page, part === "Config" ? "config" : "instructions");
  await enterAgentEdit(page);
  const field = part === "Config" ? page.getByRole("textbox", { name: "Description", exact: true }) : page.getByRole("textbox", { name: "Agent instructions", exact: true });
  const original = await field.inputValue(), alert = page.getByRole("main").getByRole("alert"), save = page.getByRole("button", { name: part === "Config" ? "Save config" : "Save instructions", exact: true });
  await field.fill("Applied but unanswered");
  // The write is applied; the read that would confirm it fails.
  api.failAfter(part === "Config" ? { write: `PATCH ${wirePaths.specialist}`, read: `GET ${wirePaths.specialist}` } : { write: `PUT ${wirePaths.specialist}/prompt-blocks`, read: `GET ${wirePaths.specialist}/prompt-blocks` });
  await save.click();
  await expect(alert).toHaveText(messages.unconfirmed);
  // Typing the original value back does not make the unknown go away.
  await field.fill(original);
  await expect(alert).toHaveText(messages.unconfirmed);
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();await expect(save).toBeEnabled();
  // Cancel reads the agent back before discarding: the server holds the new value.
  const since = mark(api);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  // The page says what that read found, so what Cancel returned to is no surprise.
  await expect(page.getByRole("main").getByText("Your earlier save was applied.", { exact: true })).toBeVisible();
  expect(callsTo(api, call => call.method === "GET", since).length).toBeGreaterThan(0);expectNoWrites(api, since);
  // The page now shows what the server holds, not the value from before the save.
  await expectAgentReadState(page);
  if (part === "Config") await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Applied but unanswered");
  else await expect(page.getByText("Applied but unanswered", { exact: true })).toBeVisible();
  await expect(alert).toHaveCount(0);
});

test("foundation/seams the dialog says an unconfirmed save was applied even after the user edits that field again", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  await description.fill("Applied but unanswered");
  api.failAfter({ write: `PATCH ${wirePaths.specialist}`, read: `GET ${wirePaths.specialist}` });
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.unconfirmed);
  // Neither the old value nor the saved one: the user keeps editing the same field.
  await description.fill("A third draft");
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("main").getByText("Your earlier save was applied.", { exact: true })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Applied but unanswered");
});

test("foundation/seams a save whose name landed and whose other fields got no answer is reported as partly applied, by name", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Name (required)", exact: true }).fill("Renamed specialist");
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Never arrived");
  // The name request is applied; the request carrying the description gets a 503 and is not applied.
  api.setBeforeRequest(async call=>{if(call.method==="PATCH"&&"description"in call.body)api.failures.set(`PATCH ${wirePaths.specialist}`,503);});
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.unconfirmed);
  api.failures.clear();api.setBeforeRequest(null);
  const since = mark(api);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("main").getByText("Part of your earlier save was applied. Not applied: Description.", { exact: true })).toBeVisible();
  // Cancel lands on what is saved: the new name, the old description.
  await expect(page.locator("#agents-page-heading")).toContainText("Renamed specialist");
  await expect(page.getByRole("textbox", { name: "Name (required)", exact: true })).toHaveValue("Renamed specialist");
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Authoritative saved description");
  // And so does the list, which was not requested again: only the read before leaving can have told it the name.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  expect(callsTo(api, `GET ${wirePaths.agents}`, since)).toEqual([]);expect(callsTo(api, `GET ${wirePaths.specialists}`, since)).toEqual([]);
  const names = page.getByRole("table", { name: "Agents", exact: true }).getByRole("rowheader").getByRole("link");
  await expect(names.filter({ hasText: "Renamed specialist" })).toHaveCount(1);await expect(names.filter({ hasText: "SDK Specialist" })).toHaveCount(0);
});

test("foundation/seams the dialog says an unconfirmed save was not applied when the read shows the old value", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const description = page.getByRole("textbox", { name: "Description", exact: true }), original = await description.inputValue();
  await description.fill("Lost in transit");
  // The request leaves and gets no usable answer, and the server never applied it.
  api.setBeforeRequest(async call => { if (call.method === "PATCH") { api.setWritesEnabled(false);api.failures.set(`PATCH ${wirePaths.specialist}`, 503); } });
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.unconfirmed);
  api.setBeforeRequest(null);api.failures.clear();api.setWritesEnabled(true);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("main").getByText("Your earlier save wasn’t applied.", { exact: true })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue(original);
});

test("foundation/seams the list row takes the values a read adopted, with nothing discarded in between", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Applied but unanswered");
  api.failAfter({ write: `PATCH ${wirePaths.specialist}`, read: `GET ${wirePaths.specialist}` });
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.unconfirmed);
  // Saving again re-reads the agent and adopts what it finds; nothing is left to send or to discard.
  const since = mark(api);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();expectNoWrites(api, since);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  // No request for the list was made after that read, so the row can only show it if the read updated the list.
  expect(callsTo(api, `GET ${wirePaths.agents}`, since)).toEqual([]);expect(callsTo(api, `GET ${wirePaths.specialists}`, since)).toEqual([]);
  await expect(page.getByRole("row", { name: /SDK Specialist/ }).getByRole("cell", { name: "Applied but unanswered", exact: true })).toBeVisible();
});

test("foundation/seams discarding from the leave dialog after an unconfirmed save first reads back what was saved", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const description = page.getByRole("textbox", { name: "Description", exact: true }), original = await description.inputValue();
  await description.fill("Applied but unanswered");
  api.failAfter({ write: `PATCH ${wirePaths.specialist}`, read: `GET ${wirePaths.specialist}` });
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.unconfirmed);
  await description.fill(original);
  // Leaving asks first, because what is saved is not known; Discard then reads it back before going.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true }), since = mark(api);
  await dialog.getByRole("button", { name: "Discard changes", exact: true }).click();
  // The list shows the description the server holds, which only that read could have told it.
  await expect(page.getByRole("row", { name: /SDK Specialist/ }).getByRole("cell", { name: "Applied but unanswered", exact: true })).toBeVisible();
  expect(callsTo(api, `GET ${wirePaths.specialist}`, since).length).toBeGreaterThan(0);expectNoWrites(api, since);
});

test("foundation/seams when what was saved cannot be read back, Done says so and Discard still leaves", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Applied but unanswered");
  // The saved config cannot be read at all for now: neither to confirm the save nor to check it later.
  api.failures.set(`GET ${wirePaths.specialist}`, 503);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.unconfirmed);
  // Cancel is the user's decision to drop their changes: it leaves Edit even though the read still fails.
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "Unsaved changes", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Cancel", exact: true })).toHaveCount(0);
  // The page does not go on showing a value it cannot vouch for: it re-reads, and says so when that fails too.
  await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toBeVisible();
  api.failures.clear();
  await page.getByRole("button", { name: "Retry loading agent details", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Applied but unanswered");
});

test("foundation/seams leaving the agent with an unconfirmed save never traps the user", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Applied but unanswered");
  api.failures.set(`GET ${wirePaths.specialist}`, 503);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.unconfirmed);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  // One statement that covers both choices; the page's own save message is not repeated beside it.
  await expect(dialog.locator("[data-acorn-dialog-body] p")).toHaveText(["Your last save couldn’t be confirmed. Save to check it. Discarding will permanently remove your unsaved edits."]);
  await dialog.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(page.getByRole("table", { name: "Agents", exact: true })).toBeVisible();
  // The next visit reads the agent again and shows what the server holds.
  api.failures.clear();
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Applied but unanswered");
});

test("foundation/seams a refused save's message goes once the change is undone", async ({ page, context }) => {
  const { api } = await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const description = page.getByRole("textbox", { name: "Description", exact: true }), original = await description.inputValue();
  await description.fill("Refused");api.failures.set(`PATCH ${wirePaths.specialist}`, 422);
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveText(messages.refused);
  await description.fill(original);
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
  await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
});

test("foundation/seams a message about an unsendable change goes when that change is undone, even with other edits left", async ({ page, context }) => {
  await probe(page, "half-loaded");
  await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  const field = page.getByRole("switch", { name: "Probe turns", exact: true }), alert = page.getByRole("main").getByRole("alert");
  await field.check();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(alert).toHaveText(messages.notSent);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Another edit");
  await expect(alert).toHaveText(messages.notSent);
  await field.uncheck();
  await expect(alert).toHaveCount(0);
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Save config", exact: true })).toBeEnabled();
});

test("foundation/seams a scene whose preview slices throw loses only its own field in preview mode", async ({ page }) => {
  const errors: string[] = [];page.on("pageerror", error => errors.push(error.message));
  await probe(page, "bad-preview");await preview(page);
  await page.goto(`/configuration/agents/${previewAgent}/config`);
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Probe settings", exact: true })).toHaveCount(0);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Still editable");
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
  expect(errors).toEqual([]);
});

test("foundation/seams a contributed Config field saves on the main agent through the root update", async ({ page, context }) => {
  const diagnostics = watch(page);await probe(page);
  const { api } = await connect(context, page, undefined, undefined, `/configuration/agents/${rootId}/config`);
  await expect(page.getByRole("heading", { name: "Probe settings", exact: true })).toBeVisible();
  await enterAgentEdit(page);
  const since = mark(api);
  await page.getByRole("switch", { name: "Probe turns", exact: true }).check();
  await page.getByRole("button", { name: "Save config", exact: true }).click();
  expect(await expectBody(api, `PATCH ${wirePaths.root}`, since)).toEqual({ max_turns: 20 });
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
  expect(writeSequence(api, since)).toEqual([`PATCH ${wirePaths.root}`]);
  expect(diagnostics).toEqual([]);
});

test("foundation/seams the companion pane has one owner, moves focus, closes on Escape and follows the section", async ({ page }) => {
  const diagnostics = watch(page);await probe(page);await preview(page);
  await page.goto(`/configuration/agents/${previewAgent}/skills`);
  const open = page.getByRole("button", { name: "Open probe details", exact: true }), row = page.getByRole("button", { name: `View ${skill.name} details`, exact: true });
  await open.click();
  await expect(scenePanel(page)).toBeVisible();await expect(scenePanel(page).locator("..")).toHaveAttribute("slot", "companion");
  await expect(scenePanel(page).getByRole("heading", { name: "Probe heading", exact: true })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(scenePanel(page)).toHaveCount(0);await expect(open).toBeFocused();
  await open.click();await expect(scenePanel(page)).toBeVisible();
  await row.click();
  await expect(resourceDrawer(page)).toBeVisible();await expect(probePanel(page)).toHaveCount(0);
  await expect(resourceDrawer(page).getByRole("heading", { name: skill.name, exact: true })).toBeFocused();
  await clickSettledClose(resourceDrawer(page).getByRole("button", { name: "Close resource details", exact: true }));
  await expect(resourceDrawer(page)).toHaveCount(0);await expect(scenePanel(page)).toHaveCount(0);
  await expect(page.locator("acorn-split-layout.agents-workspace-split")).toHaveAttribute("view", "primary");
  await expect(row).toHaveAttribute("aria-expanded", "false");
  await open.click();await expect(probePanel(page)).toBeVisible();
  // It belongs to the section it was opened from, and to the agent.
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: /^Tools/ }).click();
  await expect(scenePanel(page)).toHaveCount(0);
  await open.click();await expect(scenePanel(page)).toBeVisible();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(scenePanel(page)).toHaveCount(0);await expect(page.locator("acorn-split-layout.agents-workspace-split")).toHaveAttribute("view", "primary");
  expect(diagnostics).toEqual([]);
});

test("foundation/seams old same-document links open the dialog at desktop and phone widths", async ({ page, context }) => {
  const diagnostics = watch(page);
  await probe(page);
  const { api } = await connect(context, page);
  await agentsReady(page);
  const link = page.getByRole("link", { name: "Create agent", exact: true });
  const dialog = page.getByRole("dialog", { name: "New agent", exact: true });
  for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 720 }]) {
    await page.setViewportSize(viewport);
    await link.press("Enter");
    await expect(dialog.getByRole("textbox", { name: "Name (required)", exact: true })).toBeFocused();
    await expect(dialog.getByRole("textbox")).toHaveCount(2);
    await expect(page).toHaveURL(/\/configuration\/agents\?/);
    await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
    await expect(dialog).toBeHidden();
    await expect(link).toBeFocused();
  }
  expectNoWrites(api);
  expect(diagnostics).toEqual([]);
});

test("foundation/seams the detail Config page keeps one scroll owner at phone width with contributed fields", async ({ page, context }) => {
  await probe(page);await page.setViewportSize({ width: 390, height: 844 });
  await connect(context, page, undefined, undefined, `/configuration/agents/${specialistId}/config`);
  await expect(page.getByRole("heading", { name: "Probe settings", exact: true })).toBeVisible();
  const size = await page.evaluate(() => ({ document: document.documentElement.scrollHeight, body: document.body.scrollHeight, viewport: window.innerHeight }));
  expect(size.document, JSON.stringify(size)).toBeLessThanOrEqual(size.viewport);
  expect(size.body).toBeLessThanOrEqual(size.viewport);
});

test("foundation/seams Cancel says what a scene saved immediately during the Edit, and is unchanged when nothing was", async ({ page, context }) => {
  const diagnostics = watch(page);await probe(page, "immediate");
  const { api } = await connect(context, page);await openSpecialist(page);
  const edit = page.getByRole("button", { name: "Edit agent", exact: true }), cancel = page.getByRole("group", { name: "Edit actions", exact: true }).getByRole("button", { name: "Cancel", exact: true });
  const description = page.getByRole("textbox", { name: "Description", exact: true }), told = (text: string) => page.getByRole("main").getByText(text, { exact: true });
  const link = page.getByRole("button", { name: "Save a probe link now", exact: true }), tag = page.getByRole("button", { name: "Save a probe tag now", exact: true });
  const since = mark(api);
  // Nothing saved immediately: the message is exactly what it was, and a clean Cancel says nothing.
  await enterAgentEdit(page);await description.fill("Draft");await cancel.click();
  await expect(told("Changes discarded.")).toBeVisible();
  await enterAgentEdit(page);await expect(told("Changes discarded.")).toHaveCount(0);await cancel.click();
  await expect(page.getByRole("main").getByText(/discarded|already saved/)).toHaveCount(0);
  // An immediate save and no draft: nothing is said to be discarded.
  await enterAgentEdit(page);await link.click();await cancel.click();
  await expect(told("Probe links were already saved.")).toBeVisible();await expect(page.getByRole("main").getByText(/discarded/)).toHaveCount(0);
  // An immediate save and a discarded draft: both, and the same label twice is said once.
  await enterAgentEdit(page);await link.click();await link.click();await description.fill("Draft");await cancel.click();
  await expect(told("Draft changes discarded. Probe links were already saved.")).toBeVisible();
  // Several labels read as a list, in the order they were reported.
  await enterAgentEdit(page);await tag.click();await link.click();await description.fill("Draft");await cancel.click();
  await expect(told("Draft changes discarded. Probe tags and Probe links were already saved.")).toBeVisible();
  // The labels belong to one Edit. Three ways that can go wrong, each on its own:
  // 1. After a Cancel that told them, the next Edit starts with none.
  await enterAgentEdit(page);await description.fill("Draft");await cancel.click();
  await expect(told("Changes discarded.")).toBeVisible();
  // 2. An Edit that ends without Cancel (the user leaves the agent) takes its labels with it.
  await enterAgentEdit(page);await link.click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();await openSpecialist(page);
  await enterAgentEdit(page);await description.fill("Draft");await cancel.click();
  await expect(told("Changes discarded.")).toBeVisible();
  // 3. A report outside Edit is ignored.
  await expectAgentReadState(page);await tag.click();
  await enterAgentEdit(page);await description.fill("Draft");await cancel.click();
  await expect(told("Changes discarded.")).toBeVisible();
  expectNoWrites(api, since);expect(diagnostics).toEqual([]);
});

test("foundation/seams a leave guard with advice: the dialog says it once, cannot save, and Discard still discards the guard's work", async ({ page, context }) => {
  await probe(page, "guard");
  await connect(context, page);await openSpecialist(page);
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("A Config draft beside guarded work.");
  await page.getByRole("button", { name: "Arm probe guard", exact: true }).click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Unsaved changes", exact: true });
  // The guard's own sentence replaces the generated one, and its label is not also listed.
  await expect(dialog).toContainText("You have unsaved changes in Config. Probe work is kept only on this page, so it can’t be saved from here. Discard or keep editing.");
  await expect(dialog).not.toContainText("Config and probe work");
  await expect(dialog.getByRole("button", { name: "Save changes", exact: true })).toBeDisabled();
  await expect(dialog.locator('acorn-button[data-acorn-button-variant="primary"]')).toHaveText("Discard changes");
  // Keep editing discards nothing.
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  expect(await page.evaluate(() => (globalThis as { __probeGuardDiscards?: number }).__probeGuardDiscards ?? 0)).toBe(0);
  // Discard changes leaves, and the guard's discard() ran exactly once although its label was not listed.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await dialog.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(page.getByRole("table", { name: "Agents", exact: true })).toBeVisible();
  expect(await page.evaluate(() => (globalThis as { __probeGuardDiscards?: number }).__probeGuardDiscards ?? 0)).toBe(1);
});

// Added with P07 (approved shared edit): an uncertain guard's own `leave` title and sentence.
test("foundation/seams an uncertain leave guard with its own leave text: said once, Leave keeps the work, Keep editing stays", async ({ page, context }) => {
  await probe(page, "leave-guard");
  await connect(context, page);await openSpecialist(page);
  await page.getByRole("button", { name: "Arm probe guard", exact: true }).click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Leave probe setup unfinished?", exact: true });
  await expect(dialog).toBeVisible();
  // The guard's sentence is the whole message: no generated sentence, and no save or discard wording.
  await expect(dialog.getByText("Probe setup exists but isn’t finished. Leave it unfinished, or stay.", { exact: true })).toHaveCount(1);
  await expect(dialog).not.toContainText("may already have been created");await expect(dialog).not.toContainText("unsaved changes");
  await expect(page.getByRole("dialog", { name: "Leave without confirming?", exact: true })).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: /Discard|Save/ })).toHaveCount(0);
  await expect(dialog.locator('acorn-button[data-acorn-button-variant="primary"]')).toHaveText("Leave");
  // Keep editing stays; Leave leaves. The work is kept either way: discard() never runs.
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(dialog).toBeHidden();await expect(page).toHaveURL(/\/config(\?|$)/);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await dialog.getByRole("button", { name: "Leave", exact: true }).click();
  await expect(page.getByRole("table", { name: "Agents", exact: true })).toBeVisible();
  expect(await page.evaluate(() => (globalThis as { __probeGuardDiscards?: number }).__probeGuardDiscards ?? 0)).toBe(0);
});

// Added with P12 (approved shared edit): `scene.companion.close({ fallback })`.
test("foundation/seams a rejected creation keeps the notice until a field changes", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, fixture => { fixture.failures.set("POST /api/v1/agents", 409); });
  await agentsReady(page);
  await page.getByRole("button", { name: "New agent", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "New agent", exact: true });
  const name = dialog.getByRole("textbox", { name: "Name (required)", exact: true });
  const description = dialog.getByRole("textbox", { name: "Description (required)", exact: true });
  await name.fill("Weekly planner");
  await description.fill("Plans the week.");
  await dialog.getByRole("button", { name: "Create agent", exact: true }).click();
  const refused = dialog.getByRole("alert").filter({ hasText: "The agent wasn’t created." });
  await expect(refused).toBeVisible();
  await description.focus();
  await expect(refused).toBeVisible();
  await description.fill("Plans the week from open requests.");
  await expect(refused).toHaveCount(0);
  expect(callsTo(api, "POST /api/v1/agents")).toHaveLength(1);
});

test("foundation/seams closing the companion returns focus to its opener, or to the fallback when the opener is gone", async ({ page }) => {
  const diagnostics = watch(page);await probe(page);await preview(page);
  await page.goto(`/configuration/agents/${previewAgent}/skills`);
  const open = page.getByRole("button", { name: "Open probe details", exact: true }), heading = page.locator("#agents-page-heading");
  // The opener is still there: it wins over the fallback.
  await open.click();await expect(scenePanel(page)).toBeVisible();
  await scenePanel(page).getByRole("button", { name: "Close with fallback", exact: true }).click();
  await expect(scenePanel(page)).toHaveCount(0);await expect(open).toBeFocused();
  await page.waitForTimeout(300);await expect(open).toBeFocused();
  // The opener is gone: the fallback gets focus, and still has it after the split layout has settled.
  await open.click();await expect(scenePanel(page)).toBeVisible();
  await scenePanel(page).getByRole("button", { name: "Remove opener and close", exact: true }).click();
  await expect(scenePanel(page)).toHaveCount(0);await expect(open).toHaveCount(0);
  await expect(heading).toBeFocused();
  await page.waitForTimeout(300);await expect(heading).toBeFocused();
  expect(diagnostics).toEqual([]);
});

// Added with P16 (2026-11-16): `scene.layout.detail.hiddenSections` leaves a section out of a saved agent's navigation.
test("seam/a scene can leave a section out of a saved agent's navigation, beside the page and in the drawer", async ({ page }) => {
  const diagnostics = watch(page);await probe(page, "hide-detail");await preview(page);
  await page.goto(`/configuration/agents/${previewAgent}/config`);
  const nav = page.getByRole("navigation", { name: "Agent sections", exact: true });
  await expect(nav.getByRole("link")).toHaveText([/Agent Settings/, /Instructions/, /Skills/, /Artifacts/, /Tools/, /Guardrails/]);
  await nav.getByRole("link", { name: /Guardrails/ }).click();
  await expect(page).toHaveURL(/\/guardrails$/);await expect(nav.getByRole("link", { name: /Guardrails/ })).toHaveAttribute("aria-current", "page");
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", { name: "Open navigation", exact: true }).click();
  const drawer = page.getByRole("navigation", { name: "Mobile workspace navigation", exact: true });
  await expect(drawer.getByRole("link")).toHaveText(["Back to agents", "Agent Settings", "Instructions", "Skills", "Artifacts", "Tools", "Guardrails"]);
  expect(diagnostics).toEqual([]);
});
// Without the option every section is listed, as before.
test("seam/a saved agent's navigation lists every section when no scene hides one", async ({ page }) => {
  await probe(page);await preview(page);
  await page.goto(`/configuration/agents/${previewAgent}/config`);
  await expect(page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link")).toHaveCount(7);
});
