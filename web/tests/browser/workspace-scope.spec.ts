import { enterAgentEdit } from "./agent-edit-actions";
import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { connect } from "./sdk-workspace-fixture";
import { productId, otherProductId, specialistId } from "../fixtures/sdk-agents-api";
import { hierarchy } from "../fixtures/sdk-scope-directory";
import { clickSettledClose } from './drawer-actions';

const trigger = (page: Page) => page.getByRole("button", { name: /^Switch scope\. Current:/ }).filter({ visible: true });
const picker = (page: Page) => page.locator("[data-acorn-popover-content]:visible").filter({ has: page.getByRole("heading", { name: "Switch scope", exact: true }) });
async function choose(page: Page, field: string, value: string) {
  await picker(page).getByRole("combobox", { name: field, exact: true }).click();
  await page.getByRole("option", { name: value, exact: true }).click();
}
async function open(page: Page) { await trigger(page).click();await expect(picker(page).getByRole("combobox", { name: "Product", exact: true })).toBeVisible(); }
async function product(page: Page) { await open(page);await choose(page, "Product", "Connected product"); }
async function apply(page: Page) { await picker(page).getByRole("button", { name: "Apply context", exact: true }).click(); }
function gate() { let release!: () => void, enter!: () => void;return { pending: new Promise<void>(r => release = r), entered: new Promise<void>(r => enter = r), release: () => release(), enter: () => enter() }; }

test("local/hierarchy.options.load uses configured levels and current-parent stable IDs", async ({ context, page }) => {
  const { api } = await connect(context, page, undefined, hierarchy);
  await product(page);await choose(page, "Division", "Support");await choose(page, "Squad", "Tier 1");
  await expect(trigger(page)).toHaveAccessibleName(/Tenant level$/);
  const call = api.calls.find(call => call.path.endsWith("/options") && new URLSearchParams(call.search).get("parent_value") === "division-support")!;
  expect(new URLSearchParams(call.search).get("selected_product")).toBe(productId);
  await choose(page, "Division", "Operations");
  await expect(picker(page).getByRole("combobox", { name: "Squad", exact: true })).toHaveText("Division level");
  await choose(page, "Squad", "Platform");
  await expect(picker(page).getByText("Selected context: Connected product / Operations / Platform", { exact: true })).toBeVisible();
  await choose(page, "Product", "Second product");
  await expect(picker(page).getByRole("combobox", { name: "Squad", exact: true })).toHaveCount(0);
  await choose(page, "Division", "Research");await apply(page);
  await expect(trigger(page)).toHaveAccessibleName(/Second product \/ Research$/);
  expect(new URL(page.url()).searchParams.get("scopeId")).toBe("division-research");
});

