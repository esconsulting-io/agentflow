import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { writeFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";
import { callbackFixture, grantAccessToken } from "./auth0-fixture";
import { sdkCostApi } from "../fixtures/sdk-cost-api";
import { hierarchy } from "../fixtures/sdk-scope-directory";
import { agentWire } from "../fixtures/sdk3-contract.ts";

const root = "/lab/explorer";
const wireRoot = "/api/v1";
const listEndpoint = wireRoot + "/conversations";
const assignedTopic = { id: "onboarding", name: "Onboarding", active: true };
const signedOwner = "afp:v1:human:YXV0aDA:aXNzdWVy:b3duZXI";
const otherOwner = "afp:v1:human:YXV0aDA:aXNzdWVy:b3RoZXI";
const recordedScope = { status: "recorded", version: 1, path: [
  { provider: "fabrikam", scope_type: "product", scope_id: "recorded-product", display_name: "Payments" },
  { provider: "fabrikam", scope_type: "account", scope_id: "recorded-account", display_name: "Harbor Fitness" },
] };
function record(id: string, title: string, day: string, owner = signedOwner, origin = "user_chat") {
  return {
    latest_run_status:null,owner_principal:null,id, title, owner_user_id: owner, agent_id: "support-agent",
    owner: { id: owner, name: owner === signedOwner ? "Maya Chen" : "Jordan Lee" },
    created_at: day + "T12:00:00Z", updated_at: day + "T16:00:00Z", origin_type: origin, is_active: true,
    feedback_summary: { positive: owner === signedOwner, negative: owner !== signedOwner },
    creation_scope: recordedScope, metadata: {},
  };
}
const first = record("conv_current", "Workspace invitation", "2026-11-18");
const second = record("conv_next", "Billing export", "2026-11-12", otherOwner);
const before = record("conv_before", "Before the selected window", "2026-11-11");
const end = record("conv_end", "On the exclusive end", "2026-11-19");
const excluded = record("conv_system", "Internal system conversation", "2026-11-16", signedOwner, "system_chat");
const direct = { ...record("conv_direct", "Direct-only transcript", "2026-10-10"), creation_scope: { status: "unknown" } };
const foreign = record("conv_foreign", "Other tenant secret", "2026-11-18");
const filteredQuery = "topicId=onboarding&createdFrom=2026-11-12&createdBefore=2026-11-19";

async function connect(context: BrowserContext, page: Page, path = root, settings: {
  member?: boolean; scope?: "product" | "division" | "squad"; selectedTenant?: boolean; cursor?: boolean; bare?: boolean;
  failure?: number; blockList?: Promise<void>; multipleResponses?: boolean;
} = {}) {
  const base = sdkCostApi();
  const directory = settings.scope ? hierarchy(base.directory) : null;
  const initialScope = settings.scope === "squad" ? directory?.tier1 : settings.scope === "division" ? directory?.support : directory?.product;
  const calls: { path: string; url: URL; method: string; headers: Record<string, string>; body: unknown }[] = [];
  const control = { revoked: false, failure: settings.failure ?? 0, blockList: settings.blockList, wrongDetail: false };
  if (!settings.selectedTenant) grantAccessToken(context, { scope: settings.member ? "openid" : "agentflow:admin" });
  if (settings.selectedTenant) {
    base.control.standalone = true;
    await context.route("**/api/runtime-config", async route => {
      const response = await route.fetch(), config = await response.json();
      await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantSwitching: true } } });
    });
  }
  await context.route("**/api/agentflow/api/v1/**", async route => {
    const request = route.request(), url = new URL(request.url()), method = request.method();
    const endpoint = url.pathname.slice(url.pathname.indexOf(wireRoot)), headers = request.headers();
    const token = headers.authorization?.replace(/^Bearer /, "") ?? "";
    const body = request.postDataJSON();
    const reply = (json: unknown, status = 200) => route.fulfill({ status, json });
    const isExplorer = endpoint === listEndpoint || endpoint.startsWith(listEndpoint + "/") || endpoint.startsWith(wireRoot + "/conversation-topics") ||
      endpoint === wireRoot + "/agents" || endpoint.startsWith(wireRoot + "/tenant/agents/");
    if (!isExplorer) {
      const wireHeaders = { ...headers };
      if (!settings.selectedTenant && token.split(".").length === 3) wireHeaders.authorization = "Bearer local-fixture-access-token";
      const fetcher = directory && endpoint.startsWith(wireRoot + "/admin/scopes/") ? base.directory.fetcher : base.fetcher;
      const result = await fetcher(request.url(), { headers: wireHeaders, method, body: request.postDataBuffer() as BodyInit | null });
      return route.fulfill({ status: result.status, contentType: "application/json", body: await result.text() });
    }
    calls.push({ path: endpoint, url, method, headers, body });
    if (!token || control.revoked || settings.member) return reply({ detail: "Tenant admin required" }, 403);
    const tenant = headers["x-agentflow-tenant"] ?? "cost-tenant-a";
    if (endpoint === wireRoot + "/agents") return reply([agentWire({ id: "support-agent", name: "support", display_name: "Support agent" })]);
    if (endpoint.startsWith(wireRoot + "/tenant/agents/")) return reply({ detail: "Not Found" }, 404);
    if (endpoint === wireRoot + "/conversation-topics") return reply({ topics: [assignedTopic] });
    if (endpoint === wireRoot + "/conversation-topics/assignments") {
      const ids = (body as { conversation_ids: string[] }).conversation_ids;
      return reply(Object.fromEntries(ids.map(id => [id, id === first.id || id === second.id ? [assignedTopic] : []])));
    }
    if (endpoint.includes("/context-usage/") && !url.searchParams.has("scope")) return reply({ detail: "Raw context unavailable" }, 404);
    if (url.searchParams.get("scope") !== "tenant") return reply({ detail: "Wrong visibility" }, 400);
    const scopeId = headers["x-agentflow-scope-id"];
    const scopeHeaders = Object.keys(headers).filter(header => header.startsWith("x-agentflow-scope-"));
    if (scopeHeaders.length) {
      const path = scopeId && directory ? base.directory.scopePaths.get(scopeId) : null;
      const expected = path?.path.map(ref => ({ provider: ref.provider, scopeType: ref.scope_type, scopeId: ref.scope_id }));
      if (!path || scopeHeaders.length !== 4 || headers["x-agentflow-scope-provider"] !== path.provider_id ||
        headers["x-agentflow-scope-type"] !== path.scope.scope_type || headers["x-agentflow-scope-path"] !== JSON.stringify(expected)) {
        return reply({ detail: "Invalid selected hierarchy" }, 403);
      }
    }
    const inScope = (row: { id: string }) => !scopeId || row.id === (scopeId === directory?.second.ref.scope_id ? second.id : first.id);
    if (endpoint === listEndpoint) {
      await control.blockList;
      if (control.failure) return reply({ detail: "Synthetic list issue" }, control.failure);
      const owners = (url.searchParams.get("owner_user_ids") ?? url.searchParams.get("owner_user_id"))?.split(",");
      const feedback = url.searchParams.get("feedback"), topic = url.searchParams.get("topic_id");
      const lo = url.searchParams.get("created_from"), hi = url.searchParams.get("created_before");
      const exclusions = url.searchParams.get("exclude_origin_type")?.split(",") ?? [];
      const rows = (tenant === "cost-tenant-a" ? [end, first, excluded, second, before] : [foreign]).filter(row =>
        inScope(row) && !exclusions.includes(row.origin_type) && (!owners || owners.includes(row.owner_user_id)) &&
        (!feedback || feedback === "positive" && row.feedback_summary.positive || feedback === "negative" && row.feedback_summary.negative) &&
        (!topic || topic === assignedTopic.id && [first, second, before, end].includes(row)) &&
        (!lo || row.created_at.slice(0, 10) >= lo) && (!hi || row.created_at.slice(0, 10) < hi));
      const offset = Number(url.searchParams.get("offset") ?? url.searchParams.get("cursor")?.split("-").at(-1) ?? 0);
      const conversations = rows.slice(offset, offset + 1), has_more = offset + 1 < rows.length;
      return reply(settings.cursor ? { conversations, has_more, next_cursor: has_more ? "cursor-" + (offset + 1) : null }
        : { conversations, total: rows.length, limit: 1, offset, has_more });
    }
    const id = endpoint.slice(listEndpoint.length + 1).split("/")[0];
    const saved = (tenant === "cost-tenant-a" ? [first, second, direct] : [foreign]).find(row => row.id === id && inScope(row));
    if (!saved) return reply({ detail: "Not found" }, 404);
    if (endpoint.endsWith("/info")) return reply({
      conversation_id: saved.id, owner_user_id: saved.owner_user_id, total_cost_usd: "0.00052",
      message_count: 2, tool_call_count: 1, artifact_count: 0, duration_seconds: 64,
    });
    return reply({
      conversation: control.wrongDetail ? foreign : saved, markers: [],
      messages: [
        { id: "part_user", role: "user", content: "Where can I invite another user?", timestamp: saved.created_at },
        { id: "part_assistant", role: "assistant", content: "Open the workspace’s invitation settings.", timestamp: saved.updated_at,
          request_user_part_id: "part_user", feedback: "thumbs_up", status: "completed",
          metadata: { debug_capture: true, root_call_id: "root-call", context_usage: { version: 1, detail_available: true, categories: [] } },
          unifiedEvents: [
            { type: "start", call_id: "root-call", timestamp: Date.parse(saved.updated_at) - 1200, metadata: { name: "Invite answer", model: "Support model" } },
            { type: "end", call_id: "root-call", timestamp: saved.updated_at, metadata: { name: "Invite answer" } },
          ],
        },
        ...(settings.multipleResponses ? [
          { id: "part_followup", role: "user", content: "What should I do next?" },
          { id: "part_followup_answer", role: "assistant", content: "Send the invitation.",
            request_user_part_id: "part_followup", feedback: "thumbs_down", status: "completed" },
        ] : []),
      ],
    });
  });
  const auth = await callbackFixture(context);
  const dest = new URL(path, "https://local.invalid");
  const provider = directory?.provider ?? base.context.provider;
  if (!settings.bare) {
    dest.searchParams.set("provider", provider.provider_id);
    dest.searchParams.set("scopeType", initialScope?.ref.scope_type ?? "tenant");
    if (initialScope) dest.searchParams.set("scopeId", initialScope.ref.scope_id);
  }
  if (settings.selectedTenant) dest.searchParams.set("tenant", "cost-tenant-a");
  await page.goto(dest.pathname + dest.search);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await auth.tokenRequested;
  auth.release();
  return { calls, control, base };
}

