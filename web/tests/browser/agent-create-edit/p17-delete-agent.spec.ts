import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import { removeAssignedResource } from "../agent-assignment-actions";
import type { BrowserContext, Page, Route } from "@playwright/test";
import { acornWarnings, agentRows, agentsPath, agentsReady, callsTo, connect, detailPath, expect, expectCalls, expectNoWrites, mark, openSpecialist, productId, reloadAndReadBack, rootId, specialistId, test, wirePaths, writeSequence, writes } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { agentExists, denyDelete, listSpecialistAsCore } from "../../fixtures/sdk/delete";
import { savedParents, seedOwnership, seedSpecialist } from "../../fixtures/sdk/relationships";
import { seedCreationCatalogs } from "../../fixtures/sdk/create";
import { hierarchy } from "../../fixtures/sdk-scope-directory";

// P17 · Delete a custom agent — 8 behaviors, listed in docs/workflows/scenes/p17.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// Local, not connected verification.
//
// A custom specialist the manager may edit has a "Delete agent" section at the end of its Config
// page. The button opens one confirmation that names the agent. Confirming closes the confirmation
// and then sends one DELETE; the page shows it is deleting and nothing else can be started. The
// delete is confirmed by reading the agent lists. Then the agents list is shown without the agent.
// A refusal is told in the section and deletes nothing. A delete with no definite answer, or one
// that could not be confirmed, is checked with a read before Delete agent is offered again.

type Api = SdkApiFixture;
const billingId = "90000000-0000-4000-8000-000000000021", systemId = "90000000-0000-4000-8000-000000000023";
const deleteSpecialist = `DELETE ${wirePaths.specialist}`;
const agentsRead = `GET ${wirePaths.agents}`;
const productQuery = `provider=standalone&scopeType=product&scopeId=${productId}`;
const isDelete = (call: { method: string }) => call.method === "DELETE";

// ---- Landmarks -------------------------------------------------------------------------------
const main = (page: Page) => page.getByRole("main");
/** The "Delete agent" section of the Config page. */
const section = (page: Page) => main(page).locator("section").filter({ has: page.getByRole("heading", { name: "Delete agent", exact: true }) }).last();
const launcher = (page: Page) => main(page).getByRole("button", { name: "Delete agent", exact: true });
const confirmation = (page: Page, name = "SDK Specialist") => page.getByRole("alertdialog", { name: `Delete ${name}?`, exact: true });
const confirmButton = (page: Page) => page.getByRole("alertdialog").getByRole("button", { name: "Delete agent", exact: true });
const cancelButton = (page: Page) => page.getByRole("alertdialog").getByRole("button", { name: "Cancel", exact: true });
const alert = (page: Page) => section(page).getByRole("alert");
const checkButton = (page: Page) => section(page).getByRole("button", { name: "Check whether it was deleted", exact: true });
const heading = (page: Page) => page.locator("#agents-page-heading");
const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const descriptionBox = (page: Page) => page.getByRole("textbox", { name: "Description", exact: true });
const leaveDialog = (page: Page) => page.getByRole("dialog", { name: "Unsaved changes", exact: true });
const announced = (page: Page) => page.locator("p.sr-only");
/** The description under the "Agent catalog" heading, where the list says what a delete did. */
const catalogDescription = (page: Page) => main(page).locator('acorn-collection p[slot="description"]');
const catalogDelete = (page: Page) => main(page).getByRole("region", { name: "Agent catalog" }).locator('acorn-inline-alert[tone="success"] [data-acorn-inline-alert-message]');
const uuid = /[0-9a-f]{8}-[0-9a-f]{4}-/;

async function open(context: BrowserContext, page: Page, prepare?: (api: Api) => void, query?: string) {
  const { api } = await connect(context, page, query, prepare);
  await openSpecialist(page);
  await expect(launcher(page)).toBeVisible();
  return api;
}
/** Opens the confirmation and confirms it. The confirmation is gone before anything else is asserted. */
async function confirmDelete(page: Page, name = "SDK Specialist") {
  await launcher(page).click();
  await expect(confirmation(page, name)).toBeVisible();
  await confirmButton(page).click();
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
}
/** The agents list, without the deleted agent, saying what happened once and with focus on the page heading. */
async function expectDeleted(page: Page, message = "SDK Specialist was deleted.", remaining = ["SDK Coordinator"]) {
  await expect(page).toHaveURL(new RegExp(`${agentsPath}(\\?|$)`));
  await expect(agentRows(page)).toHaveText(remaining);
  await expect(catalogDescription(page)).toHaveText("");
  await expect(catalogDelete(page)).toHaveText(message);
  await expect(announced(page)).toHaveText(message);
  await expect(heading(page)).toBeFocused();
  await expect(page.getByRole("alert")).toHaveCount(0);
}
/** Still on the specialist's page, and the agent still exists. */
async function expectStillOpen(page: Page, api: Api) {
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
  await expect(heading(page)).toContainText("SDK Specialist");
  expect(agentExists(api.state, specialistId)).toBe(true);
}
const listShowsSpecialist = async (page: Page) => { await agentsReady(page);return agentRows(page).allTextContents(); };

test("sdk/config.agents.delete.confirm", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page, fixture => {
    // A child of the specialist: it is listed under it, and has the main agent as a parent too.
    fixture.roots.push({ id: specialistId, name: "specialist-internal", display_name: "SDK Specialist", description: "Specialist description", metadata: {}, is_system: false });
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [rootId, specialistId] });
    fixture.state.parents.set(billingId, specialistId);
  });
  // The action sits with what it does: the section says the delete covers every scope and cannot be undone.
  await expect(section(page)).toContainText("removes this agent from all scopes");
  await expect(section(page)).toContainText("can’t be undone");
  await expect(section(page)).not.toContainText("Save changes");
  const since = mark(api);
  await launcher(page).click();
  const dialog = confirmation(page);
  await expect(dialog).toBeVisible();
  // It names the agent and states the consequences that are true.
  await expect(dialog).toContainText("This removes SDK Specialist from all scopes and can’t be undone.");
  await expect(dialog).toContainText("Billing Specialist will no longer have it as a parent agent.");
  await expect(dialog).not.toContainText("unsaved changes");
  expect(await dialog.innerText()).not.toMatch(uuid);
  // Cancel is the safe default; the confirming button is the destructive one. There is one confirmation.
  await expect(cancelButton(page)).toBeFocused();
  await expect(page.getByRole("alertdialog").locator("acorn-button[variant=destructive]").getByRole("button", { name: "Delete agent", exact: true })).toHaveCount(1);
  await expect(page.getByRole("alertdialog").locator("acorn-button[variant=destructive]")).toHaveCount(1);
  await expect(page.getByRole("alertdialog")).toHaveCount(1);
  // Opening it sends nothing.
  expectNoWrites(api, since);
  await cancelButton(page).click();await expect(dialog).toHaveCount(0);

  // With unsaved edits the confirmation says they go too.
  await enterAgentEdit(page);await descriptionBox(page).fill("Edited and not saved");
  // In Edit the section says that the header's Save changes and Cancel do not cover a delete.
  await expect(section(page)).toContainText("It happens right away: it isn’t part of Save changes, and Cancel doesn’t undo it.");
  await launcher(page).click();
  await expect(confirmation(page)).toContainText("Your unsaved changes to this agent will be lost.");
  await cancelButton(page).click();
  expectNoWrites(api, since);

  // At phone width the whole confirmation is on screen.
  await page.setViewportSize({ width: 390, height: 844 });
  await launcher(page).click();
  await expect(confirmation(page)).toBeInViewport({ ratio: 1 });await expect(confirmButton(page)).toBeInViewport({ ratio: 1 });
  await cancelButton(page).click();
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.delete.cancel", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page), since = mark(api);
  for (const dismiss of ["Cancel", "Escape"] as const) {
    await launcher(page).click();
    await expect(confirmation(page)).toBeVisible();
    if (dismiss === "Cancel") await cancelButton(page).click();else await page.keyboard.press("Escape");
    await expect(page.getByRole("alertdialog")).toHaveCount(0);
    // Nothing was sent, the agent stays open, and focus is back on the button that opened the confirmation.
    expectNoWrites(api, since);
    expect(callsTo(api, isDelete, since)).toEqual([]);
    await expectStillOpen(page, api);
    await expect(launcher(page)).toBeFocused();
    await expect(page.getByRole("alert")).toHaveCount(0);
  }
  // After a reload the agent is still in the catalog.
  expect(await reloadAndReadBack(page, api, async reloaded => { await expect(heading(reloaded)).toContainText("SDK Specialist");return listShowsSpecialist(await backToList(reloaded)); })).toEqual(["SDK Coordinator", "SDK Specialist"]);
  expect(warnings).toEqual([]);
});
async function backToList(page: Page) { await page.getByRole("link", { name: "Back to agents", exact: true }).click();return page; }

