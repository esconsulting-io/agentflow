import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { grantAccessToken, grantScope } from "./auth0-fixture";
import { connect } from "./sdk-workspace-fixture";
import { productId } from "../fixtures/sdk-agents-api";
import { modelAccessApi } from "../fixtures/model-access-api";

const route = "/configuration/topics";
const endpoint = "/api/v1/conversation-topics";
const modelEndpoint = "/api/v1/llm/config";
const adminGrant = "agentflow:admin";
const reserved = { id: "other", name: "Other", description: "No specific topic fits.", active: true, color: "#9E9E9E", source: "system" };
const active = { id: "onboarding", name: "Onboarding", description: "Getting a new team set up.", active: true, color: "#4285F4", source: "model" };
const archived = { id: "billing", name: "Billing", description: "Questions about invoices.", active: false, color: "#F4511E", source: "admin" };

const settingsForm = (page: Page) => page.getByRole("form", { name: "Conversation tagging" });
const settingsSave = (page: Page) => page.getByRole("button", { name: "Save settings" });
const limit = (page: Page) => page.getByRole("spinbutton", { name: "Active topic limit" });
const catalog = (page: Page) => page.getByRole("table", { name: "Topic catalog" });
const add = (page: Page) => page.getByRole("button", { name: "Add topic" });
const editor = (page: Page) => page.getByRole("dialog", { name: /Create topic|Edit topic/ });
const topicName = (page: Page) => editor(page).getByRole("textbox", { name: "Name" });
const definition = (page: Page) => editor(page).getByRole("textbox", { name: "Definition" });
const fieldColor = (page: Page) => editor(page).getByRole("status", { name: /Accepted color/ });
const topicButton = (page: Page, name: string) => catalog(page).getByRole("button", { name, exact: true });
const nav = (page: Page, name: string) => page.getByRole("navigation", { name: "Area pages", exact: true }).getByRole("link", { name, exact: true });
const catalogReady = (page: Page) => expect(catalog(page)).toBeVisible();
const topicsTab = (page: Page, name: "Catalog" | "Configuration") => page.getByRole("tab", { name, exact: true });
const status = (page: Page, message: string) => expect(page.getByText(message, { exact: true })).toBeVisible();
async function openCatalog(page: Page) {
  await topicsTab(page, "Catalog").click();
  await catalogReady(page);
}
async function openConfiguration(page: Page) {
  await topicsTab(page, "Configuration").click();
  await expect(settingsForm(page)).toBeVisible();
}
async function expectProcessingCounts(page: Page, counts: number[]) {
  const list = page.getByRole("region", { name: "Collection status" }).locator("acorn-information-list[layout='stacked']");
  for (const [index, label] of ["Classified", "Failed", "Oversized", "Awaiting confirmation"].entries()) {
    const value = list.getByText(label, { exact: true }).locator("xpath=ancestor-or-self::dt/following-sibling::dd");
    await expect(value).toHaveText(String(counts[index]));
  }
}