test("local/lab.explorer.scope and filter — division review and Analytics drilldown", async ({ page, context }, testInfo) => {
  if (process.env.BUGSPRAY_CHILD_SCOPE_EVIDENCE) await page.emulateMedia({ reducedMotion: "reduce" });
  const { calls } = await connect(context, page, root + "?" + filteredQuery + "&feedback=positive", { scope: "division" });
  await expect(page.getByRole("link", { name: first.title })).toBeVisible({ timeout: 8000 });
  await expect(page.getByText("Conversations in Connected product / Support", { exact: true })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "Source scope", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "Payments / Harbor Fitness", exact: true })).toBeVisible();
  await expect(page.getByRole("table", { name: "Conversations" }).locator("tbody tr")).toHaveCount(1);
  if (process.env.BUGSPRAY_CHILD_SCOPE_EVIDENCE) {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.screenshot({ path: testInfo.outputPath("explorer-source-column.png") });
  }
  const list = calls.find(call => call.path === listEndpoint)!;
  expect(Object.fromEntries(list.url.searchParams)).toMatchObject({
    scope: "tenant", topic_id: "onboarding", created_from: "2026-11-12", created_before: "2026-11-19",
    feedback: "positive", exclude_origin_type: "agent_lab,system_chat",
  });
  expect(list.headers["x-agentflow-scope-id"]).toBe("division-support");
  await page.getByRole("link", { name: first.title }).click();
  await expect(page.getByRole("definition").filter({ hasText: "Payments / Harbor Fitness" })).toBeVisible();
  if (process.env.BUGSPRAY_CHILD_SCOPE_EVIDENCE) {
    await page.screenshot({ path: testInfo.outputPath("explorer-review.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(page.getByRole("button", { name: "Close conversation", exact: true })).toBeInViewport();
    await page.screenshot({ path: testInfo.outputPath("explorer-phone.png"), animations: "disabled" });
    await page.setViewportSize({ width: 1440, height: 900 });
  }
  expect(calls.find(call => call.path.endsWith("/timeline"))?.headers["x-agentflow-scope-id"]).toBe("division-support");
  await page.getByRole("complementary", { name: "Conversation details" }).getByText("Usage and cost").click();
  await expect(page.getByText("$0.00052", { exact: true })).toBeVisible();
  expect(calls.find(call => call.path.endsWith("/info"))?.headers["x-agentflow-scope-id"]).toBe("division-support");
  await expect(page).toHaveURL(/topicId=onboarding/);
  if (process.env.BUGSPRAY_UI_PROBES) {
    const helper = await import(pathToFileURL(process.env.BUGSPRAY_UI_PROBES).href);
    const capture = helper.createUiReviewCapture(page, "/lab/explorer", "conversation-source-scope");
    const panel = page.locator("#lab-detail-panel");
    const close = page.getByRole("button", { name: "Close conversation", exact: true });
    const opener = page.getByRole("link", { name: first.title, exact: true });
    await capture.readText("column-header", page.getByRole("columnheader", { name: "Source scope", exact: true }));
    await capture.readText("cell-label", page.getByRole("cell", { name: "Payments / Harbor Fitness", exact: true }));
    if (await close.count() === 1) {
      await close.click();
      const probes = helper.createUiReviewProbes(capture, 180);
      await probes.run("dismiss-returns-focus", { launcher: opener, dialog: panel, dismiss: close });
      await probes.run("keyboard-opens-record", { keyboardTarget: opener, destination: panel });
    }
    await writeFile(testInfo.outputPath("ui-review.json"), JSON.stringify(await capture.evidence()));
  }
});

test("Explorer shows agent names from Core's agent list in the table and the review", async ({ page, context }) => {
  const agentPaths = new Set<string>();
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (/\/api\/v1\/.*agents/.test(path)) agentPaths.add(path.slice(path.indexOf(wireRoot)));
  });
  await connect(context, page, root + "?" + filteredQuery);
  await expect(page.getByRole("row").filter({ hasText: first.title }).getByRole("cell", { name: "Support agent", exact: true })).toBeVisible();
  await page.getByRole("link", { name: first.title, exact: true }).click();
  await expect(page.locator("#lab-detail-panel").getByRole("definition").filter({ hasText: "Support agent" })).toHaveCount(1);
  expect([...agentPaths]).toEqual([wireRoot + "/agents"]);
});