test("sdk/config.subagent.delete", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // Billing Specialist has the specialist as one of its two parents.
  const api = await open(context, page, fixture => seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [rootId, specialistId] }));
  const since = mark(api);
  // The request is held before Core processes it: the confirmation has closed by then.
  const held = api.hold(deleteSpecialist, { when: "before" });
  await confirmDelete(page);
  await held.held;
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  await expect(section(page).getByText("Deleting SDK Specialist…", { exact: true })).toBeVisible();
  expect(agentExists(api.state, specialistId)).toBe(true);
  held.release();

  // The specialist is gone from the list without a reload, the selection is cleared, and it is said once.
  await expectDeleted(page, "SDK Specialist was deleted.", ["Billing Specialist", "SDK Coordinator"]);
  // One DELETE at the specialist's address, and no other write. The delete was confirmed by reading the lists.
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  expect(callsTo(api, deleteSpecialist, since)[0].body).toEqual({});
  await expectCalls(api, agentsRead, { atLeast: 1 }, since);
  await expectCalls(api, `GET ${wirePaths.specialists}`, { atLeast: 1 }, since);
  expect(agentExists(api.state, specialistId)).toBe(false);
  // What was cached about it is gone too: an agent it was a parent of shows its saved parents.
  expect(savedParents(api.state, billingId)).toEqual([rootId]);
  await page.getByRole("link", { name: "Billing Specialist", exact: true }).click();
  await expect(heading(page)).toContainText("Billing Specialist");
  await expect(main(page).getByRole("list", { name: "Selected Parent agents", exact: true }).getByRole("listitem")).toHaveText(["SDK Coordinator"]);
  // Back does not return to the deleted agent's page.
  await backToList(page);await expect(agentRows(page)).toHaveText(["Billing Specialist", "SDK Coordinator"]);
  // The message belonged to the visit that followed the delete.
  await expect(catalogDelete(page)).toHaveCount(0);

  // Read from the wire after a reload: still gone, and its address answers as an unavailable agent.
  expect(await reloadAndReadBack(page, api, async reloaded => { await expect(reloaded.getByRole("link", { name: "Billing Specialist", exact: true })).toBeVisible();return agentRows(reloaded).allTextContents(); })).toEqual(["Billing Specialist", "SDK Coordinator"]);
  await page.goto(`${detailPath("config")}?provider=standalone&scopeType=tenant`);
  await expect(page.getByRole("heading", { name: "Agent unavailable", exact: true })).toBeVisible();
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.delete.error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const refusal of [
    // Core's own refusal: the user is neither the agent's creator nor a tenant admin.
    { name: "not permitted", prepare: (api: Api) => denyDelete(api.state, specialistId), arm: (_api: Api) => {}, reason: "Only its creator or a tenant admin can delete it." },
    { name: "refused for another reason", prepare: (_api: Api) => {}, arm: (api: Api) => api.failNth(deleteSpecialist, 1, 409), reason: "AgentFlow refused the request." },
  ]) {
    await test.step(refusal.name, async () => {
      const api = await open(context, page, refusal.prepare), since = mark(api);
      refusal.arm(api);
      await launcher(page).scrollIntoViewIfNeeded();
      await confirmDelete(page);
      // The reason is named where Delete agent was pressed, in view, and nothing was deleted.
      await expect(alert(page)).toHaveText(`Couldn’t delete SDK Specialist. ${refusal.reason} Nothing was deleted.`);
      await expect(alert(page)).toBeInViewport({ ratio: 1 });
      await expect(page.getByRole("alert")).toHaveCount(1);
      expect(await alert(page).innerText()).not.toMatch(uuid);
      await expectStillOpen(page, api);
      expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
      // The agent remains available for another attempt, from the same button, which has focus.
      await expect(launcher(page)).toBeEnabled();await expect(launcher(page)).toBeFocused();await expect(launcher(page)).toBeInViewport({ ratio: 1 });
      await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeEditable();
      // The page did not move to the list, and a reload still shows the agent.
      expect(await reloadAndReadBack(page, api, async reloaded => { await expect(heading(reloaded)).toContainText("SDK Specialist");return listShowsSpecialist(await backToList(reloaded)); })).toEqual(["SDK Coordinator", "SDK Specialist"]);
    });
  }

  await test.step("no definite answer: checked with a read before another attempt", async () => {
    const api = await open(context, page), since = mark(api);
    api.failNth(deleteSpecialist, 1, 503);
    await confirmDelete(page);
    // A 503 does not say whether the agent was deleted, so the page does not claim either.
    await expect(alert(page)).toHaveText("Couldn’t confirm that SDK Specialist was deleted. It may already be gone. Check before deleting again.");
    await expect(launcher(page)).toHaveCount(0);
    await expect(checkButton(page)).toBeFocused();await expect(alert(page)).toBeInViewport({ ratio: 1 });
    await expectStillOpen(page, api);
    const checked = mark(api);
    await checkButton(page).click();
    // The read shows it is still there: that is said, and Delete agent is offered again.
    await expect(alert(page)).toHaveText("SDK Specialist wasn’t deleted. It is still listed in AgentFlow.");
    await expectCalls(api, agentsRead, { atLeast: 1 }, checked);
    expectNoWrites(api, checked);
    await expect(launcher(page)).toBeEnabled();await expect(launcher(page)).toBeFocused();
    expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
    await expectStillOpen(page, api);
  });

  await test.step("at phone width the refusal is in view under the button", async () => {
    await page.setViewportSize({ width: 390, height: 844 });
    const api = await open(context, page, fixture => denyDelete(fixture.state, specialistId));
    await confirmDelete(page);
    await expect(alert(page)).toBeInViewport({ ratio: 1 });await expect(launcher(page)).toBeInViewport({ ratio: 1 });
    await expectStillOpen(page, api);
  });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.delete.retry", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(context, page), since = mark(api);
  api.failNth(deleteSpecialist, 1, 403);
  await confirmDelete(page);
  await expect(alert(page)).toContainText("Couldn’t delete SDK Specialist.");
  expect(callsTo(api, deleteSpecialist, since)).toHaveLength(1);
  // Trying again goes through the confirmation again; nothing is sent until it is confirmed.
  await launcher(page).click();
  await expect(confirmation(page)).toBeVisible();
  expect(callsTo(api, deleteSpecialist, since)).toHaveLength(1);
  await expect(cancelButton(page)).toBeFocused();
  await confirmButton(page).click();
  // The same agent, at the same address; this time it is deleted. The earlier failure is gone.
  await expectDeleted(page);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist, deleteSpecialist]);
  expect(agentExists(api.state, specialistId)).toBe(false);
  expect(await reloadAndReadBack(page, api, async reloaded => { await expect(reloaded.getByRole("link", { name: "SDK Coordinator", exact: true })).toBeVisible();return agentRows(reloaded).allTextContents(); })).toEqual(["SDK Coordinator"]);

  // A retry after a failed attempt that was cancelled sends nothing more.
  const second = await open(context, page), again = mark(second);
  second.failNth(deleteSpecialist, 1, 403);
  await confirmDelete(page);
  await expect(alert(page)).toBeVisible();
  await launcher(page).click();await cancelButton(page).click();
  expect(callsTo(second, deleteSpecialist, again)).toHaveLength(1);
  // The earlier refusal is still true, so it is still shown.
  await expect(alert(page)).toContainText("Couldn’t delete SDK Specialist.");
  await expectStillOpen(page, second);
  // It belonged to this visit: after leaving the agent and coming back it is not shown again.
  await backToList(page);await openSpecialist(page);
  await expect(launcher(page)).toBeVisible();await expect(page.getByRole("alert")).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.delete.restricted", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const noDelete = async () => {
    await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
    await expect(main(page).getByRole("heading", { name: "Agent relationships", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: /delete/i })).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "Delete agent", exact: true })).toHaveCount(0);
  };
  await test.step("the main agent", async () => {
    const { api } = await connect(context, page);
    await agentsReady(page);await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
    await expect(heading(page)).toContainText("SDK Coordinator");
    await noDelete();
    // Not in Edit either.
    await enterAgentEdit(page);await expect(descriptionBox(page)).toBeEditable();
    await noDelete();
    expect(callsTo(api, isDelete)).toEqual([]);
  });
  await test.step("a system agent", async () => {
    const { api } = await connect(context, page, undefined, fixture => seedSpecialist(fixture.state, { id: systemId, name: "System Helper", system: true }));
    await agentsReady(page);await page.getByRole("link", { name: "System Helper", exact: true }).click();
    await expect(heading(page)).toContainText("System Helper");
    await noDelete();
    expect(callsTo(api, isDelete)).toEqual([]);
  });
  await test.step("an agent created at another scope", async () => {
    // Created at the tenant, opened at a product: visible there, and not this scope's to delete.
    const { api } = await connect(context, page, productQuery);
    await openSpecialist(page);
    await noDelete();
    expect(callsTo(api, isDelete)).toEqual([]);
  });
  await test.step("the same agent at the scope that created it can be deleted", async () => {
    const api = await open(context, page, fixture => seedOwnership(fixture.state, specialistId, { scope_type: "product", scope_id: productId }), productQuery);
    await expect(launcher(page)).toBeEnabled();
    expect(callsTo(api, isDelete)).toEqual([]);
  });
  expect(warnings).toEqual([]);
});