function wire(tenantRole?: "admin" | "member") {
  const overview = {
    settings: { enabled: false, allow_creation: true, max_topics: 25 },
    topics: [reserved, active, archived].map(topic => ({ ...topic })),
    processing: {
      activity_start_at: "2026-11-01T12:00:00Z", last_run_at: "2026-11-27T10:00:00Z" as string | null,
      run_expires_at: null, cycle_pending: true, last_error: "The tagging provider timed out." as string | null,
      last_result: {}, status_counts: { succeeded: 12, failed: 2, too_large: 1, dispatching: 1 } as Record<string, number>,
      issues: [
        { conversation_id: "conv_failed", status: "failed", error: "The provider rejected this request." as string | null, updated_at: "2026-11-27T10:00:00Z" },
        { conversation_id: "conv_waiting", status: "dispatching", error: null, updated_at: "2026-11-27T10:00:00Z" },
      ],
    },
  };
  const model = modelAccessApi();
  const otherHelpers = { autocomplete: "openai/chat-a", conversation_title: null, follow_up_suggestions: null, welcome_intro: "openai/chat-a" };
  model.config.helper_models = { ...otherHelpers, conversation_topics: null };
  model.catalog.agentflow_catalog_models[1]!.supports_json_schema_response_format = false;
  const calls: { method: string; path: string; body: unknown; headers: Headers }[] = [];
  const failures = new Map<string, number>();
  const once = new Map<string, number>();
  let afterWrite = () => {};
  let beforeRead = async () => {};
  const writes = () => calls.filter(call => call.method !== "GET").map(({ method, path, body }) => ({ method, path, body }));

  return {
    overview, model, otherHelpers, calls, failures, once, writes,
    afterWrite: (action: () => void) => { afterWrite = action; },
    beforeRead: (action: () => Promise<void>) => { beforeRead = action; },
    fetcher(fallback: typeof fetch): typeof fetch {
      return async (input, init) => {
        const url = new URL(typeof input === "string" ? input : input instanceof URL ? input : input.url);
        const path = url.pathname.slice(url.pathname.indexOf("/api/v1/"));
        const headers = new Headers(init?.headers);
        const token = headers.get("authorization");
        const method = init?.method ?? "GET";
        if (path === "/api/v1/standalone/access/tenants" && tenantRole) {
          return Response.json([{ tenant: "topics-tenant", role: tenantRole }]);
        }
        if (path === "/api/v1/settings") return Response.json({
          tenant_name: headers.get("x-agentflow-tenant") ?? "topics-tenant", user_id: "fixture|topics-admin", settings: {},
        });
        if (!path.startsWith(endpoint) && !path.startsWith(modelEndpoint)) {
          if (token && token.split(".").length === 3) headers.set("authorization", "Bearer local-fixture-access-token");
          return fallback(input, { ...init, headers });
        }
        const body = init?.body ? await new Request(url, init).json() : undefined;
        calls.push({ method, path, body, headers });
        const key = method + " " + path;
        const failure = once.get(key) ?? failures.get(key);
        once.delete(key);
        if (failure) return Response.json({ detail: "Topics fixture rejected this request." }, { status: failure });
        if (method === "GET") {
          if (path === endpoint) { await beforeRead(); return Response.json(overview); }
          if (path === modelEndpoint) return Response.json(model.config);
          if (path === modelEndpoint + "/model-options") return Response.json(model.catalog);
        }
        if (method === "PUT" && path === endpoint + "/settings") overview.settings = { ...body };
        else if (method === "POST" && path === endpoint + "/catalog") overview.topics.push({ ...body, id: "topic_new", source: "admin" });
        else if (method === "PUT" && path.startsWith(endpoint + "/catalog/")) {
          const id = decodeURIComponent(path.slice((endpoint + "/catalog/").length));
          const index = overview.topics.findIndex(topic => topic.id === id && id !== "other");
          if (index === -1) return Response.json({ detail: "Unknown topic." }, { status: 404 });
          overview.topics[index] = { ...overview.topics[index], ...body };
        } else if (method === "PUT" && path === modelEndpoint + "/helper-models") {
          if (Object.keys(model.config.helper_models).some(key => !Object.hasOwn(body.helper_models, key))) {
            return Response.json({ detail: "Core requires all helper assignments." }, { status: 422 });
          }
          model.config.helper_models = { ...body.helper_models };
          afterWrite();
          return Response.json(model.config);
        } else return Response.json({ detail: "Unexpected Topics request." }, { status: 404 });
        afterWrite();
        return new Response(null, { status: 204 });
      };
    },
  };
}