test("Explorer omits the source column in a leaf workspace", async ({ page, context }) => {
  await connect(context, page, root, { scope: "squad" });
  await expect(page.getByRole("link", { name: first.title, exact: true })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "Source scope", exact: true })).toHaveCount(0);
});

test("local/lab.explorer.scope — switching products refreshes results and rechecks the open conversation", async ({ page, context }) => {
  await connect(context, page, root + "?" + filteredQuery, { scope: "product" });
  await expect(page.getByRole("link", { name: first.title, exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Next", exact: true })).toHaveCount(0);
  await expect(page.getByText("Conversations in Connected product", { exact: true })).toBeVisible();
  await page.getByRole("link", { name: first.title, exact: true }).click();
  await expect(page.getByRole("heading", { name: first.title, exact: true })).toBeVisible();

  const scopePicker = page.getByRole("button", { name: /^Switch scope\. Current:/ }).filter({ visible: true });
  await scopePicker.click();
  await page.getByRole("combobox", { name: "Product", exact: true }).click();
  await page.getByRole("option", { name: "Second product", exact: true }).click();
  await page.getByRole("button", { name: "Apply context", exact: true }).click();

  await expect(page.getByText("Conversations in Second product", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: second.title, exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Conversation unavailable", exact: true })).toBeVisible();
  await expect(page.getByText(first.title, { exact: true })).toHaveCount(0);
  await expect(page).toHaveURL(/topicId=onboarding/);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Conversation unavailable", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: second.title, exact: true })).toBeVisible();

  await scopePicker.click();
  await page.getByRole("combobox", { name: "Product", exact: true }).click();
  await page.getByRole("option", { name: "Tenant level", exact: true }).click();
  await page.getByRole("button", { name: "Apply context", exact: true }).click();
  await expect(page.getByText("All tenant conversations", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: first.title, exact: true })).toBeVisible();
});

test("local/lab.explorer.denied — signed member cannot make an admin data request from a direct route", async ({ page, context }) => {
  const { calls } = await connect(context, page, root + "/c/conv_foreign", { member: true });
  await expect(page.getByText("Only tenant administrators can review conversations.", { exact: true })).toBeVisible({ timeout: 8000 });
  expect(calls).toEqual([]);
  await expect(page.getByRole("table")).toHaveCount(0);
});

test("local/lab.explorer.deeplink — reads independent detail and rejects a foreign conversation", async ({ page, context }) => {
  const { calls } = await connect(context, page, root + "/c/" + direct.id + "?" + filteredQuery, { selectedTenant: true });
  await expect(page.getByRole("heading", { name: direct.title, exact: true })).toBeVisible({ timeout: 8000 });
  await expect(page.getByText("Creation scope unknown", { exact: true })).toBeVisible();
  const review = page.locator("#lab-detail-panel");
  await expect(review.locator("acorn-composer, input:visible, textarea:visible, [contenteditable=true]:visible")).toHaveCount(0);
  await expect(review.getByRole("button", { name: /Thumbs up|Thumbs down|Regenerate|Send/ })).toHaveCount(0);
  expect(calls.find(call => call.path.endsWith("/" + direct.id + "/timeline"))?.headers["x-agentflow-tenant"]).toBe("cost-tenant-a");
  const current = new URL(page.url()); current.pathname = root + "/c/" + foreign.id;
  await page.goto(current.href);
  await expect(page.getByRole("heading", { name: "Conversation unavailable", exact: true })).toBeVisible();
  await expect(page.getByText(foreign.title)).toHaveCount(0);
  await page.getByRole("button", { name: "Return to Explorer" }).click();
  await expect(page).toHaveURL(/topicId=onboarding/);
});

for (const cursor of [false, true]) {
  test("local/lab.explorer.load-more — " + (cursor ? "cursor" : "verified offsets") + " with previous and next controls", async ({ page, context }) => {
    const { calls } = await connect(context, page, root + "?" + filteredQuery, { cursor });
    await expect(page.getByRole("link", { name: first.title })).toBeVisible({ timeout: 8000 });
    const collection = page.locator("acorn-collection#explorer-title");
    await expect(collection.getByRole("heading", { name: "Explorer", level: 1 })).toBeVisible();
    const header = page.locator('#agent-lab-shell > [slot="surface-header"]');
    await expect(header.getByRole("heading", { name: "Explorer", exact: true }).locator("[data-acorn-heading-icon]")).toBeVisible();
    const pager = collection.locator("acorn-pagination").getByRole("navigation", { name: "Explorer pages" });
    await expect(pager.getByRole("button", { name: "Previous", exact: true })).toBeDisabled();
    await expect(pager.getByRole("button", { name: "Last", exact: true })).toHaveCount(0);
    await pager.getByRole("button", { name: "Next", exact: true }).press("Enter");
    await expect(page.getByRole("link", { name: second.title })).toBeFocused();
    const next = calls.filter(call => call.path === listEndpoint).at(-1)!;
    expect(next.url.searchParams.get(cursor ? "cursor" : "offset")).toBe(cursor ? "cursor-1" : "1");
    expect(next.url.searchParams.get(cursor ? "offset" : "cursor")).toBe(null);
    const search = page.getByRole("searchbox", { name: "Search titles on this page", exact: true });
    await search.fill("Workspace invitation");
    await expect(collection.getByRole("heading", { name: "No matches on this page", exact: true })).toBeVisible();
    await expect(pager.getByRole("button", { name: "Next", exact: true })).toBeDisabled();
    await pager.getByRole("button", { name: "Previous", exact: true }).click();
    await expect(page.getByRole("link", { name: first.title })).toBeVisible();
    await search.fill("");
    await page.getByRole("button", { name: "Next", exact: true }).click();
    await expect(page.getByRole("link", { name: second.title })).toBeVisible();
    await page.getByRole("button", { name: "Conversation", exact: true }).click();
    await expect(page.getByRole("table").locator("tbody tr").first()).toContainText(second.title);
    await expect(page.getByRole("columnheader", { name: "Conversation" })).toHaveAttribute("aria-sort", "ascending");
  });
}

test("local/lab.explorer.review — copy, info, saved feedback, execution events and source handoff", async ({ page, context }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const { calls } = await connect(context, page, root + "/c/" + first.id + "?" + filteredQuery, { multipleResponses: true });
  const panel = page.locator("#lab-detail-panel");
  const transcript = panel.getByRole("region", { name: "Conversation messages" });
  const response = transcript.getByRole("listitem").filter({ has: page.getByRole("article").filter({ hasText: "Open the workspace’s invitation settings." }) });
  const followup = transcript.getByRole("listitem").filter({ has: page.getByRole("article").filter({ hasText: "Send the invitation." }) });
  await expect(response.getByText("Positive feedback", { exact: true })).toBeVisible({ timeout: 8000 });
  await expect(followup.getByText("Negative feedback", { exact: true })).toBeVisible();
  await expect(panel.getByRole("textbox", { name: "Message" })).toHaveCount(0);
  const details = panel.getByRole("complementary", { name: "Conversation details" });
  await expect(details.getByText("Maya Chen", { exact: true })).toBeVisible();
  await expect(details.getByText("Onboarding", { exact: true })).toBeVisible();
  const chatBox = (await transcript.boundingBox())!;
  const railBox = (await details.boundingBox())!;
  expect(chatBox.x + chatBox.width).toBeLessThanOrEqual(railBox.x);
  expect(chatBox.y).toBeLessThan(railBox.y + railBox.height);
  expect(calls.some(call => call.path.endsWith("/info"))).toBe(false);
  await details.getByText("Usage and cost").click();
  await expect(page.getByText("$0.00052", { exact: true })).toBeVisible();
  expect(calls.find(call => call.path.endsWith("/info"))?.url.searchParams.get("scope")).toBe("tenant");
  await response.getByRole("button", { name: "Copy response" }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("Open the workspace’s invitation settings.");
  await followup.getByRole("button", { name: "Copy response" }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("Send the invitation.");
  await expect(followup.getByRole("status")).toHaveText("Response copied.");
  await page.locator("summary").filter({ hasText: /^View execution trace$/ }).press("Enter");
  await expect(page.getByText("Invite answer", { exact: true })).toBeVisible();
  await page.locator('acorn-disclosure[label="Invite answer"]').locator("summary").click();
  await expect(page.getByText("1,200 ms", { exact: true })).toBeVisible();
  await expect(page.getByText("Support model", { exact: true })).toBeVisible();
  await page.locator('acorn-disclosure[label="Inspect context"]').locator("summary").click();
  await expect(page.getByText("Recorded context detail is unavailable.", { exact: true })).toBeVisible();
  const link = response.getByRole("link", { name: "Test in Agent Lab" });
  const target = new URL((await link.getAttribute("href"))!, page.url());
  expect(target.pathname).toBe("/lab/experiments");
  expect(Object.fromEntries(target.searchParams)).toMatchObject({
    source_chat_surface: "explorer", source_conversation_id: first.id,
    source_assistant_part_id: "part_assistant", source_user_part_id: "part_user", source_agent_id: "support-agent", topicId: "onboarding",
  });
  await link.click();
  await expect(page).toHaveURL(/\/lab\/experiments\?.*source_conversation_id=conv_current/);
  await page.goBack();
  await expect(page.getByRole("heading", { name: first.title, exact: true })).toBeVisible();
});

test("Explorer keeps the chat visible when usage fails and retries only the selected conversation’s usage", async ({ page, context }) => {
  const { calls } = await connect(context, page, root + "/c/" + first.id);
  const details = page.getByRole("complementary", { name: "Conversation details" });
  const url = "**/conversations/" + first.id + "/info?*";
  await page.route(url, route => route.fulfill({ status: 400, json: { detail: "No usage available" } }));
  await details.getByText("Usage and cost").click();
  const error = details.getByText("Couldn’t load usage and cost.");
  await expect(error).toBeVisible();
  await expect(page.getByText("Open the workspace’s invitation settings.", { exact: true })).toBeVisible();
  await page.unroute(url);
  await details.getByRole("button", { name: "Try again" }).press("Enter");
  await expect(details.getByText("$0.00052", { exact: true })).toBeVisible();
  await expect(error).toHaveCount(0);
  expect(calls.filter(call => call.path.endsWith("/timeline"))).toHaveLength(1);
});

test("local/lab.explorer.list.retry-success — server failure and retry, no preview fallback", async ({ page, context }) => {
  const demoRequests: string[] = [];
  const collectionWarnings: string[] = [];
  page.on("console", message => {
    if (message.type() === "warning" && message.text().startsWith("acorn-collection:")) collectionWarnings.push(message.text());
  });
  page.on("request", request => { if (request.url().includes("/demo/lab/")) demoRequests.push(request.url()); });
  const { control } = await connect(context, page, root + "?" + filteredQuery, { failure: 503 });
  const collection = page.locator("acorn-collection#explorer-title");
  const failure = collection.getByRole("heading", { name: "Couldn’t load conversations." });
  const retry = collection.getByRole("button", { name: "Reload conversation list", exact: true });
  await expect(failure).toBeVisible({ timeout: 8000 });
  await expect(collection.getByRole("heading", { name: "Explorer", level: 1 })).toBeVisible();
  await expect(collection.getByRole("status").filter({ hasText: "Couldn’t load conversations." })).toHaveCount(1);
  await retry.click();
  await expect(failure).toBeVisible();
  control.failure = 0;
  await retry.click();
  await expect(page.getByRole("link", { name: first.title })).toBeVisible();
  expect(demoRequests).toEqual([]);
  expect(collectionWarnings).toEqual([]);
});

test("local/lab.explorer.filter.clear and history — keep unrelated query and revisit the selected panel", async ({ page, context }) => {
  await connect(context, page, root + "?" + filteredQuery + "&feedback=negative&keep=review");
  await expect(page.getByRole("link", { name: second.title })).toBeVisible({ timeout: 8000 });
  await page.getByRole("link", { name: second.title }).click();
  await expect(page.getByRole("heading", { name: second.title, exact: true })).toBeVisible();
  await page.goBack();
  await expect(page.locator("#lab-detail-panel")).toHaveCount(0);
  await page.goForward();
  await expect(page.getByRole("heading", { name: second.title, exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Close conversation" }).click();
  await page.getByRole("button", { name: "Clear filters" }).click();
  expect(Object.fromEntries(new URL(page.url()).searchParams)).toMatchObject({ keep: "review", scopeType: "tenant" });
  expect(new URL(page.url()).searchParams.has("topicId")).toBe(false);
  await expect(page.getByRole("link", { name: end.title })).toBeVisible();
});

test("local/lab.explorer.deeplink — bare review link resolves the default tenant workspace after sign-in", async ({ page, context }) => {
  await connect(context, page, root + "/" + direct.id + "?keep=review", { bare: true });
  await expect(page.getByRole("heading", { name: direct.title })).toBeVisible({ timeout: 6000 });
  expect(Object.fromEntries(new URL(page.url()).searchParams)).toMatchObject({ keep: "review", scopeType: "tenant" });
});

test("local/lab.explorer.denied — access revocation clears list and open transcript on focus", async ({ page, context }) => {
  const { control } = await connect(context, page, root + "/c/" + first.id + "?" + filteredQuery);
  await expect(page.getByRole("heading", { name: first.title, exact: true })).toBeVisible();
  control.revoked = true;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.getByText("Only tenant administrators can review conversations.", { exact: true })).toBeVisible();
  await expect(page.locator("#lab-detail-panel")).toHaveCount(0);
  await expect(page.getByRole("table", { name: "Conversations" })).toHaveCount(0);
});

test("local/lab.explorer.filter — selects multiple loaded owners and reopens committed selections", async ({ page, context }) => {
  const { calls } = await connect(context, page, root + "?" + filteredQuery);
  await expect(page.getByRole("link", { name: first.title })).toBeVisible();
  const filters = page.locator("acorn-collection#explorer-title > acorn-filter-set");
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await expect(filters).toHaveAccessibleName("Filter conversations");
  const singleOwner = filters.getByRole("button", { name: "Owner: Maya Chen", exact: true, pressed: false });
  await expect(singleOwner).toHaveText("Maya Chen");
  await expect(singleOwner.locator("[data-filter-chip-circle]")).toBeVisible();
  await page.getByRole("button", { name: "Next", exact: true }).click();
  await expect(page.getByRole("link", { name: second.title })).toBeVisible();
  const ownerTrigger = filters.getByRole("button", { name: /^Owner(?:: |$)/ });
  await expect(ownerTrigger.locator("[data-acorn-dropdown-caret]")).toBeVisible();
  await filters.getByRole("button", { name: "Owner", exact: true }).click();
  const maya = page.getByRole("option", { name: "Maya Chen", exact: true });
  const jordan = page.getByRole("option", { name: "Jordan Lee", exact: true });
  await maya.click();
  await jordan.click();
  await expect(ownerTrigger).toHaveAccessibleName(/2/);
  await expect.poll(async () => (calls.filter(call => call.path === listEndpoint).at(-1)?.url.searchParams.get("owner_user_ids") ?? "").split(",").sort()).toEqual([signedOwner, otherOwner].sort());
  await page.keyboard.press("Escape");
  await ownerTrigger.press("Enter");
  await expect(maya).toHaveAttribute("aria-selected", "true");
  await expect(jordan).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Escape");
  await expect(ownerTrigger).toBeFocused();
});

test("local/lab.explorer.detail.switch — a tenant response with a mismatched record identity is never rendered", async ({ page, context }) => {
  const { control } = await connect(context, page, root + "?" + filteredQuery);
  await expect(page.getByRole("link", { name: first.title })).toBeVisible();
  control.wrongDetail = true;
  await page.getByRole("link", { name: first.title }).click();
  await expect(page.getByRole("heading", { name: "Conversation unavailable", exact: true })).toBeVisible();
  await expect(page.getByText(foreign.title)).toHaveCount(0);
});

test("local/lab.explorer.load-more — changing filters fences a late page response", async ({ page, context }) => {
  const { calls, control } = await connect(context, page, root + "?" + filteredQuery);
  await expect(page.getByRole("link", { name: first.title })).toBeVisible({ timeout: 12_000 });
  let resolve!: () => void;
  control.blockList = new Promise<void>(done => { resolve = done; });
  await page.getByRole("button", { name: "Next", exact: true }).click();
  await expect.poll(() => calls.some(call => call.url.searchParams.get("offset") === "1")).toBe(true);
  control.blockList = undefined;
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await page.getByRole("group", { name: "Filter conversations" }).getByRole("button", { name: /^Feedback(?:: |$)/ }).click();
  await page.getByRole("option", { name: "Positive", exact: true }).click();
  await expect(page.getByRole("link", { name: first.title })).toBeVisible();
  resolve();
  await expect(page.getByRole("table", { name: "Conversations" }).locator("tbody tr")).toHaveCount(1);
  await expect(page.getByRole("button", { name: "Next", exact: true })).toHaveCount(0);
});