test("deleting a scoped agent leaves binding cleanup to Core", async ({page, context}) => {
  const api = await open(context, page, fixture => {
    const scope = {scope_type: "product", scope_id: productId};
    seedOwnership(fixture.state, specialistId, scope);
    seedOwnership(fixture.state, billingId, scope);
  }, productQuery);
  const since = mark(api);
  await confirmDelete(page);
  await expect(page.getByRole("table", {name: "Agents", exact: true})).toBeVisible();
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  expect(agentExists(api.state, specialistId)).toBe(false);
  expect(api.state.effective.resource_bindings.map(binding => binding.resource_id)).toEqual([billingId]);
});

test("deleting a scoped agent never writes bindings even with stale scope data", async ({ page, context }) => {
  const scope = { scope_type: "product", scope_id: productId };
  const api = await open(context, page, fixture => seedOwnership(fixture.state, specialistId, scope), productQuery);
  const stale = [...api.state.effective.resource_bindings];
  let restored = false;
  api.setBeforeRequest(async () => {
    if (!restored && !agentExists(api.state, specialistId)) {
      api.state.effective.resource_bindings = [...stale];
      restored = true;
    }
  });
  const since = mark(api);
  await confirmDelete(page);
  await expect(page.getByRole("table", { name: "Agents", exact: true })).toBeVisible();
  expect(restored).toBe(true);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  expect(api.state.effective.resource_bindings).toEqual(stale);
});

test("sdk/config.agents.delete.busy", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  /** While the delete is in flight: nothing else can be started, and no second delete is sent. */
  const whilePending = async (api: Api, since: number, toggle: "Edit agent" | "Cancel" = "Edit agent") => {
    await expect(section(page).getByText("Deleting SDK Specialist…", { exact: true })).toBeVisible();
    // The button shows it is working and opens nothing, even when its own guard is the only thing in the way.
    await launcher(page).click({ force: true });
    await launcher(page).evaluate((button: HTMLButtonElement) => { button.disabled = false;button.click();button.click(); });
    await expect(page.getByRole("alertdialog")).toHaveCount(0);
    // The saving guard holds the rest of the page: Edit, and leaving.
    await expect(toggle === "Edit agent" ? page.getByRole("textbox", { name: "Name", exact: true }) : page.getByRole("button", { name: toggle, exact: true })).toBeDisabled();
    await page.getByRole("link", { name: "Back to agents", exact: true }).click();
    await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator('a[href*="/instructions"]').click();
    await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
    await expect(heading(page)).toContainText("SDK Specialist");
    await expect(leaveDialog(page)).toHaveCount(0);
    expect(callsTo(api, deleteSpecialist, since)).toHaveLength(1);
  };
  await test.step("success clears the selection", async () => {
    const api = await open(context, page), since = mark(api);
    const held = api.hold(deleteSpecialist);
    await confirmDelete(page);
    await held.held;
    await whilePending(api, since);
    held.release();
    await expectDeleted(page);
    expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  });
  await test.step("an error stays with the same agent, in Edit, with the draft kept", async () => {
    const api = await open(context, page, fixture => denyDelete(fixture.state, specialistId)), since = mark(api);
    await enterAgentEdit(page);await descriptionBox(page).fill("Edited and not saved");
    const held = api.hold(deleteSpecialist);
    await confirmDelete(page);
    await held.held;
    await whilePending(api, since, "Cancel");
    // The draft cannot be saved or changed while the delete is in flight.
    await expect(page.getByRole("button", { name: "Save changes", exact: true })).toBeDisabled();
    await expect(descriptionBox(page)).toBeDisabled();
    held.release();
    await expect(alert(page)).toHaveText("Couldn’t delete SDK Specialist. Only its creator or a tenant admin can delete it. Nothing was deleted.");
    await expectStillOpen(page, api);
    // Still editing the same agent, with the draft as it was, and everything usable again.
    await expect(descriptionBox(page)).toHaveValue("Edited and not saved");
    await expect(page.getByRole("button", { name: "Save changes", exact: true })).toBeEnabled();
    await expect(launcher(page)).toBeEnabled();
    expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  });
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.delete.confirmation-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  await test.step("accepted, and the lists could not be read", async () => {
    const api = await open(context, page), since = mark(api);
    // Core deletes the agent; the read that would confirm it fails, and so does the first check.
    api.failAfter({ write: deleteSpecialist, read: agentsRead, times: 2 });
    await confirmDelete(page);
    // The delete is not reported as failed, and it is not offered again blind.
    await expect(alert(page)).toHaveText("Couldn’t confirm that SDK Specialist was deleted. It may already be gone. Check before deleting again.");
    await expect(alert(page)).toBeInViewport({ ratio: 1 });
    await expect(launcher(page)).toHaveCount(0);
    await expect(checkButton(page)).toBeFocused();
    await expect(page).toHaveURL(new RegExp(`/${specialistId}/config(\\?|$)`));
    expect(agentExists(api.state, specialistId)).toBe(false);
    expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
    // A check that cannot read either changes nothing and says so.
    await checkButton(page).click();
    await expect(alert(page)).toHaveText("Still couldn’t check whether SDK Specialist was deleted. It may already be gone.");
    await expect(launcher(page)).toHaveCount(0);await expect(checkButton(page)).toBeFocused();
    // The check that can read finds it gone: the delete is then reported as done.
    const checked = mark(api);
    await checkButton(page).click();
    await expectDeleted(page);
    await expectCalls(api, agentsRead, { atLeast: 1 }, checked);
    // One DELETE in all: nothing was sent again.
    expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
    expect(await reloadAndReadBack(page, api, async reloaded => { await expect(reloaded.getByRole("link", { name: "SDK Coordinator", exact: true })).toBeVisible();return agentRows(reloaded).allTextContents(); })).toEqual(["SDK Coordinator"]);
  });
  await test.step("accepted, and the lists still show the agent", async () => {
    const api = await open(context, page), since = mark(api);
    // Core answers 204 and the agent is still listed afterwards.
    api.setWritesEnabled(false);
    await confirmDelete(page);
    await expect(alert(page)).toHaveText("AgentFlow accepted the delete, but SDK Specialist is still listed. Check before deleting again.");
    await expect(launcher(page)).toHaveCount(0);
    await expectStillOpen(page, api);
    // Checking again reads; it does not delete again. Still listed: Delete agent is offered again.
    await checkButton(page).click();
    await expect(alert(page)).toHaveText("SDK Specialist wasn’t deleted. It is still listed in AgentFlow.");
    await expect(launcher(page)).toBeEnabled();
    expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
    // Now a real delete, through the confirmation again.
    api.setWritesEnabled(true);
    await confirmDelete(page);
    await expectDeleted(page);
    expect(writeSequence(api, since)).toEqual([deleteSpecialist, deleteSpecialist]);
  });
  expect(warnings).toEqual([]);
});

// ---- Beyond the manifest -----------------------------------------------------------------------

test("p17/confirming twice sends one delete", async ({ page, context }) => {
  const api = await open(context, page), since = mark(api);
  const held = api.hold(deleteSpecialist);
  await launcher(page).click();
  await expect(confirmation(page)).toBeVisible();
  // Two activations in the same task, as a double click or a held Enter gives.
  await confirmButton(page).evaluate((button: HTMLButtonElement) => { button.click();button.click(); });
  await held.held;
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  held.release();
  await expectDeleted(page);
  expect(writes(api, since).map(call => call.method)).toEqual(["DELETE"]);
});

test("p17/an agent already deleted elsewhere is reported as gone, not as an error", async ({ page, context }) => {
  const api = await open(context, page), since = mark(api);
  // Deleted from another session after this page loaded: Core now answers 404 "Sub-agent not found".
  await api.fetcher(`https://sdk.example.invalid${wirePaths.specialist}`, { method: "DELETE" });
  expect(agentExists(api.state, specialistId)).toBe(false);
  const mine = mark(api);
  await confirmDelete(page);
  await expectDeleted(page, "SDK Specialist had already been deleted.");
  // One request from this page; the 404 was settled by reading the lists, not by sending again.
  expect(writeSequence(api, mine)).toEqual([deleteSpecialist]);
  await expectCalls(api, agentsRead, { atLeast: 1 }, mine);
  expect(since).toBeLessThan(mine);
});