test("local/hierarchy.selection.apply retains the current page, filters and one context across areas", async ({ context, page }) => {
  const diagnostics: string[] = [];page.on("console", message => { if (["warning", "error"].includes(message.type())) diagnostics.push(message.text()); });
  const { api } = await connect(context, page, undefined, hierarchy);
  await page.getByRole("searchbox", { name: "Search agents", exact: true }).fill("SDK");
  // Files now reads its real SDK boundary when this cross-area scene opens it.
  // Supply an authorized empty catalog rather than an unimplemented fixture 404.
  await context.route("**/api/agentflow/api/v1/settings", route => route.fulfill({ json: { settings: {}, user_id: "sdk-user", tenant_name: "sdk-tenant" } }));
  await context.route("**/api/agentflow/api/v1/agent-lab/sessions?*", route => route.fulfill({
    json: { sessions: [], total: 0, limit: 25, offset: 0 },
  }));
  const fileScopes: string[] = [];
  await context.route("**/api/agentflow/api/v1/attachments?*", route => {
    const request = route.request(), query = new URL(request.url()).searchParams;
    fileScopes.push(request.headers()["x-agentflow-scope-id"] ?? "");
    return route.fulfill({ json: { attachments: [], total_count: 0, query_params: { agent_id: "universal", conversation_id: null, file_type: null, file_types: null, query: query.get("query") || null, size_category: null, offset: Number(query.get("offset")), limit: Number(query.get("limit")) } } });
  });
  await product(page);await choose(page, "Division", "Support");await choose(page, "Squad", "Tier 1");await apply(page);
  await expect(trigger(page)).toHaveAccessibleName(/Connected product \/ Support \/ Tier 1$/);
  expect(new URL(page.url()).pathname).toBe("/configuration/agents");expect(new URL(page.url()).searchParams.get("q")).toBe("SDK");
  await expect(page.getByRole("link", { name: "SDK Specialist", exact: true })).toBeVisible();
  expect(api.calls.filter(call => call.path === "/api/v1/agents").at(-1)?.headers.get("x-agentflow-scope-path")).toContain("squad-one");
  for (const [area, path] of [["Agent Context", "/context/files"], ["Agent Lab", "/lab/experiments"], ["Agent Configuration", "/configuration/agents"]]) {
    await page.getByRole("navigation", { name: "Product areas", exact: true }).getByRole("link", { name: area, exact: true }).click();
    await expect(page).toHaveURL(new RegExp(path + "\\?provider=standalone&scopeType=squad&scopeId=squad-one$"));
    await expect(trigger(page)).toHaveAccessibleName(/Connected product \/ Support \/ Tier 1$/);
    if (path === "/context/files") await expect(page.getByRole("heading", { name: "No files yet.", exact: true })).toBeVisible();
    if (path === "/lab/experiments") await expect(page.getByRole("heading", { name: "No experiments yet", exact: true })).toBeVisible();
  }
  expect(fileScopes).toEqual(["squad-one"]);
  await open(page);await choose(page, "Squad", "Division level");await apply(page);
  await expect(trigger(page)).toHaveAccessibleName(/Connected product \/ Support$/);
  await open(page);await choose(page, "Division", "Product level");await apply(page);
  await expect(trigger(page)).toHaveAccessibleName(/Current: Connected product$/);
  expect(new URL(page.url()).searchParams.get("scopeId")).toBe(productId);
  await page.reload();await expect(trigger(page)).toHaveAccessibleName(/Current: Connected product$/);
  expect(diagnostics).toEqual([]);
});

test("local/hierarchy.selection.cancel handles Cancel, nested Escape, outside dismissal and draft reset", async ({ context, page }) => {
  await connect(context, page, undefined, hierarchy);
  for (const dismissal of ["cancel", "escape", "outside"]) {
    await product(page);await choose(page, "Division", "Support");
    if (dismissal === "cancel") await picker(page).getByRole("button", { name: "Cancel", exact: true }).click();
    if (dismissal === "escape") {
      await picker(page).getByRole("combobox", { name: "Squad", exact: true }).click();await page.keyboard.press("Escape");
      await expect(picker(page)).toBeVisible();await page.keyboard.press("Escape");
    }
    if (dismissal === "outside") await page.getByRole("heading", { name: "Agents", exact: true, level: 1}).click();
    await expect(picker(page)).toHaveCount(0);await expect(trigger(page)).toHaveAccessibleName(/Tenant level$/);
    if (dismissal !== "outside") await expect(trigger(page)).toBeFocused();
    await open(page);await expect(picker(page).getByRole("combobox", { name: "Division", exact: true })).toHaveCount(0);
    await picker(page).getByRole("button", { name: "Cancel", exact: true }).click();
  }
});

test("local/hierarchy.selection.switch-parent clears descendants and cancels stale option results", async ({ context, page }) => {
  const pending = gate();
  const { api } = await connect(context, page, undefined, hierarchy);
  await product(page);
  api.setBeforeRequest(async call => { if (call.path.endsWith("/options") && new URLSearchParams(call.search).get("parent_value") === "division-support") { pending.enter();await pending.pending; } });
  await choose(page, "Division", "Support");await pending.entered;
  await choose(page, "Product", "Second product");await choose(page, "Division", "Research");pending.release();
  await expect(picker(page).getByRole("combobox", { name: "Squad", exact: true })).toHaveCount(0);await apply(page);
  await expect(trigger(page)).toHaveAccessibleName(/Second product \/ Research$/);
});

