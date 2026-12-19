import assert from "node:assert/strict";
import test from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {
  analyticsBounds, analyticsExplorerPath, analyticsWeeks, parseTopicAnalytics, topicShare, TopicAnalyticsError,
} from "../src/lib/topic-analytics.ts";
import { createSdkTopicAnalyticsRepository } from "../src/lib/sdk-topic-analytics.ts";

const bounds = { start: "2026-08-20", end: "2026-09-17" };
const weeks = ["2026-08-17", "2026-08-24", "2026-08-31", "2026-09-07", "2026-09-14"];
const report = {
  weeks,
  conversations: [10, 1, 0, 3, 1],
  classified: [5, 0, 0, 1, 0],
  topics: [{ id: "plan+access", name: "Account access", active: false, counts: [4, 0, 0, 1, 0], feedback: { positive: 2, negative: 1 } }],
};

test("UTC presets include today and keep the exact exclusive end through leap day", () => {
  const localEvening = new Date("2024-02-29T23:59:59-05:00");
  assert.deepEqual(analyticsBounds(28, localEvening), { start: "2024-02-03", end: "2024-03-02" });
  assert.deepEqual(analyticsBounds(84, localEvening), { start: "2023-12-09", end: "2024-03-02" });
  assert.deepEqual(analyticsBounds(364, localEvening), { start: "2023-03-04", end: "2024-03-02" });
  assert.deepEqual(analyticsWeeks(bounds), weeks);
  assert.throws(() => analyticsWeeks({ start: "2026-02-30", end: bounds.end }), RangeError);
  assert.throws(() => analyticsWeeks({ start: bounds.end, end: bounds.start }), RangeError);
  assert.throws(() => analyticsWeeks({ start: "2025-08-01", end: bounds.end }), RangeError);
});

test("weekly Explorer URLs clip both edges and preserve tenant and hierarchy parameters", () => {
  const context = "?tenant=tenant-a&provider=standalone&scopeType=division&scopeId=division-support&q=unrelated";
  const read = (week: string | undefined, feedback?: "positive" | "negative") => {
    const href = analyticsExplorerPath(bounds, "plan+access", context, week, feedback);
    return Object.fromEntries(new URL(href, "https://workspace.invalid").searchParams);
  };
  const target = { topicId: "plan+access", tenant: "tenant-a", provider: "standalone", scopeType: "division", scopeId: "division-support" };
  assert.deepEqual(read(weeks[0]), { ...target, createdFrom: bounds.start, createdBefore: "2026-08-24" });
  assert.deepEqual(read(weeks.at(-1)), { ...target, createdFrom: "2026-09-14", createdBefore: bounds.end });
  assert.deepEqual(read(undefined, "negative"), { ...target, createdFrom: bounds.start, createdBefore: bounds.end, feedback: "negative" });
  assert.throws(() => read("2026-11-09"), RangeError);
});

test("share uses the supplied denominator and metadata stays optional", () => {
  assert.equal(topicShare(4, 5), 0.8);
  assert.equal(topicShare(2, 3), 0.667);
  assert.equal(topicShare(0, 0), 0);
  assert.deepEqual(parseTopicAnalytics(report, bounds), report);
  const updated = {
    ...report,
    unclassified_feedback: { positive: 3, negative: 2 },
    feedback_quality: { responses: 12, positive: 5, negative: 3 },
  };
  assert.deepEqual(parseTopicAnalytics(updated, bounds), updated);
});

test("invalid aggregates fail before any misleading chart or links can be built", () => {
  for (const invalid of [
    { ...report, weeks: weeks.slice(1) },
    { ...report, classified: [11, 0, 0, 1, 0] },
    { ...report, topics: [{ ...report.topics[0], counts: [4] }] },
    { ...report, topics: [report.topics[0], report.topics[0]] },
    { ...report, unclassified_feedback: { positive: -1, negative: 0 } },
    { ...report, feedback_quality: { responses: 2, positive: 2, negative: 1 } },
  ]) assert.throws(() => parseTopicAnalytics(invalid, bounds), /Invalid topic analytics/);
});

function bearer(claims: Record<string, unknown>) {
  return "Bearer e30." + Buffer.from(JSON.stringify({ sub: "test|analytics-admin", ...claims })).toString("base64url") + ".fixture";
}