test("p17/deleting during Edit drops the draft without asking and writes nothing after", async ({ page, context }) => {
  const api = await open(context, page), since = mark(api);
  await enterAgentEdit(page);await descriptionBox(page).fill("Edited and not saved");
  await confirmDelete(page);
  await expectDeleted(page);
  // No leave dialog offered to save a deleted agent, and the only write was the delete.
  await expect(leaveDialog(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  // Nothing is left of the Edit: the next agent opens outside Edit, and leaving it asks nothing.
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(heading(page)).toContainText("SDK Coordinator");
  await expectAgentReadState(page);
  await backToList(page);
  await expect(leaveDialog(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
});

test("p17/while a delete is unconfirmed, leaving with a draft does not offer to save it", async ({ page, context }) => {
  const api = await open(context, page), since = mark(api);
  await enterAgentEdit(page);await descriptionBox(page).fill("Edited and not saved");
  api.failAfter({ write: deleteSpecialist, read: agentsRead, times: 1 });
  await confirmDelete(page);
  await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
  await backToList(page);
  await expect(leaveDialog(page)).toBeVisible();
  await expect(leaveDialog(page)).toContainText("SDK Specialist may have been deleted, so these changes can’t be saved until that is checked.");
  await expect(leaveDialog(page).getByRole("button", { name: "Save changes", exact: true })).toBeDisabled();
  await leaveDialog(page).getByRole("button", { name: "Close dialog", exact: true }).click();
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  // Once the check finds it gone, the page goes to the list without asking about the draft.
  await checkButton(page).click();
  await expectDeleted(page);
  await expect(leaveDialog(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
});

test("p17/a delete that failed in transit is checked, not sent again blind", async ({ page, context }) => {
  const api = await open(context, page), since = mark(api);
  // The connection drops while the request is on its way: the browser reports a failed fetch.
  let dropped = 0;
  const drop = async (route: Route) => { if (route.request().method() !== "DELETE") return route.fallback();dropped++;await route.abort("connectionreset"); };
  await context.route(`**${wirePaths.specialist}`, drop);
  await confirmDelete(page);
  // A failed fetch does not prove the request never arrived, so it is checked, not retried blind.
  await expect(alert(page)).toHaveText("Couldn’t confirm that SDK Specialist was deleted. It may already be gone. Check before deleting again.");
  expect(dropped).toBe(1);
  await context.unroute(`**${wirePaths.specialist}`, drop);
  await checkButton(page).click();
  await expect(alert(page)).toHaveText("SDK Specialist wasn’t deleted. It is still listed in AgentFlow.");
  // Nothing was sent again, by the page or by the check.
  expect(dropped).toBe(1);expect(callsTo(api, deleteSpecialist, since)).toHaveLength(0);
  await expectStillOpen(page, api);
});

test("p17/Delete agent does not start while a parent change is being saved", async ({ page, context }) => {
  const api = await open(context, page, fixture => seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist" })), since = mark(api);
  await enterAgentEdit(page);
  const addParent = `PUT /api/v1/agents/${billingId}/sub-agents/${specialistId}`;
  const held = api.hold(addParent);
  try {
    await main(page).getByRole("combobox", { name: "Parent agents", exact: true }).fill("Billing Specialist");
    const picker = parentPicker(page);
    await expect(picker.getByRole("option")).toHaveCount(1);
    await picker.getByRole("option", { name: /^Billing Specialist/ }).click();
    await expectCalls(api, addParent, 1, since);
    await held.held;
    await launcher(page).evaluate((button: HTMLButtonElement) => button.click());
    await expect(page.getByRole("alertdialog")).toHaveCount(0);
  } finally {
    held.release();
  }
  await expect(main(page).getByText("Added Billing Specialist as a parent. Saved.", { exact: true })).toBeVisible();
  // Once it has settled, the confirmation opens as usual.
  await launcher(page).evaluate((button: HTMLButtonElement) => button.click());
  await expect(confirmation(page)).toBeVisible();
  expect(callsTo(api, isDelete, since)).toEqual([]);
});

test("p17/a delete that does not answer in time is unknown, and the page is released", async ({ page, context }) => {
  await page.clock.install();
  const api = await open(context, page), since = mark(api);
  api.setWaitLimit(120_000);
  // Core does not answer. The request is not processed until the hold is released.
  const held = api.hold(deleteSpecialist, { when: "before" });
  await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1_000));
  await confirmDelete(page);
  await held.held;
  await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeDisabled();
  await page.clock.runFor(14_000);
  await expect(section(page).getByText("Deleting SDK Specialist…", { exact: true })).toBeVisible();await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeDisabled();
  // After 15 seconds the page stops waiting. It does not say the delete failed, and nothing stays held.
  await page.clock.runFor(2_000);
  await expect(alert(page)).toHaveText("Couldn’t confirm that SDK Specialist was deleted. It may already be gone. Check before deleting again.");
  await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeEditable();await expect(launcher(page)).toHaveCount(0);await expect(checkButton(page)).toBeFocused();
  // While the request is unanswered a check that still lists the agent settles nothing: Delete agent is not offered again.
  await checkButton(page).click();
  await expect(alert(page)).toHaveText("SDK Specialist is still listed, but the delete request hasn’t answered yet. Check again in a moment.");
  await expect(launcher(page)).toHaveCount(0);await expect(checkButton(page)).toBeVisible();
  // The late answer arrives: Core deleted the agent. What it did is read, without a second request, and the page says it.
  held.release();
  await expect.poll(() => agentExists(api.state, specialistId)).toBe(false);
  await expectDeleted(page);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
});

test("p17/the agents list settles an unconfirmed delete by reading, and stops showing the agent", async ({ page, context }) => {
  const api = await open(context, page), since = mark(api);
  api.failAfter({ write: deleteSpecialist, read: agentsRead, times: 1 });
  await confirmDelete(page);
  await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
  // Leaving without checking: the list reads the lists itself, with no write.
  await backToList(page);
  await expect(agentRows(page)).toHaveText(["SDK Coordinator"]);
  await expect(catalogDelete(page)).toHaveText("SDK Specialist was deleted.");
  await expect(announced(page)).toHaveText("SDK Specialist was deleted.");
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
});

test("p17/a message about a deleted agent's availability is not left above the list", async ({ page, context }) => {
  const api = await open(context, page, fixture => seedOwnership(fixture.state, specialistId, { scope_type: "product", scope_id: productId }), productQuery);
  // An availability change for the specialist is refused, and says so in the table.
  await backToList(page);
  api.failNth("PUT /api/v1/admin/scopes/resource-bindings", 1, 403);
  await page.getByRole("switch", { name: "Available: SDK Specialist", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Couldn’t change availability for SDK Specialist.");
  await openSpecialist(page);
  await confirmDelete(page);
  await expectDeleted(page);
});

test("p17/at phone width the line that says a delete is running is in view", async ({ page, context }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const api = await open(context, page);
  const held = api.hold(deleteSpecialist);
  await launcher(page).scrollIntoViewIfNeeded();
  await confirmDelete(page);
  await held.held;
  await expect(section(page).getByText("Deleting SDK Specialist…", { exact: true })).toBeInViewport({ ratio: 0.9 });
  await expect(launcher(page)).toBeInViewport({ ratio: 1 });
  held.release();
  await expectDeleted(page);
});

// ---- Review round 1 (PR #38) -------------------------------------------------------------------

test("p17/a confirmation left open is closed by leaving the agent with browser Back", async ({ page, context }) => {
  const api = await open(context, page, fixture => seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist" })), since = mark(api);
  await launcher(page).click();
  await expect(confirmation(page)).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(new RegExp(`${agentsPath}(\\?|$)`));
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  // Delete agent works on another agent: its own confirmation opens.
  await page.getByRole("link", { name: "Billing Specialist", exact: true }).click();
  await expect(heading(page)).toContainText("Billing Specialist");
  await launcher(page).click();
  await expect(confirmation(page, "Billing Specialist")).toBeVisible();
  await cancelButton(page).click();
  // Opening the first agent again does not reopen a confirmation nobody asked for.
  await backToList(page);await openSpecialist(page);
  await expect(launcher(page)).toBeVisible();
  await expect(main(page).getByRole("heading", { name: "Agent relationships", exact: true })).toBeVisible();
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  // And Delete agent still opens it when asked.
  await launcher(page).click();
  await expect(confirmation(page)).toBeVisible();
  await cancelButton(page).click();
  // Back to another section of the same agent takes the Config page away with its confirmation: returning to Config does not reopen it.
  const sections = page.getByRole("navigation", { name: "Agent sections", exact: true });
  await sections.locator('a[href*="/instructions"]').click();
  await expect(page).toHaveURL(/\/instructions(\?|$)/);
  await sections.getByRole("link", { name: "Agent Settings", exact: true }).click();
  await launcher(page).click();
  await expect(confirmation(page)).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(/\/instructions(\?|$)/);
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  await sections.getByRole("link", { name: "Agent Settings", exact: true }).click();
  await expect(launcher(page)).toBeVisible();
  await expect(main(page).getByRole("heading", { name: "Agent relationships", exact: true })).toBeVisible();
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  expect(callsTo(api, isDelete, since)).toEqual([]);
});

test("p17/after its only parent is deleted, a child agent still opens, and the confirmation said it would have no parent", async ({ page, context }) => {
  // Billing Specialist's only parent is the specialist, and it is listed under it.
  const api = await open(context, page, fixture => {
    listSpecialistAsCore(fixture.state);
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [specialistId] });
    fixture.state.parents.set(billingId, specialistId);
  });
  const since = mark(api);
  await launcher(page).click();
  await expect(confirmation(page)).toContainText("Billing Specialist will be left with no parent agent, so no agent will hand work to it.");
  await expect(confirmation(page)).not.toContainText("will no longer have it as a parent agent");
  expectNoWrites(api, since);
  await confirmButton(page).click();
  await expectDeleted(page, "SDK Specialist was deleted.", ["Billing Specialist", "SDK Coordinator"]);
  // Core keeps the child with no parent. It opens: nothing is requested under the deleted agent.
  expect(agentExists(api.state, billingId)).toBe(true);expect(savedParents(api.state, billingId)).toEqual([]);
  const opened = mark(api);
  await page.getByRole("link", { name: "Billing Specialist", exact: true }).click();
  await expect(heading(page)).toContainText("Billing Specialist");
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toHaveCount(0);
  expect(callsTo(api, call => call.path.includes(specialistId), opened)).toEqual([]);
  // The same after a reload, when the catalog is read from the wire.
  await page.reload();
  await expect(heading(page)).toContainText("Billing Specialist");
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toHaveCount(0);
});

test("p17/the confirmation tells apart a child that keeps another parent, and says so when it cannot tell", async ({ page, context }) => {
  const otherId = "90000000-0000-4000-8000-000000000022";
  const api = await open(context, page, fixture => {
    listSpecialistAsCore(fixture.state);
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [specialistId] });
    seedSpecialist(fixture.state, { id: otherId, name: "Claims Specialist", parentIds: [specialistId, rootId] });
    fixture.state.parents.set(billingId, specialistId);fixture.state.parents.set(otherId, specialistId);
  });
  await launcher(page).click();
  await expect(confirmation(page)).toContainText("Billing Specialist will be left with no parent agent, so no agent will hand work to it.");
  await expect(confirmation(page)).toContainText("Claims Specialist will no longer have it as a parent agent.");
  await cancelButton(page).click();
  // The saved parents of a child cannot be read: the confirmation still opens, and does not claim either way.
  const second = await open(context, page, fixture => {
    listSpecialistAsCore(fixture.state);
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [specialistId] });
    fixture.state.parents.set(billingId, specialistId);
  });
  second.failNth(`GET /api/v1/agents/${billingId}`, 1, 500);
  await launcher(page).click();
  await expect(confirmation(page)).toContainText("Billing Specialist will no longer have it as a parent agent. If it has no other parent agent, it will be left with none.");
  expect(callsTo(api, isDelete)).toEqual([]);expect(callsTo(second, isDelete)).toEqual([]);
});

test("p17/while a delete is unconfirmed, Save changes writes nothing until the delete is checked", async ({ page, context }) => {
  const api = await open(context, page), since = mark(api);
  await enterAgentEdit(page);await descriptionBox(page).fill("Edited and not saved");
  api.failNth(deleteSpecialist, 1, 503);
  await confirmDelete(page);
  await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
  const save = page.getByRole("button", { name: "Save changes", exact: true });
  await save.click();
  // Refused before anything is sent, with the reason and what to do.
  await expect(page.getByRole("alert").filter({ hasText: "Check whether this agent was deleted" })).toHaveText("Check whether this agent was deleted, under Delete agent, before saving. Nothing was saved. Your unsaved changes are still available.");
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  await expect(descriptionBox(page)).toHaveValue("Edited and not saved");
  // The check finds the agent still listed: now the same Save is sent.
  await checkButton(page).click();
  await expect(alert(page)).toHaveText("SDK Specialist wasn’t deleted. It is still listed in AgentFlow.");
  await save.click();
  await expect.poll(() => writeSequence(api, since).length).toBeGreaterThan(1);
  expect(writeSequence(api, since)[0]).toBe(deleteSpecialist);
  expect(writeSequence(api, since).slice(1).every(write => write.startsWith("PATCH "))).toBe(true);
});

test("p17/a delete that timed out stays unconfirmed on the agents list until its answer arrives", async ({ page, context }) => {
  await page.clock.install();
  const api = await open(context, page), since = mark(api);
  api.setWaitLimit(120_000);
  const held = api.hold(deleteSpecialist, { when: "before" });
  await confirmDelete(page);
  await held.held;
  await page.clock.runFor(16_000);
  await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
  // On the list the agent is still shown: the lists still have it, and nothing claims it was deleted.
  await backToList(page);
  await expect(agentRows(page)).toHaveText(["SDK Coordinator", "SDK Specialist"]);
  await expect(catalogDelete(page)).toHaveCount(0);
  // Its page still holds the delete as unconfirmed: the outcome is not known yet.
  await openSpecialist(page);
  await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
  await expect(launcher(page)).toHaveCount(0);
  await backToList(page);
  // The answer arrives: Core deleted it. The list is read again and ends in the deleted state, with no reload and no error.
  held.release();
  await expect.poll(() => agentExists(api.state, specialistId)).toBe(false);
  await expect(agentRows(page)).toHaveText(["SDK Coordinator"]);
  await expect(catalogDelete(page)).toHaveText("SDK Specialist was deleted.");
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
});

test("p17/preview mode offers no delete, in read mode or in Edit", async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
  await page.goto(agentsPath);
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  const noDelete = async () => {
    await expect(main(page).getByRole("heading", { name: "Agent relationships", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: /delete/i })).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "Delete agent", exact: true })).toHaveCount(0);
  };
  await noDelete();
  await enterAgentEdit(page);await expect(descriptionBox(page)).toBeEditable();
  await noDelete();
});