test("dirty scope changes support keep editing, failed save, save and discard before committing", async ({ context, page }) => {
  const { api } = await connect(context, page, undefined, hierarchy);
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();await enterAgentEdit(page);
  const name = page.getByRole("textbox", { name: "Name", exact: true });await name.fill("Retained draft");
  await product(page);await apply(page);await page.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(trigger(page)).toHaveAccessibleName(/Tenant level$/);await expect(name).toHaveValue("Retained draft");
  await product(page);await apply(page);api.failures.set(`PATCH /api/v1/agents/${specialistId}`, 403);
  await page.getByRole("dialog", { name: "Unsaved changes", exact: true }).getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "Unsaved changes", exact: true })).toBeVisible();await expect(page.locator(".agents-primary button[data-acorn-popover-trigger]")).toHaveAttribute("aria-label", /Tenant level$/);
  api.failures.clear();await page.getByRole("dialog", { name: "Unsaved changes", exact: true }).getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(trigger(page)).toHaveAccessibleName(/Current: Connected product$/);await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();expect(api.sub.display_name).toBe("Retained draft");
  await open(page);await choose(page, "Product", "Tenant level");await apply(page);
  await expect(page).toHaveURL(url => url.searchParams.get("scopeType") === "tenant" && !url.searchParams.has("scopeId"));
  await enterAgentEdit(page);await name.fill("Discarded draft");
  await product(page);await apply(page);await page.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(trigger(page)).toHaveAccessibleName(/Current: Connected product$/);expect(api.sub.display_name).toBe("Retained draft");
});

for (const failure of ["denied", "ancestry", "cancelled"]) test(`scope apply ${failure} leaves the active label, route and data unchanged`, async ({ context, page }) => {
  const { api } = await connect(context, page, undefined, hierarchy);await product(page);await choose(page, "Division", "Support");
  const pending = gate();
  if (failure === "denied") api.failures.set("GET /api/v1/admin/scopes/effective-config", 403);
  if (failure === "ancestry") api.scopePaths.get("division-support")!.path[0].scope_id = otherProductId;
  if (failure === "cancelled") api.setBeforeRequest(async call => { if (call.path.endsWith("/path")) { pending.enter();await pending.pending; } });
  await apply(page);
  if (failure === "cancelled") { await pending.entered;await picker(page).getByRole("button", { name: "Cancel", exact: true }).click();pending.release(); }
  else { await expect(picker(page).getByRole("alert")).toBeVisible();await picker(page).getByRole("button", { name: "Cancel", exact: true }).click(); }
  await expect(trigger(page)).toHaveAccessibleName(/Tenant level$/);expect(new URL(page.url()).searchParams.get("scopeType")).toBe("tenant");
  await expect(page.getByRole("link", { name: "SDK Specialist", exact: true })).toBeVisible();
  expect(api.calls.filter(call => call.path === "/api/v1/agents")).toHaveLength(1);
});

test("late old-scope catalog responses cannot populate a newly committed scope", async ({ context, page }) => {
  const pending = gate(), aborted: string[] = [];page.on("requestfailed", request => { if (new URL(request.url()).pathname.endsWith("/api/v1/agents")) aborted.push(request.url()); });
  await connect(context, page, undefined, api => {
    hierarchy(api);const fetcher = api.fetcher;
    api.fetcher = async (input, init) => {
      const response = await fetcher(input, init);
      if (new URL(String(input)).pathname.endsWith("/api/v1/agents") && !new Headers(init?.headers).has("x-agentflow-scope-id")) {
        pending.enter();await pending.pending;return Response.json([{ ...api.roots[0], display_name: "Old scope only" }]);
      }
      return response;
    };
  }, "/lab/experiments");
  await page.getByRole("link", { name: "Agent Configuration", exact: true }).click();
  await pending.entered;await product(page);await apply(page);
  await expect(page.getByRole("link", { name: "SDK Specialist", exact: true })).toBeVisible();pending.release();
  await expect(trigger(page)).toHaveAccessibleName(/Current: Connected product$/);await expect(page.getByRole("link", { name: "Old scope only", exact: true })).toHaveCount(0);
  expect(aborted.length).toBeGreaterThan(0);
});

