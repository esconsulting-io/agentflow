import { startupStatus } from "./startup-status";
import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { rootId, specialistId } from "../fixtures/sdk-agents-api";
import { connect } from "./sdk-workspace-fixture";

const list = "/configuration/agents";
const detail = (section = "config", id = specialistId) => `${list}/${id}/${section}`;
const configPath = `/api/v1/agents/${specialistId}`;
const rows = (page: Page) => page.getByRole("table", { name: "Agents", exact: true }).getByRole("rowheader").getByRole("link");
const link = (page: Page) => page.getByRole("link", { name: "SDK Specialist", exact: true });
const retry = (page: Page) => page.getByRole("button", { name: "Retry", exact: true });
async function ready(page: Page) { await expect(link(page)).toBeVisible(); }
async function open(page: Page) { await ready(page);await link(page).click();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible(); }
function deferred() { let resolve!: () => void;const promise = new Promise<void>(done => resolve = done);return { promise, resolve }; }

test.beforeEach(async ({ page }) => { await page.setViewportSize({ width: 1600, height: 1000 }); });

test("sdk/config.agents.list", async ({ page, context }) => {
  await connect(context, page);await ready(page);
  await expect(page.locator("thead th")).toHaveText(["Name", "Description", "Availability", "Created in"]);await expect(rows(page)).toHaveCount(2);
  await expect(page.getByRole("row",{name:/SDK Coordinator/}).getByText("On",{exact:true})).toBeVisible();
});
test("sdk/config.agents.list.loading", async ({ page, context }) => {
  const gate = deferred();await connect(context, page, undefined, api => api.setBeforeRequest(async call => { if (call.path === "/api/v1/agents") await gate.promise; }));
  await expect(startupStatus(page)).toBeVisible();
  const search = page.getByRole("searchbox", { name: "Search agents" });
  await expect(search).toHaveCount(0);gate.resolve();await ready(page);await search.fill("Specialist");
  await expect(rows(page)).toHaveText(["SDK Specialist"]);
});
for (const outcome of ["error", "retry.success", "retry.failure"]) test(`sdk/config.agents.list.${outcome}`, async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, api => api.failures.set("GET /api/v1/agents", 503));
  await expect(page.getByRole("heading", { name: "Couldn’t load agents", exact: true })).toBeVisible();await expect(retry(page)).toBeEnabled();
  if (outcome === "error") return;
  if (outcome === "retry.success") api.failures.clear();await retry(page).click();
  if (outcome === "retry.success") await ready(page);
  else { await expect.poll(() => api.calls.filter(call => call.path === "/api/v1/agents").length).toBe(2);await expect(retry(page)).toBeEnabled();await expect(page.getByRole("heading", { name: "Couldn’t load agents", exact: true })).toBeVisible(); }
});
test("sdk/config.agents.empty", async ({ page, context }) => {
  await connect(context, page, undefined, api => {api.roots.splice(0);api.state.subs.splice(0);});await expect(page.getByRole("heading", { name: "No agents available", exact: true })).toBeVisible();await expect(page.getByRole("heading", { name: "No matching agents found" })).toHaveCount(0);
});
test("sdk/config.agents.search.match", async ({ page, context }) => {
  await connect(context, page);await ready(page);const search = page.getByRole("searchbox", { name: "Search agents" });await search.fill("  SPECIALIST  ");await expect(rows(page)).toHaveText(["SDK Specialist"]);await search.fill("Coordinator description");await expect(rows(page)).toHaveText(["SDK Coordinator"]);
});
test("sdk/config.agents.search.no-match", async ({ page, context }) => {
  await connect(context, page);await ready(page);await page.getByRole("searchbox", { name: "Search agents" }).fill("absent-sdk-agent");await expect(page.getByRole("heading", { name: "No matching agents found" })).toBeVisible();
});
test("sdk/config.agents.search.clear", async ({ page, context }) => {
  await connect(context, page);await ready(page);await page.getByRole("searchbox", { name: "Search agents" }).fill("Specialist");await expect(rows(page)).toHaveCount(1);await page.getByRole("button", { name: "Clear search", exact: true }).click();await expect(rows(page)).toHaveCount(2);
});
test("sdk/config.agents.sort", async ({ page, context }) => {
  await connect(context, page);await ready(page);for (const column of ["Name", "Description"]) { await page.getByRole("button", { name: column, exact: true }).click();const first = await rows(page).allTextContents();await page.getByRole("button", { name: column, exact: true }).click();await expect(rows(page)).toHaveText(first.reverse());await expect(page.locator("th[aria-sort]:not([aria-sort=none])")).toHaveCount(1); }
});
test("sdk/config.agents.detail.open", async ({ page, context }) => {
  await connect(context, page);await ready(page);await page.getByRole("cell", { name: "Specialist description", exact: true }).click();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();expect(new URL(page.url()).pathname).toBe(detail());await expect(page.locator("#agents-page-heading")).toBeFocused();
});
test("sdk/config.agents.deep-link.open", async ({ page, context }) => {
  await connect(context, page, undefined, undefined, detail("tools"));await expect(page.getByRole("heading", { name: "Tools", exact: true, level: 3 })).toBeVisible();await page.reload();await expect(page.getByRole("heading", { name: "Tools", exact: true, level: 3 })).toBeVisible();
});
test("sdk/config.agents.detail.close", async ({ page, context }) => {
  await connect(context, page);await ready(page);await page.getByRole("searchbox", { name: "Search agents" }).fill("Specialist");await page.getByRole("button", { name: "Name", exact: true }).click();await link(page).press("Enter");await page.getByRole("link", { name: "Back to agents", exact: true }).click();await expect(page.getByRole("searchbox", { name: "Search agents" })).toHaveValue("Specialist");await expect(page.locator("th[aria-sort=descending]")).toHaveCount(1);await expect(page.locator("#agents-page-heading")).toBeFocused();
});
for (const id of ["browse.closed-reload", "detail.closed-reload"]) test(`sdk/config.agents.${id}`, async ({ page, context }) => {
  await connect(context, page);await open(page);await page.getByRole("link", { name: "Back to agents", exact: true }).click();await page.reload();await ready(page);await expect(page.getByRole("link", { name: "Back to agents", exact: true })).toHaveCount(0);
});
test("sdk/config.agents.detail.loading", async ({ page, context }) => {
  const gate = deferred();await connect(context, page, undefined, api => api.setBeforeRequest(async call => { if (call.path === configPath) await gate.promise; }), detail());await expect(startupStatus(page)).toBeVisible();await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toHaveCount(0);gate.resolve();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
});
test("sdk/config.agents.detail.switch", async ({ page, context }) => {
  const gate = deferred();let initialRead = true;
  await connect(context, page, undefined, api => api.setBeforeRequest(async call => {
    // Delay the abandoned detail read; the coordinator's independent parent checks can finish.
    if (call.path === configPath && initialRead) { initialRead = false;await gate.promise; }
  }));
  await ready(page);await link(page).click();
  await expect(page.getByRole("heading", { name: "Loading agent details…", exact: true })).toBeVisible();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  gate.resolve();await page.waitForLoadState("networkidle");
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  expect(new URL(page.url()).pathname).toBe(detail("config", rootId));
});
test("sdk/config.agents.detail.counts-loading", async ({ page, context }) => {
  const gate = deferred();await connect(context, page, undefined, api => api.setBeforeRequest(async call => { if (call.path === "/api/v1/tools") await gate.promise; }), detail());await expect(startupStatus(page)).toBeVisible();gate.resolve();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();await expect(page.getByLabel("Loading assignment count", { exact: true })).toHaveCount(0);
});
for (const [id, section, label] of [["configuration", "config", "Agent Settings"], ["context", "instructions", "Instructions"], ["skills", "skills", "Skills"], ["artifacts", "artifacts", "Artifacts"], ["tools", "tools", "Tools"], ["knowledge-bases", "knowledge-bases", "Knowledge Bases"], ["guardrails", "guardrails", "Guardrails"]]) test(`sdk/config.agents.detail.section.${id}`, async ({ page, context }) => {
  await connect(context, page);await open(page);const nav = page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: new RegExp(`^${label}`) });await nav.click();await expect(nav).toHaveAttribute("aria-current", "page");expect(new URL(page.url()).pathname).toBe(detail(section));await expect(page.getByRole("heading", { name: label, exact: true })).toBeVisible();
});
for (const direction of ["back", "forward"]) test(`sdk/config.agents.navigation.${direction}`, async ({ page, context }) => {
  await connect(context, page);await open(page);await page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: /^Instructions/ }).click();await page.goBack();if (direction === "forward") await page.goForward();await expect(direction === "forward" ? page.getByRole("tablist", { name: "Instruction views", exact: true }) : page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();expect(new URL(page.url()).pathname).toBe(detail(direction === "forward" ? "instructions" : "config"));
});
for (const outcome of ["error", "retry.success", "retry.failure"]) test(`sdk/config.agents.detail.${outcome}`, async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, api => api.failures.set(`GET ${configPath}`, 503), detail());await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toBeVisible();const retryDetail = page.getByRole("button", { name: "Retry loading agent details", exact: true });await expect(retryDetail).toBeEnabled();
  if (outcome === "error") return;if (outcome === "retry.success") api.failures.clear();await retryDetail.click();
  if (outcome === "retry.success") await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
  else { await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toBeVisible();await expect(retryDetail).toBeEnabled(); }
});
test("sdk/config.agents.detail.unavailable", async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, undefined, detail("config", "90000000-0000-4000-8000-000000000099"));await expect(page.getByRole("heading", { name: "Agent unavailable", exact: true })).toBeVisible();expect(api.calls.some(call => call.path.includes("000000000099"))).toBe(false);
});