test("p17/after a delete, browser Back does not return to the deleted agent", async ({ page, context }) => {
  const api = await open(context, page);
  await confirmDelete(page);
  await expectDeleted(page);
  // The deleted agent's address was replaced by the list, so Back goes to what came before it: the list.
  await page.goBack();
  await expect(page).toHaveURL(new RegExp(`${agentsPath}(\\?|$)`));
  await expect(agentRows(page)).toHaveText(["SDK Coordinator"]);
  await expect(page.getByRole("heading", { name: "Agent unavailable", exact: true })).toHaveCount(0);
  expect(agentExists(api.state, specialistId)).toBe(false);
});

test("p17/while a save is running, Delete agent is disabled and, forced, opens nothing", async ({ page, context }) => {
  const api = await open(context, page), since = mark(api);
  await enterAgentEdit(page);await descriptionBox(page).fill("Edited and being saved");
  const held = api.hold(`PATCH ${wirePaths.specialist}`);
  await page.getByRole("button", { name: "Save changes", exact: true }).click();
  await held.held;
  // The control says it cannot be used.
  await expect(launcher(page)).toBeDisabled();
  // And the action itself refuses, with the control's own guard taken away.
  await launcher(page).evaluate((button: HTMLButtonElement) => { button.disabled = false;button.click(); });
  await expect(launcher(page)).toBeEnabled();
  await page.waitForTimeout(300);
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  held.release();
  await expect(main(page).getByText("Changes saved.", { exact: true })).toBeVisible();
  // Once the save has settled, the control is enabled again by itself and opens the confirmation.
  await expect(launcher(page)).toBeEnabled();
  await launcher(page).click();
  await expect(confirmation(page)).toBeVisible();
  expect(callsTo(api, isDelete, since)).toEqual([]);
});