async function openTopics(page: Page, context: BrowserContext, options: { member?: boolean; product?: boolean; fromAgents?: boolean; api?: ReturnType<typeof wire> } = {}) {
  const api = options.api ?? wire();
  const grant = options.member ? "openid" : adminGrant;
  grantAccessToken(context, { scope: grant });
  grantScope(context, grant);
  await connect(context, page, options.product ? "provider=standalone&scopeType=product&scopeId=" + productId : undefined,
    base => { base.fetcher = api.fetcher(base.fetcher); }, options.fromAgents ? "/configuration/agents" : route);
  if (options.fromAgents) {
    await expect(nav(page, "Agents")).toBeVisible();
    await nav(page, "Topics").click({ timeout: 3_000 });
  }
  return api;
}

test.use({ viewport: { width: 1440, height: 950 } });
test.describe.configure({ mode: "parallel", timeout: 35_000 });

test("SDK topic settings use published defaults when optional controls are omitted", async ({ page, context }) => {
  const api = wire();
  Object.assign(api.overview.settings, { enabled: undefined, allow_creation: undefined, max_topics: undefined });
  for (const topic of api.overview.topics) Object.assign(topic, { active: undefined, color: undefined });
  await openTopics(page, context, { api });await catalogReady(page);
  await expect(topicButton(page, "Onboarding")).toBeVisible();
  await openConfiguration(page);
  await expect(limit(page)).toHaveValue("30");
  await expect(page.getByRole("switch", { name: "Tag conversations" })).not.toBeChecked();
  await expect(page.getByRole("switch", { name: "Create new topics" })).toBeChecked();
  expect(api.writes()).toEqual([]);
});

test("admin opens Topics from Agent Configuration, with tenant-wide data at a product selection", async ({ page, context }) => {
  const api = await openTopics(page, context, { fromAgents: true, product: true });
  await expect(page).toHaveURL(/configuration\/topics.*scopeType=product/);
  await catalogReady(page);
  expect(api.calls.find(call => call.path === endpoint)?.headers.get("authorization")).toMatch(/^Bearer /);
  expect(api.calls.filter(call => call.path.startsWith(endpoint)).every(call =>
    [...call.headers.keys()].every(name => !name.startsWith("x-agentflow-scope-")))).toBe(true);
  await page.reload();
  await catalogReady(page);
  await openConfiguration(page);
  await page.getByRole("link", { name: "Inspect conversation conv_failed" }).click();
  await expect(page).toHaveURL(/\/lab\/explorer\/c\/conv_failed.*scopeType=tenant/);
  expect(new URL(page.url()).searchParams.has("scopeId")).toBe(false);
});

test("member deep link is gated and Topics is absent from member navigation", async ({ page, context }) => {
  const api = await openTopics(page, context, { member: true });
  await status(page, "Only tenant administrators can manage topics.");
  await expect(nav(page, "Topics")).toHaveCount(0);
  await expect(settingsForm(page)).toHaveCount(0);
  expect(api.calls).toHaveLength(0);
});

test("tenant-switching host gates a member link without reading Topics", async ({ page, context }) => {
  const api = wire("member");
  await context.route("**/api/runtime-config", async route => {
    const upstream = await route.fetch();
    const config = await upstream.json();
    await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantSwitching: true } } });
  });
  await connect(context, page, "tenant=topics-tenant", base => { base.fetcher = api.fetcher(base.fetcher); }, route);
  await status(page, "Only tenant administrators can manage topics.");
  await expect(settingsForm(page)).toHaveCount(0);
  expect(api.calls).toEqual([]);
  await page.goto("/configuration/model-access?section=tagging-model&tenant=topics-tenant");
  await status(page, "Only tenant administrators can configure the tagging model.");
  expect(api.calls).toEqual([]);
});