function live(claims: Record<string, unknown>, options: {
  tenant?: { tenant: string; role: "admin" | "member" };
  response?: () => Response | Promise<Response>;
  headers?: () => Promise<Record<string, string>>;
  claimNamespace?: string;
} = {}) {
  const calls: { url: URL; request: RequestInit }[] = [];
  const client = fixtureSession({
    endpoint: "https://app.example.invalid/api/agentflow",
    extra_headers: { ...(options.tenant ? { "x-agentflow-tenant": options.tenant.tenant } : {}), "X-AgentFlow-Scope-Id": "ignore-this" },
    strategy: { headers: options.headers ?? (async () => ({ Authorization: bearer(claims) })), refresh: async () => assert.fail("Unexpected retry") },
  });
  const repository = createSdkTopicAnalyticsRepository({
    client, tenant: options.tenant, claimNamespace: options.claimNamespace, fetch: async (url, request) => {
      calls.push({ url: new URL(String(url)), request: request! });
      return options.response ? await options.response() : Response.json(report);
    },
  });
  return { repository, calls };
}

const kind = (expected: string) => (error: unknown) => error instanceof TopicAnalyticsError && error.kind === expected;
test("a tenant header comes from verified selection and never carries scoped headers", async () => {
  const { repository, calls } = live({ scope: "agentflow:admin" }, { tenant: { tenant: "tenant-a", role: "admin" } });
  const result = await repository.read(bounds, new AbortController().signal);
  assert.deepEqual(result, report);
  const [{ url, request }] = calls;
  assert.equal(url.href, "https://app.example.invalid/api/agentflow/api/v1/conversation-topics/analytics?start=2026-08-20&end=2026-09-17");
  assert.equal(new Headers(request.headers).get("x-agentflow-tenant"), "tenant-a");
  assert.equal(new Headers(request.headers).get("x-agentflow-scope-id"), null);
  assert.equal(request.redirect, "error");
  assert.equal(request.cache, "no-store");
});

test("a narrow grant, an unrelated permissions claim, or a selected member role cannot dispatch analytics", async () => {
  for (const host of [
    live({ scope: "agentflow:conversations:*" }),
    live({ scope: "*" }),
    live({ "https://unrelated.invalid/permissions": ["agentflow:admin"] }),
    live({ scope: "agentflow:*" }, { tenant: { tenant: "tenant-a", role: "member" } }),
    live({}, { tenant: { tenant: "tenant-a", role: "admin" } }),
  ]) {
    await assert.rejects(host.repository.read(bounds, new AbortController().signal), kind("denied"));
    assert.equal(host.calls.length, 0);
  }
});

test("a namespaced permissions claim grants analytics only under the configured namespace", async () => {
  const claims = { "https://tokens.example.com/permissions": ["agentflow:admin"] };
  const configured = live(claims, { claimNamespace: "https://tokens.example.com/" });
  assert.deepEqual(await configured.repository.read(bounds, new AbortController().signal), report);
  for (const claimNamespace of [undefined, "https://other.example.com/"]) {
    const other = live(claims, { claimNamespace });
    await assert.rejects(other.repository.read(bounds, new AbortController().signal), kind("denied"));
    assert.equal(other.calls.length, 0);
  }
});

test("a new read cannot use an earlier admin grant from the same host", async () => {
  let auth = bearer({ permissions: ["agentflow:admin"] });
  const { repository, calls } = live({}, { headers: async () => ({ Authorization: auth }) });
  await repository.read(bounds, new AbortController().signal);
  auth = bearer({ scope: "agentflow:conversations:*" });
  await assert.rejects(repository.read(bounds, new AbortController().signal), kind("denied"));
  assert.equal(calls.length, 1);
});

test("Core denial, expired sign-in and missing capability remain distinct", async () => {
  for (const [status, outcome] of [[401, "session"], [403, "denied"], [404, "unavailable"], [501, "unavailable"], [503, "error"]] as const) {
    const { repository, calls } = live({ scope: "agentflow:*" }, { response: () => new Response(null, { status }) });
    await assert.rejects(repository.read(bounds, new AbortController().signal), kind(outcome));
    assert.equal(calls.length, 1);
  }
});

test("a canceled read cannot use a bearer that resolves after cancellation", async () => {
  let release!: (headers: Record<string, string>) => void;
  const pending = new Promise<Record<string, string>>(resolve => { release = resolve; });
  const { repository, calls } = live({}, { headers: () => pending });
  const controller = new AbortController();
  const result = repository.read(bounds, controller.signal);
  controller.abort();
  release({ Authorization: bearer({ scope: "agentflow:admin" }) });
  await assert.rejects(result, { name: "AbortError" });
  assert.equal(calls.length, 0);
});