test("p17/a delete in flight is a status with a spinner on its button; a refusal is critical and an unknown outcome a warning", async ({ page, context }) => {
  const api = await open(context, page, fixture => denyDelete(fixture.state, specialistId));
  const held = api.hold(deleteSpecialist, { when: "before" });
  await confirmDelete(page);
  await held.held;
  await expect(section(page).getByRole("status").filter({ hasText: "Deleting SDK Specialist…" })).toBeVisible();
  await expect(section(page).locator("acorn-button[loading]").getByRole("button", { name: "Delete agent", exact: true })).toHaveCount(1);
  await expect(section(page).getByRole("alert")).toHaveCount(0);
  held.release();
  // Refused: critical, and the spinner is gone.
  await expect(alert(page)).toContainText("Couldn’t delete SDK Specialist.");
  await expect(section(page).locator("acorn-inline-alert[tone=critical]")).toHaveCount(1);
  await expect(section(page).locator("acorn-inline-alert[tone=warning]")).toHaveCount(0);
  await expect(section(page).locator("acorn-button[loading]")).toHaveCount(0);
  await expect(section(page).getByRole("status")).toHaveCount(0);
  // Unknown: a warning, with the check as its action, which shows a spinner while it reads.
  const second = await open(context, page);
  second.failNth(deleteSpecialist, 1, 503);
  await confirmDelete(page);
  await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
  await expect(section(page).locator("acorn-inline-alert[tone=warning]")).toHaveCount(1);
  await expect(section(page).locator("acorn-inline-alert[tone=critical]")).toHaveCount(0);
  const read = second.hold(agentsRead);
  await checkButton(page).click();
  await read.held;
  await expect(section(page).locator("acorn-button[loading]").getByRole("button", { name: "Check whether it was deleted", exact: true })).toHaveCount(1);
  read.release();
  // Still listed: said as critical, since the delete did not happen.
  await expect(alert(page)).toHaveText("SDK Specialist wasn’t deleted. It is still listed in AgentFlow.");
  await expect(section(page).locator("acorn-inline-alert[tone=critical]")).toHaveCount(1);
});

test("p17/an agent with no parent is deleted at its own address, and a refusal there names the tenant admin", async ({ page, context }) => {
  const looseId = "90000000-0000-4000-8000-000000000024";
  const prepare = (deny: boolean) => (fixture: Api) => {
    fixture.roots.push({ id: looseId, name: "loose-agent", display_name: "Loose Agent", description: "No parent", metadata: {}, is_system: false });
    fixture.configs[looseId] = { ...fixture.configs[rootId], name: "loose-agent" };
    fixture.state.prompts.set(looseId, fixture.state.prompts.get(rootId)!);
    if (deny) denyDelete(fixture.state, looseId);
  };
  const openLoose = async (deny: boolean) => {
    const { api } = await connect(context, page, undefined, prepare(deny));
    await agentsReady(page);await page.getByRole("link", { name: "Loose Agent", exact: true }).click();
    await expect(heading(page)).toContainText("Loose Agent");
    await expect(launcher(page)).toBeVisible();
    return api;
  };
  const denied = await openLoose(true), since = mark(denied);
  await confirmDelete(page, "Loose Agent");
  await expect(alert(page)).toHaveText("Couldn’t delete Loose Agent. Only its creator or a tenant admin can delete it. Nothing was deleted.");
  expect(writeSequence(denied, since)).toEqual([`DELETE /api/v1/agents/${looseId}`]);
  expect(agentExists(denied.state, looseId)).toBe(true);
  const allowed = await openLoose(false), again = mark(allowed);
  await confirmDelete(page, "Loose Agent");
  await expectDeleted(page, "Loose Agent was deleted.", ["SDK Coordinator", "SDK Specialist"]);
  expect(writeSequence(allowed, again)).toEqual([`DELETE /api/v1/agents/${looseId}`]);
});

// ---- Review round 2 (PR #38) -------------------------------------------------------------------

test("p17/a child opened earlier shows no parent after its only parent is deleted", async ({ page, context }) => {
  await open(context, page, fixture => {
    listSpecialistAsCore(fixture.state);
    seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist", parentIds: [specialistId] });
    fixture.state.parents.set(billingId, specialistId);
  });
  // Open the child first, in Edit, so that its parents are read and kept for this session.
  await backToList(page);
  await page.getByRole("link", { name: "Billing Specialist", exact: true }).click();
  await expect(heading(page)).toContainText("Billing Specialist");
  await enterAgentEdit(page);
  await expect(main(page).getByRole("button", { name: "Remove SDK Specialist", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(main(page).getByRole("list", { name: "Selected Parent agents", exact: true }).getByRole("listitem")).toHaveText(["SDK Specialist"]);
  // Delete its only parent, then open the child again.
  await backToList(page);await openSpecialist(page);
  await confirmDelete(page);
  await expectDeleted(page, "SDK Specialist was deleted.", ["Billing Specialist", "SDK Coordinator"]);
  await page.getByRole("link", { name: "Billing Specialist", exact: true }).click();
  await expect(heading(page)).toContainText("Billing Specialist");
  await expect(main(page).getByRole("heading", { name: "Agent relationships", exact: true })).toBeVisible();
  // It has no parent now, and the page says so: nothing about an agent "not shown in this workspace".
  await expect(main(page).getByRole("textbox", { name: "Parent agents", exact: true })).toHaveValue("None");
  await expect(main(page).getByText(/not shown in this workspace/)).toHaveCount(0);
});

test("p17/a check that never answers gives the page back at its time limit", async ({ page, context }) => {
  await page.clock.install();
  const api = await open(context, page), since = mark(api);
  api.setWaitLimit(120_000);
  api.failNth(deleteSpecialist, 1, 503);
  await confirmDelete(page);
  await expect(checkButton(page)).toBeVisible();
  // The read the check makes is never answered.
  const held = api.hold(agentsRead, { when: "before" });
  await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1_000));
  await checkButton(page).click();
  await held.held;
  await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeDisabled();
  await page.clock.runFor(14_000);
  await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeDisabled();
  // After 15 seconds the check gives up: nothing new is known, and nothing stays held.
  await page.clock.runFor(2_000);
  await expect(alert(page)).toHaveText("Still couldn’t check whether SDK Specialist was deleted. It may already be gone.");
  await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeEditable();await expect(checkButton(page)).toBeEnabled();await expect(launcher(page)).toHaveCount(0);
  held.release();
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
});

test("p17/the confirmation words several children in the plural, and lists them when there are many", async ({ page, context }) => {
  const ids = ["90000000-0000-4000-8000-000000000031", "90000000-0000-4000-8000-000000000032", "90000000-0000-4000-8000-000000000033", "90000000-0000-4000-8000-000000000034"];
  const seed = (count: number) => (fixture: Api) => {
    listSpecialistAsCore(fixture.state);
    ["Alpha Agent", "Bravo Agent", "Charlie Agent", "Delta Agent"].slice(0, count).forEach((name, index) => {
      // The first two have no other parent; the rest keep the main agent.
      seedSpecialist(fixture.state, { id: ids[index], name, parentIds: index < 2 ? [specialistId] : [specialistId, rootId] });
      fixture.state.parents.set(ids[index], specialistId);
    });
  };
  // Two children with no other parent: one sentence, in the plural.
  await open(context, page, seed(2));
  await launcher(page).click();
  await expect(confirmation(page)).toContainText("Alpha Agent and Bravo Agent will be left with no parent agent, so no agent will hand work to them.");
  await expect(confirmation(page).getByRole("list")).toHaveCount(0);
  await cancelButton(page).click();
  // Four children: each statement introduces a list of names, and the two kinds stay apart.
  await page.setViewportSize({ width: 390, height: 844 });
  const api = await open(context, page, seed(4));
  await launcher(page).click();
  const orphans = confirmation(page).getByRole("list", { name: "These agents will be left with no parent agent, so no agent will hand work to them:", exact: true });
  const kept = confirmation(page).getByRole("list", { name: "These agents will no longer have it as a parent agent:", exact: true });
  await expect(orphans.getByRole("listitem")).toHaveText(["Alpha Agent", "Bravo Agent"]);
  await expect(kept.getByRole("listitem")).toHaveText(["Charlie Agent", "Delta Agent"]);
  await expect(confirmation(page)).not.toContainText("Alpha Agent and Bravo Agent");
  // Still wholly on screen at phone width, with its buttons.
  await expect(confirmation(page)).toBeInViewport({ ratio: 1 });await expect(confirmButton(page)).toBeInViewport({ ratio: 1 });
  expect(callsTo(api, isDelete)).toEqual([]);
});

// ---- With P07 merged ---------------------------------------------------------------------------

test("p17/deleting an agent whose scope setup is still pending leaves only the deleted status on the list", async ({ page, context }) => {
  const name = "Weekly planner", createdId = "90000000-0000-4000-8000-000000000101", bindingPut = "PUT /api/v1/admin/scopes/resource-bindings";
  const pendingNotice = main(page).locator("acorn-inline-alert").filter({ hasText: `${name} was created, but its scope setup isn’t finished.` });
  // The division owns the agent, but product suppression is still unfinished. At product scope,
  // the catalog can confirm the sole setup step and correctly remove the pending notice.
  const owner = { scope_type: "division", scope_id: "division-support" };
  const scopeQuery = "provider=standalone&scopeType=division&scopeId=division-support";
  const { api } = await connect(context, page, scopeQuery, fixture => { hierarchy(fixture);seedCreationCatalogs(fixture.state); });
  let lost = false;
  api.setBeforeRequest(async call => {
    if (lost || call.method !== "PUT" || !call.path.endsWith("/resource-bindings")) return;
    lost = true;
    seedOwnership(api.state, createdId, owner);
    api.failNth(candidate => candidate === call, 1, 503);
  });
  await agentsReady(page);
  await page.getByRole("button", { name: "New agent", exact: true }).click();
  await page.getByRole("textbox", { name: "Name", exact: true }).fill(name);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Plans the week from open requests.");
  await page.getByRole("button", { name: "Create agent", exact: true }).click();
  const creation = page.getByRole("dialog", { name: "New agent", exact: true });
  await expect(creation.getByRole("alert").filter({ hasText: `${name} was created, but its scope setup isn’t finished.` })).toBeVisible();
  await creation.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(page.getByRole("link", { name, exact: true })).toBeVisible();
  await expect(pendingNotice).toBeVisible();
  expect(lost).toBe(true);
  // Open it and delete it.
  await page.getByRole("link", { name, exact: true }).click();
  await expect(heading(page)).toContainText(name);
  await expect(launcher(page)).toBeVisible();
  const since = mark(api);
  await confirmDelete(page, name);
  await expectDeleted(page, `${name} was deleted.`, ["SDK Coordinator", "SDK Specialist"]);
  expect(agentExists(api.state, createdId)).toBe(false);
  await expect(pendingNotice).toHaveCount(0);
  await expect(main(page).getByRole("button", { name: "Finish scope setup", exact: true })).toHaveCount(0);
  await expect(main(page).locator('acorn-inline-alert:not([tone="success"])')).toHaveCount(0);
  await expect(main(page).getByText(/scope setup/i)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([`DELETE /api/v1/agents/${createdId}`]);
  expect(api.state.effective.resource_bindings.some(binding => binding.resource_id === createdId)).toBe(false);
});

// ---- Fix C: the low follow-ups left at merge (PR #38: N4 and the F4 residue) ---------------------

/** Console diagnostics that must stay empty: Acorn's and Vue's. */
function diagnostics(page: Page) {
  const found: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && (message.text().includes("acorn-") || message.text().includes("[Vue warn]"))) found.push(message.text()); });
  return found;
}
// The Delete agent section alone says the agent may be gone. A held change says what is blocked and the one next step.
const heldReason = "Check whether this agent was deleted, under Delete agent, before saving.";
const heldStep = "Check whether this agent was deleted, under Delete agent, first.";
const parentPicker = (page: Page) => page.getByRole("listbox", { name: "Parent agents", exact: true });
/** On a held page the possibility that the agent is gone is said once, by the Delete agent section. */
async function saidOnce(page: Page) {
  await expect(main(page).getByRole("alert").filter({ hasText: /may (already be gone|have been deleted)/ })).toHaveCount(1);
  await expect(alert(page)).toContainText("It may already be gone.");
}
const sectionLink = (page: Page, name: string) => page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: new RegExp(`^${name}`) });
const saveChanges = (page: Page) => page.getByRole("button", { name: "Save changes", exact: true });
const refusedSave = (page: Page) => page.getByRole("alert").filter({ hasText: heldReason });