test("Core denial blocks editing even when the browser was granted administrator access", async ({ page, context }) => {
  const api = wire();
  api.failures.set("GET " + endpoint, 403);
  await openTopics(page, context, { api });
  await status(page, "Only tenant administrators can manage topics.");
  await expect(add(page)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Retry", exact: true })).toHaveCount(0);
});

test("loads the catalog and recovers from the initial read failing", async ({ page, context }) => {
  const api = wire();
  let release!: () => void;
  const waiting = new Promise<void>(resolve => { release = resolve; });
  api.beforeRead(async () => { await waiting; });
  await openTopics(page, context, { api });
  try {
    await expect(page.getByRole("status").filter({ hasText: "Loading topics…" })).toHaveCount(1);
    await expect(page.locator("acorn-view-result acorn-loading-indicator")).toBeVisible();
  } finally {
    release();
  }
  await catalogReady(page);
  api.once.set("GET " + endpoint, 503);
  const beforeRetry = api.calls.length;
  await page.reload();
  await catalogReady(page);
  expect(api.calls.slice(beforeRetry).filter(call => call.path === endpoint)).toHaveLength(2);
  await expect(page.getByText("Couldn’t load topics.", { exact: true })).toHaveCount(0);
  api.failures.set("GET " + endpoint, 400);
  await page.reload();
  await status(page, "Couldn’t load topics.");
  await topicsTab(page, "Configuration").click();
  await status(page, "Couldn’t load topics.");
  api.failures.clear();
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(settingsForm(page)).toBeVisible();
  await openCatalog(page);
});

test("Topics opens Catalog first and keeps the tagging draft when switching tabs on a phone", async ({ page, context }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const api = await openTopics(page, context);
  const title = page.getByRole("heading", { name: "Topics", level: 1 });
  const tablist = page.getByRole("tablist", { name: "Topics sections" });
  await expect(title).toHaveCount(1);
  await expect(tablist).toHaveAttribute("data-acorn-tabs-list", "grouped");
  await expect(tablist.getByRole("tab")).toHaveText(["Catalog", "Configuration"]);
  await expect(topicsTab(page, "Catalog")).toHaveAttribute("aria-selected", "true");
  await expect(catalog(page)).toBeVisible();
  await topicsTab(page, "Catalog").press("ArrowRight");
  await expect(topicsTab(page, "Configuration")).toHaveAttribute("aria-selected", "true");
  await expect(page).toHaveURL(/#configuration$/);
  await limit(page).fill("31");
  await topicsTab(page, "Configuration").press("ArrowLeft");
  await expect(topicsTab(page, "Catalog")).toHaveAttribute("aria-selected", "true");
  await expect(page).not.toHaveURL(/#/);
  await expect(catalog(page)).toBeVisible();
  await expect(settingsForm(page)).toBeHidden();
  await expect(title).toBeVisible();
  await topicsTab(page, "Catalog").press("ArrowRight");
  await expect(limit(page)).toHaveValue("31");
  expect(api.writes()).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("tagging settings validate and save together only on request, then survive reload", async ({ page, context }) => {
  const api = await openTopics(page, context);
  await openConfiguration(page);
  const tagging = page.getByRole("switch", { name: "Tag conversations" });
  await expect(tagging).toHaveAccessibleDescription(/24 hours of inactivity/);
  await expect(page.getByRole("region", { name: "Collection status" })).toContainText("24 hours of inactivity");
  await expect(page.getByRole("region", { name: "Collection status" })).toContainText("every five minutes in batches of 10");
  await expect(settingsSave(page)).toBeDisabled();
  await tagging.check();
  await page.getByRole("switch", { name: "Create new topics" }).uncheck();
  for (const value of ["0", "101", "2.5", ""]) {
    await limit(page).fill(value);
    await expect(settingsSave(page)).toBeDisabled();
    await status(page, "Enter a whole number from 1 to 100.");
  }
  expect(api.writes()).toEqual([]);
  await limit(page).fill("100");
  await settingsSave(page).click();
  await status(page, "Settings saved.");
  expect(api.writes()).toEqual([{ method: "PUT", path: endpoint + "/settings", body: { enabled: true, allow_creation: false, max_topics: 100 } }]);
  await page.reload();
  await expect(page.getByRole("switch", { name: "Tag conversations" })).toBeChecked();
  await expect(page.getByRole("switch", { name: "Create new topics" })).not.toBeChecked();
  await expect(limit(page)).toHaveValue("100");
});

test("settings rejection retains the draft and an accepted write can be checked without sending it twice", async ({ page, context }) => {
  const api = await openTopics(page, context);
  await openConfiguration(page);
  await limit(page).fill("41");
  api.failures.set("PUT " + endpoint + "/settings", 422);
  await settingsSave(page).click();
  await status(page, "Couldn’t save settings.");
  await expect(limit(page)).toHaveValue("41");
  expect(api.overview.settings.max_topics).toBe(25);
  api.failures.clear();
  api.afterWrite(() => api.failures.set("GET " + endpoint, 400));
  await settingsSave(page).click();
  const check = page.getByRole("button", { name: "Check saved settings" });
  await expect(check).toBeVisible();
  await expect(settingsSave(page)).toBeDisabled();
  expect(api.overview.settings.max_topics).toBe(41);
  await openCatalog(page);
  await expect(add(page)).toBeDisabled();
  await expect(check).toBeVisible();
  api.failures.clear();
  await check.click();
  await status(page, "Settings saved.");
  expect(api.writes()).toHaveLength(2);
});

test("collection status reports ongoing work and links to an affected conversation and Lab Analytics", async ({ page, context }) => {
  const api = await openTopics(page, context);
  await openConfiguration(page);
  const collection = page.getByRole("region", { name: "Collection status" });
  await expect(collection.getByRole("heading", { name: "Collection status" })).toBeVisible();
  await expect(collection).toContainText(/New activity since.*Untouched historical conversations are excluded/);
  await expect(page.getByText(/Last collection cycle/)).toBeVisible();
  await expectProcessingCounts(page, [12, 2, 1, 1]);
  await status(page, "Work pending");
  await status(page, "The tagging provider timed out.");
  await status(page, "The provider rejected this request.");
  await status(page, "Awaiting a confirmed provider outcome.");
  await limit(page).fill("20");
  await page.getByRole("link", { name: "Inspect conversation conv_failed" }).click();
  await expect(page).toHaveURL(/\/lab\/explorer\/c\/conv_failed\?/);
  await page.goBack();
  await expect(limit(page)).toHaveValue("20");
  await page.getByRole("link", { name: "Go to analytics", exact: true }).click();
  await expect(page).toHaveURL(/\/lab\/analytics\?/);
  await expect(page.getByRole("heading", { name: "Analytics", level: 1, exact: true })).toBeVisible();
  expect(api.writes()).toEqual([]);
});

test("idle collection shows never run and zero counts, and Other offers no editing action", async ({ page, context }) => {
  const api = wire();
  api.overview.topics = [{ ...reserved }];
  Object.assign(api.overview.processing, { last_run_at: null, cycle_pending: false, last_error: null, issues: [], status_counts: {} });
  await openTopics(page, context, { api });
  await openConfiguration(page);
  await status(page, "Collection has not run yet.");
  await status(page, "Idle");
  await expectProcessingCounts(page, [0, 0, 0, 0]);
  await openCatalog(page);
  await expect(catalog(page).getByRole("row", { name: /Other.*Reserved/ })).toBeVisible();
  await expect(page.getByText(/Topics will be discovered/)).toBeVisible();
  await catalog(page).getByRole("rowheader", { name: "Other", exact: true }).click();
  await expect(editor(page)).toHaveCount(0);
  expect(api.writes()).toEqual([]);
});

test("create validates and trims fields, supports keyboard color selection and restores focus after saving", async ({ page, context }) => {
  const api = await openTopics(page, context);
  await add(page).click();
  await expect(topicName(page)).toBeFocused();
  await expect(topicName(page)).toHaveAttribute("placeholder", "e.g. Billing questions");
  await expect(definition(page)).toHaveAttribute("placeholder", "e.g. Questions about invoices, charges, or refunds.");
  await expect(fieldColor(page)).toHaveText("#f4511e");
  const create = editor(page).getByRole("button", { name: "Create topic", exact: true });
  await topicName(page).fill("   ");
  await definition(page).fill("Planning launches.");
  await expect(create).toBeDisabled();
  await definition(page).clear();
  await topicName(page).fill("  Product launches  ");
  await expect(create).toBeDisabled();
  await expect(topicName(page)).toHaveAttribute("maxlength", "80");
  await expect(definition(page)).toHaveAttribute("maxlength", "500");
  await definition(page).fill("  Planning launches.  ");
  const defaultColor = editor(page).getByRole("button", { name: "Red orange, #f4511e", exact: true });
  const green = editor(page).getByRole("button", { name: "Dark green, #0a8043", exact: true });
  await definition(page).press("Tab");
  await expect(defaultColor).toBeFocused();
  await defaultColor.press("ArrowRight");
  await expect(green).toBeFocused();
  await expect(defaultColor).toHaveAttribute("aria-pressed", "true");
  await green.press("Space");
  await expect(green).toHaveAttribute("aria-pressed", "true");
  await green.press("Tab");
  await expect(create).toBeFocused();
  await create.press("Enter");
  await status(page, "Topic saved.");
  await expect(add(page)).toBeFocused();
  await expect(catalog(page).getByRole("row", { name: /Product launches.*Planning launches.*Active/ })).toBeVisible();
  expect(api.writes()).toEqual([{ method: "POST", path: endpoint + "/catalog", body: { name: "Product launches", description: "Planning launches.", color: "#0A8043", active: true } }]);
  await page.reload();
  await expect(topicButton(page, "Product launches")).toBeVisible();
});

test("Close and Escape protect a new topic draft and discard only on confirmation", async ({ page, context }) => {
  const api = await openTopics(page, context);
  const close = editor(page).locator("header").getByRole("button", { name: "Close dialog", exact: true });
  const discard = page.getByRole("alertdialog", { name: "Discard new topic?" });
  const keepEditing = discard.getByRole("button", { name: "Keep editing" });
  await add(page).click();
  await expect(close).toBeVisible();
  await expect(editor(page).getByRole("button", { name: "Cancel", exact: true })).toHaveCount(0);
  await close.click();
  await expect(discard).toBeHidden();
  await expect(add(page)).toBeFocused();

  await add(page).click();
  await topicName(page).fill("Product launches");
  await topicName(page).press("Escape");
  await expect(discard).toBeVisible();
  await expect(keepEditing).toBeFocused();
  await keepEditing.click();
  await expect(discard).toBeHidden();
  await expect(topicName(page)).toBeFocused();
  await expect(topicName(page)).toHaveValue("Product launches");
  await close.click();
  await expect(discard).toBeVisible();
  await keepEditing.click();
  await expect(close).toBeFocused();
  await expect(topicName(page)).toHaveValue("Product launches");
  await close.click();
  await discard.getByRole("button", { name: "Discard topic" }).click();
  await expect(editor(page)).toBeHidden();
  await expect(add(page)).toBeFocused();
  await add(page).click();
  await expect(topicName(page)).toHaveValue("");
  await expect(definition(page)).toHaveValue("");
  expect(api.writes()).toEqual([]);
});

test("keyboard editing, archiving and restoring a topic preserve its identity and definition", async ({ page, context }) => {
  const api = await openTopics(page, context);
  await topicButton(page, "Onboarding").press("Enter");
  await expect(fieldColor(page)).toHaveText("#4285f4");
  await topicName(page).fill("Team onboarding");
  await editor(page).getByRole("button", { name: "Save topic", exact: true }).click();
  await catalog(page).getByRole("cell", { name: "Getting a new team set up.", exact: true }).click();
  await expect(editor(page)).toContainText("Archiving preserves existing conversation labels.");
  await editor(page).getByRole("button", { name: "Archive topic", exact: true }).click();
  await expect(catalog(page).getByRole("row", { name: /Team onboarding.*Archived/ })).toBeVisible();
  await topicButton(page, "Team onboarding").click();
  await editor(page).getByRole("button", { name: "Restore topic", exact: true }).click();
  await expect(catalog(page).getByRole("row", { name: /Team onboarding.*Getting a new team set up.*Active/ })).toBeVisible();
  expect(api.writes()).toEqual([true, false, true].map(active => ({
    method: "PUT", path: endpoint + "/catalog/onboarding",
    body: { name: "Team onboarding", description: "Getting a new team set up.", color: "#4285F4", active },
  })));
});

test("topic rejection retains fields and failed catalog readback offers a read-only check", async ({ page, context }) => {
  const api = await openTopics(page, context);
  await topicButton(page, "Billing").click();
  await definition(page).fill("Invoices and payment terms.");
  api.failures.set("PUT " + endpoint + "/catalog/billing", 422);
  const save = editor(page).getByRole("button", { name: "Save topic", exact: true });
  await save.click();
  await expect(editor(page).getByRole("alert")).toContainText("Couldn’t save topic.");
  await expect(definition(page)).toHaveValue("Invoices and payment terms.");
  api.failures.clear();
  api.afterWrite(() => api.failures.set("GET " + endpoint, 400));
  await save.click();
  const check = page.getByRole("button", { name: "Check topic catalog" });
  await expect(check).toBeVisible();
  await expect(add(page)).toBeDisabled();
  await openConfiguration(page);
  await expect(settingsSave(page)).toBeDisabled();
  await expect(check).toBeVisible();
  api.failures.clear();
  await check.click();
  await expect(catalog(page).getByRole("row", { name: /Billing.*Invoices and payment terms.*Archived/ })).toBeVisible();
  expect(api.writes()).toHaveLength(2);
});

test("inline tagging model saves only the conversation topics helper and can clear it", async ({ page, context }) => {
  const api = await openTopics(page, context);
  api.model.config.helper_models.conversation_topics = "openai/chat-vision";
  await openConfiguration(page);
  const tagging = page.getByRole("region", { name: "Conversation tagging", exact: true });
  const picker = tagging.getByRole("button", { name: "Tagging model", exact: true });
  await expect(picker).toHaveAccessibleDescription(/chat-vision.*Unavailable/);
  await picker.click();
  const choices = page.getByRole("listbox");
  await expect(choices.getByRole("option", { name: "Beta chat" })).toHaveCount(0);
  await expect(choices.getByRole("option", { name: /Vision chat|chat-vision/ })).toHaveCount(0);
  await choices.getByRole("group", { name: "OpenAI", exact: true }).getByRole("option", { name: "Alpha chat" }).click();
  await limit(page).fill("31");
  await openCatalog(page);
  await openConfiguration(page);
  await expect(picker).toContainText("Alpha chat");
  expect(api.writes()).toEqual([]);
  const save = tagging.getByRole("button", { name: "Save tagging model" });
  api.afterWrite(() => api.failures.set("GET " + modelEndpoint, 400));
  await save.click();
  await status(page, "Couldn’t confirm the saved tagging model.");
  api.failures.delete("GET " + modelEndpoint);
  await tagging.getByRole("button", { name: "Check saved tagging model" }).click();
  await status(page, "Tagging model saved.");
  await expect(limit(page)).toHaveValue("31");
  expect(api.overview.settings.max_topics).toBe(25);
  api.afterWrite(() => {});
  await page.reload();
  await expect(picker).toContainText("Alpha chat");
  await picker.click();
  await choices.getByRole("option", { name: "No model configured" }).click();
  await save.click();
  await status(page, "Tagging model saved.");
  expect(api.model.config.helper_models).toEqual({ ...api.otherHelpers, conversation_topics: null });
  expect(api.writes()).toEqual(["openai/chat-a", null].map(model => ({
    method: "PUT", path: modelEndpoint + "/helper-models", body: { helper_models: { ...api.otherHelpers, conversation_topics: model } },
  })));
});