test("live mobile context apply keeps the page and sends the accepted scope through the SDK", async ({ context, page }) => {
  const { api } = await connect(context, page, undefined, hierarchy);
  await page.setViewportSize({ width: 390, height: 844 });await page.getByRole("button", { name: "Open navigation", exact: true }).click();
  await product(page);await choose(page, "Division", "Support");await apply(page);
  await expect(page.getByRole("heading", { name: "Agents", exact: true, level: 1})).toBeVisible();
  await expect(page.getByRole("link", { name: "SDK Specialist", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Open navigation", exact: true }).click();
  await expect(trigger(page)).toHaveAccessibleName(/Connected product \/ Support$/);
  expect(api.calls.filter(call => call.path === "/api/v1/agents").at(-1)?.headers.get("x-agentflow-scope-id")).toBe("division-support");
});

test("main-app demo switcher is available expanded, compact and in a short mobile drawer", async ({ page }) => {
  await page.route("**/api/runtime-config", async route => { const response = await route.fetch(), config = await response.json();await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } }); });
  await page.goto("/configuration/agents");await expect(trigger(page)).toHaveAccessibleName(/Atlas \/ Customer success$/);
  const areaHeading = page.locator('#agent-configuration-shell > [slot="navigation-header"]')
    .getByRole("heading", { name: "Agent Configuration", exact: true });
  await expect(areaHeading).toBeVisible();
  await page.getByRole("button", { name: "Expand navigation", exact: true }).click();
  await expect(page.getByRole("link", { name: "Agent Configuration", exact: true })).toBeVisible();
  await expect(areaHeading).toBeVisible();
  await expect(page.getByText("AgentFlow workspace", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Workspace information", exact: true })).toBeVisible();
  await expect(page.getByText(/Demo workspace|Demo data/)).toHaveCount(0);
  await areaHeading.hover();
  await open(page);
  await choose(page, "Team", "Support");await apply(page);await expect(trigger(page)).toHaveAccessibleName(/Atlas \/ Customer success \/ Support$/);
  await expect(page.getByRole("button", { name: "Collapse navigation", exact: true })).toBeVisible();
  await page.getByRole("navigation", { name: "Product areas", exact: true }).getByRole("link", { name: "Agent Lab", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Experiments", exact: true, level: 1})).toBeVisible();await expect(trigger(page)).toHaveAccessibleName(/Atlas \/ Customer success \/ Support$/);
  await page.setViewportSize({ width: 320, height: 568 });await page.getByRole("button", { name: "Open navigation", exact: true }).click();await open(page);
  await choose(page, "Department", "Operations");await choose(page, "Team", "Platform");await apply(page);
  await page.getByRole("button", { name: "Open navigation", exact: true }).click();
  await expect(trigger(page)).toHaveAccessibleName(/Atlas \/ Operations \/ Platform$/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await clickSettledClose(page.getByRole("button", { name: "Close navigation", exact: true }));await page.getByRole("button", { name: "Open navigation", exact: true }).click();
  await expect(trigger(page)).toHaveAccessibleName(/Atlas \/ Operations \/ Platform$/);

  await page.setViewportSize({ width: 320, height: 280 });
  const drawer = page.locator("#agents-mobile-navigation");
  const body = drawer.locator("[data-acorn-drawer-body]");
  const fade = drawer.locator("header > acorn-surface-header [data-acorn-header-fade]");
  await expect(drawer).toHaveCSS("transform", "none");
  await expect.poll(() => body.evaluate(element => element.scrollHeight > element.clientHeight)).toBe(true);
  await expect(fade).toHaveCount(0);
  await body.evaluate(element => { element.scrollTop = 80; });
  await expect(fade).toBeVisible();
  await expect(fade).toHaveCSS("background-image", /linear-gradient/);
  await expect(fade).toHaveCSS("pointer-events", "none");
  await expect(drawer.getByRole("button", { name: "Close navigation", exact: true })).toBeInViewport();
  await body.evaluate(element => { element.scrollTop = 0; });
  await expect(fade).toHaveCount(0);
});