test("p17/an agent Core said it deleted is not shown on the list, though the confirming read and the list's own read both fail", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const api = await open(context, page), since = mark(api);
  // Core answers 204; the read that would confirm it fails, and so does the read the agents list makes on arriving.
  api.failAfter({ write: deleteSpecialist, read: agentsRead, times: 2 });
  await confirmDelete(page);
  await expect(alert(page)).toHaveText("Couldn’t confirm that SDK Specialist was deleted. It may already be gone. Check before deleting again.");
  await backToList(page);
  // The app knows it was deleted: it is not listed, the list says so once, and nothing is an error.
  await expect(agentRows(page)).toHaveText(["SDK Coordinator"]);
  await expect(catalogDelete(page)).toHaveText("SDK Specialist was deleted.");
  await expect(announced(page)).toHaveText("SDK Specialist was deleted.");
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expectCalls(api, agentsRead, { atLeast: 2 }, since);
  // It stays that way while reads keep failing, and nothing is sent again.
  await page.waitForTimeout(300);
  await expect(agentRows(page)).toHaveText(["SDK Coordinator"]);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  // Opening the remaining agent and coming back makes the read that settles it; the list is unchanged, with no second announcement of the delete.
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(heading(page)).toContainText("SDK Coordinator");
  const settled = mark(api);
  await backToList(page);
  await expect(agentRows(page)).toHaveText(["SDK Coordinator"]);
  await expectCalls(api, agentsRead, { atLeast: 1 }, settled);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  expect(await reloadAndReadBack(page, api, async reloaded => { await expect(reloaded.getByRole("link", { name: "SDK Coordinator", exact: true })).toBeVisible();return agentRows(reloaded).allTextContents(); })).toEqual(["SDK Coordinator"]);
  expect(warnings).toEqual([]);
});

test("p17/while a delete is unconfirmed every save to that agent is refused with one reason: Instructions, an assignment and a parent change", async ({ page, context }) => {
  const warnings = diagnostics(page);

  async function chooseBillingParent() {
    await main(page).getByRole("combobox", { name: "Parent agents", exact: true }).fill("Billing Specialist");
    const picker = parentPicker(page);
    await expect(picker.getByRole("option")).toHaveCount(1);
    await picker.getByRole("option", { name: /^Billing Specialist/ }).click();
  }
  await test.step("the agent is gone: an Instructions-only Save is refused with the reason, and reads nothing", async () => {
    const api = await open(context, page, fixture => seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist" })), since = mark(api);
    await enterAgentEdit(page);
    await sectionLink(page, "Instructions").click();
    await page.getByRole("textbox", { name: "Agent instructions", exact: true }).fill("Edited after the delete was sent");
    await sectionLink(page, "Agent Settings").click();
    api.failAfter({ write: deleteSpecialist, read: agentsRead, times: 1 });
    await confirmDelete(page);
    await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
    expect(agentExists(api.state, specialistId)).toBe(false);
    const pressed = mark(api);
    await saveChanges(page).click();
    await expect(refusedSave(page)).toHaveText(`${heldReason} Nothing was saved. Your unsaved changes are still available.`);
    await expect(page.getByText(/Save again to retry/)).toHaveCount(0);
    // Nothing was requested for it: no prompt read, no write.
    await page.waitForTimeout(200);
    expect(api.calls.slice(pressed).map(call => `${call.method} ${call.path}`)).toEqual([]);
    expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
    // A parent change is refused the same way: the one reason, no request to the deleted agent (not even a read), and nothing to retry.
    const picked = mark(api);
    await chooseBillingParent();
    const refusedParent = main(page).getByRole("alert").filter({ hasText: "Couldn’t add Billing Specialist as a parent." });
    await expect(refusedParent).toHaveText(`Couldn’t add Billing Specialist as a parent. ${heldStep}`);
    // The picker does not stay open over the refusal, and the page says once that the agent may be gone.
    await expect(parentPicker(page)).toBeHidden();
    await saidOnce(page);
    await expect(main(page).getByText(/Couldn’t read this agent’s parent agents/)).toHaveCount(0);
    await expect(main(page).getByRole("button", { name: /^(Try again|Retry reading parent agents)$/ })).toHaveCount(0);
    await page.waitForTimeout(200);
    expect(api.calls.slice(picked).map(call => `${call.method} ${call.path}`)).toEqual([]);
  });
  await test.step("the agent still exists: a parent change and a tool assignment are held", async () => {
    const api = await open(context, page, fixture => seedSpecialist(fixture.state, { id: billingId, name: "Billing Specialist" })), since = mark(api);
    await enterAgentEdit(page);
    api.failNth(deleteSpecialist, 1, 503);
    await confirmDelete(page);
    await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
    expect(agentExists(api.state, specialistId)).toBe(true);
    // A parent change (an immediate write on this page): refused before the parents are read, with nothing to retry.
    let acted = mark(api);
    await chooseBillingParent();
    await expect(main(page).getByRole("alert").filter({ hasText: "Couldn’t add Billing Specialist as a parent." })).toHaveText(`Couldn’t add Billing Specialist as a parent. ${heldStep}`);
    await expect(parentPicker(page)).toBeHidden();
    await saidOnce(page);
    await expect(main(page).getByRole("button", { name: "Try again", exact: true })).toHaveCount(0);
    await page.waitForTimeout(200);
    expect(api.calls.slice(acted).map(call => `${call.method} ${call.path}`)).toEqual([]);
    // A tool assignment (an immediate write in another section): the same, and the section is not read again either.
    await sectionLink(page, "Tools").click();
    await expect(main(page).getByRole("button", { name: "Actions for Same tool name", exact: true })).toBeVisible();
    acted = mark(api);
    await removeAssignedResource(page, "Same tool name");
    await expect(main(page).getByRole("alert").filter({ hasText: "Couldn’t remove Same tool name." })).toHaveText(`Couldn’t remove Same tool name. ${heldStep}`);
    await expect(main(page).getByRole("button", { name: "Try again", exact: true })).toHaveCount(0);
    // A tool chosen in the Add picker is held the same way, and the picker does not stay open over the refusal.
    await main(page).getByRole("button", { name: "Select tools", exact: true }).click();
    await page.getByRole("dialog", { name: "Select tools", exact: true }).getByRole("checkbox", { name: /^Same tool name First identity/ }).click();
    await expect(main(page).getByRole("alert").filter({ hasText: "Couldn’t add Same tool name." })).toHaveText(`Couldn’t add Same tool name. ${heldStep}`);
    await expect(page.getByRole("dialog", { name: "Select tools", exact: true })).toBeHidden();
    await expect(main(page).getByRole("alert").filter({ hasText: /may (already be gone|have been deleted)/ })).toHaveCount(0);
    await page.waitForTimeout(200);
    expect(api.calls.slice(acted).map(call => `${call.method} ${call.path}`)).toEqual([]);
    expect(writeSequence(api, since), "one DELETE, and no write of any kind after it").toEqual([deleteSpecialist]);
    // The check finds the agent still listed: the held messages have nothing left to say, here and under the parents.
    await sectionLink(page, "Agent Settings").click();
    await expect(main(page).getByRole("alert").filter({ hasText: heldStep })).toHaveCount(1);
    await checkButton(page).click();
    await expect(alert(page)).toHaveText("SDK Specialist wasn’t deleted. It is still listed in AgentFlow.");
    await expect(main(page).getByRole("alert").filter({ hasText: heldStep })).toHaveCount(0);
    await sectionLink(page, "Tools").click();
    await expect(main(page).getByRole("button", { name: "Actions for Same tool name", exact: true })).toBeVisible();
    await expect(main(page).getByRole("alert").filter({ hasText: heldStep })).toHaveCount(0);
  });
  await test.step("the agent is gone and Edit begins afterwards: its parents are not read, and the section says what waits on the check", async () => {
    const api = await open(context, page);
    api.failAfter({ write: deleteSpecialist, read: agentsRead, times: 1 });
    await confirmDelete(page);
    await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
    expect(agentExists(api.state, specialistId)).toBe(false);
    await sectionLink(page, "Tools").click();
    await expect(main(page).getByRole("heading", { name: "Tools", exact: true })).toBeVisible();
    const pressed = mark(api);
    await editButton(page).click();
    await sectionLink(page, "Agent Settings").click();
    const heldParents = main(page).getByRole("alert").filter({ hasText: "Parent agents can’t be changed yet." });
    await expect(heldParents).toHaveText(`Parent agents can’t be changed yet. ${heldStep}`);
    // Nothing that could only fail is offered: no read of the deleted agent, so no "couldn't read" and no Retry.
    await expect(heldParents.getByRole("button")).toHaveCount(0);
    await expect(main(page).getByText(/Couldn’t read this agent’s parent agents/)).toHaveCount(0);
    await expect(main(page).getByRole("button", { name: "Retry reading parent agents", exact: true })).toHaveCount(0);
    await saidOnce(page);
    await page.waitForTimeout(200);
    expect(api.calls.slice(pressed).map(call => `${call.method} ${call.path}`).filter(call => call.includes(specialistId))).toEqual([]);
    expectNoWrites(api, pressed);
  });
  await test.step("the agent still exists: an Instructions-only Save is held until the delete is checked, and then goes out", async () => {
    const api = await open(context, page), since = mark(api);
    await enterAgentEdit(page);
    await sectionLink(page, "Instructions").click();
    await page.getByRole("textbox", { name: "Agent instructions", exact: true }).fill("Edited while the delete is unknown");
    await sectionLink(page, "Agent Settings").click();
    api.failNth(deleteSpecialist, 1, 503);
    await confirmDelete(page);
    await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
    await saveChanges(page).click();
    await expect(refusedSave(page)).toHaveText(`${heldReason} Nothing was saved. Your unsaved changes are still available.`);
    expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
    // The check finds it still listed: the same Save then goes out.
    await checkButton(page).click();
    await expect(alert(page)).toHaveText("SDK Specialist wasn’t deleted. It is still listed in AgentFlow.");
    await saveChanges(page).click();
    await expect.poll(() => writeSequence(api, since).length).toBeGreaterThan(1);
    expect(writeSequence(api, since).slice(1).every(write => write.includes("/prompt-blocks"))).toBe(true);
  });
  expect(warnings).toEqual([]);
});

test("p17/while a timed-out delete has not answered, the agent's availability on the list is a value, not a switch, and nothing is written", async ({ page, context }) => {
  const warnings = diagnostics(page);
  await page.clock.install();
  const api = await open(context, page, fixture => seedOwnership(fixture.state, specialistId, { scope_type: "product", scope_id: productId }), productQuery), since = mark(api);
  api.setWaitLimit(120_000);
  const held = api.hold(deleteSpecialist, { when: "before" });
  await confirmDelete(page);
  await held.held;
  await page.clock.runFor(16_000);
  await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
  await backToList(page);
  // The agent is still listed (its delete has not answered). Its availability cannot be switched before the late delete lands.
  const row = page.getByRole("table", { name: "Agents", exact: true }).getByRole("row").filter({ has: page.getByRole("link", { name: "SDK Specialist", exact: true }) });
  await expect(row).toHaveCount(1);
  await expect(row.getByRole("switch")).toHaveCount(0);
  await expect(row.locator("[data-availability-reason]")).toHaveText("Delete not confirmed");
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  // The answer arrives: Core deleted it, and the row goes.
  held.release();
  await expect.poll(() => agentExists(api.state, specialistId)).toBe(false);
  await expect(agentRows(page)).toHaveText(["SDK Coordinator"]);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  expect(warnings).toEqual([]);
});

// ---- PR #45 review round 1 ---------------------------------------------------------------------

for (const resourceReadFails of [false, true]) test(`p17/an agent Core said it deleted leaves the catalog when its page is left for another agent's, without passing the list${resourceReadFails ? " even when background resources fail" : ""}`, async ({ page, context }) => {
  const warnings = diagnostics(page);
  const { api } = await connect(context, page);
  // History: the list, the main agent's page, then the specialist's page.
  await agentsReady(page);
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(heading(page)).toContainText("SDK Coordinator");
  await backToList(page);
  await openSpecialist(page);
  const since = mark(api);
  api.failAfter({ write: deleteSpecialist, read: agentsRead, times: 5 });
  await confirmDelete(page);
  await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
  // Straight to the other agent's page (two steps back in history): no list is shown in between.
  const resourceRead = resourceReadFails ? `GET ${wirePaths.root}` : `GET ${wirePaths.root}/tools`;
  const nth = resourceReadFails ? 2 : 1;
  const resources = api.hold(resourceRead, { when: "before", nth });
  if (resourceReadFails) api.failNth(resourceRead, nth, 503);
  await page.evaluate(() => history.go(-2));
  await expect(heading(page)).toContainText("SDK Coordinator");
  await resources.held;
  try { await expect(announced(page)).toHaveText("SDK Specialist was deleted."); } finally { resources.release(); }
  // Background resources finishing must not replace the authoritative deletion outcome.
  if (resourceReadFails) await expect(sectionLink(page, "Tools").getByLabel("Assignment count unavailable", { exact: true })).toBeVisible();
  else await expect(sectionLink(page, "Tools")).toHaveAccessibleName("Tools 1");
  await expect(announced(page)).toHaveText("SDK Specialist was deleted.");
  // The list, reached afterwards while its reads still fail, does not have it.
  await backToList(page);
  await expect(agentRows(page)).toHaveText(["SDK Coordinator"]);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  expect(warnings).toEqual([]);
});

test("p17/if the lists show the agent after all, it comes back to the list and nothing says it was deleted", async ({ page, context }) => {
  const warnings = diagnostics(page);
  const api = await open(context, page), since = mark(api);
  // Core answers 204 without deleting, and the confirming read fails: the app has only Core's answer to go on.
  api.setWritesEnabled(false);
  api.failAfter({ write: deleteSpecialist, read: agentsRead, times: 1 });
  await confirmDelete(page);
  await expect(alert(page)).toContainText("Couldn’t confirm that SDK Specialist was deleted.");
  await backToList(page);
  // The read made on arriving shows it is still there: the catalog is read again and the agent is listed, with no claim that it was deleted.
  await expect(agentRows(page)).toHaveText(["SDK Coordinator", "SDK Specialist"]);
  await expect(catalogDelete(page)).toHaveCount(0);
  expect(agentExists(api.state, specialistId)).toBe(true);
  expect(writeSequence(api, since)).toEqual([deleteSpecialist]);
  expect(warnings).toEqual([]);
});
