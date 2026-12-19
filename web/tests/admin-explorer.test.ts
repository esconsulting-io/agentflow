import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { explorerOwnerId, explorerPath, explorerSeedPath, parseExplorerRoute } from "../src/lib/admin-explorer-route.ts";
import { ExplorerAccessError, ExplorerUnavailableError, explorerSourceScope, parseExplorerDetail, parseExplorerList } from "../src/lib/admin-explorer.ts";
import { createSdkAdminExplorer } from "../src/lib/sdk-admin-explorer.ts";

const root = "/lab/explorer";
const ids = ["afp:v1:human:YXV0aDA:aXNzdWVy:b3duZXI", "afp:v1:service:c2VydmljZQ:aXNzdWVy:b3RoZXI"];
const date = "2026-11-19T16:00:00Z";
const row = { creation_scope:{status:'unknown'},latest_run_status:null,owner_principal:null,id: "conv_1", title: "Private transcript", created_at: date, updated_at: date };
const timeline = { conversation: row, messages: [], markers: [] };

test("Explorer retains its UTC bounds and canonical multi-owner query while closing both supported detail routes", () => {
  const search = new URLSearchParams({ topicId: "billing", feedback: "negative", userId: ids.join(","), createdFrom: "2026-11-19", createdBefore: "2026-11-20", tenant: "tenant-a" });
  for (const path of [root + "/conv_1", root + "/c/conv_1"]) {
    const route = parseExplorerRoute(path, "?" + search)!;
    assert.equal(route.recordId, "conv_1");
    assert.equal(route.filterError, null);
    assert.deepEqual(route.filters.ownerIds, ids);
    assert.equal(explorerPath(route, null), root + "?" + search);
  }
  const route = parseExplorerRoute(root, "?" + search)!;
  const seeded = new URL(explorerSeedPath(route, { conversationId: "conv_1", assistantPartId: "out", userPartId: "in", agentId: "agent" }), "https://test.invalid");
  assert.equal(seeded.searchParams.get("source_chat_surface"), "explorer");
  assert.equal(seeded.searchParams.get("tenant"), "tenant-a");
});

test("Malformed linked filters are distinguished from an empty filter and path segments cannot escape the collection", () => {
  for (const query of [
    "createdFrom=2026-02-30", "createdFrom=2026-11-19&createdBefore=2026-11-19",
    "createdFrom=2026-11-20&createdBefore=2026-11-19", "topicId=a&topicId=b",
    "feedback=good", "userId=raw-auth0-subject",
  ]) assert.ok(parseExplorerRoute(root, "?" + query)?.filterError, query);
  for (const id of ["%2fother", "%5cother", "%252fother", "%2e%2e", "%00other"]) assert.equal(parseExplorerRoute(root + "/c/" + id), null);
  assert.equal(explorerOwnerId(ids[1]), true);
});

test("List paging rejects a reused cursor, mismatched offset and embedded foreign tenant", () => {
  const cursor = { conversations: [row], has_more: true, next_cursor: "two" };
  assert.deepEqual(parseExplorerList(cursor, "tenant-a", null).next, { cursor: "two" });
  assert.throws(() => parseExplorerList(cursor, "tenant-a", { cursor: "two" }), /cursor/);
  assert.throws(() => parseExplorerList(cursor, "tenant-a", { offset: 1 }), /cursor/);
  assert.throws(() => parseExplorerList({ ...cursor, conversations: [{ ...row, tenant_name: "tenant-b" }] }, "tenant-a", null), ExplorerUnavailableError);
  assert.throws(() => parseExplorerList({ conversations: [row], limit: 1, offset: 0, total: 2, has_more: true }, "tenant-a", { offset: 1 }), /offset/);
});

test("Detail rejects mismatched records, embedded foreign messages and foreign tenant metadata", () => {
  assert.throws(() => parseExplorerDetail(timeline, "conv_2", "tenant-a"), ExplorerUnavailableError);
  assert.throws(() => parseExplorerDetail({ ...timeline, conversation: { ...row, tenant_name: "tenant-b" } }, row.id, "tenant-a"), ExplorerUnavailableError);
  assert.throws(() => parseExplorerDetail({ ...timeline, messages: [{ role: "user", id: "m", conversation_id: "conv_2" }] }, row.id, "tenant-a"), ExplorerUnavailableError);
  assert.deepEqual(parseExplorerDetail(timeline, row.id, "tenant-a").row.scope, { status: "unknown" });
  assert.deepEqual(parseExplorerDetail({ ...timeline, conversation: { ...row, creation_scope: { status: "partition_only" } } }, row.id, "tenant-a").row.scope, { status: "partition_only" });
});

test("Conversation source uses recorded names and distinguishes the root from incomplete attribution", () => {
  const root = { provider: "standalone", scope_type: "tenant", scope_id: "tenant-a", display_name: "Workspace" };
  const product = { ...root, scope_type: "product", scope_id: "product-a", display_name: "Services" };
  const team = { ...root, scope_type: "team", scope_id: "team-a", display_name: "Support" };
  assert.equal(explorerSourceScope({ status: "recorded", version: 1, path: [root] }), "Tenant level");
  assert.equal(explorerSourceScope({ status: "recorded", version: 1, path: [root, product, team] }), "Services / Support");
  assert.equal(explorerSourceScope({ status: "recorded", version: 1, path: [product, { ...team, display_name: null }] }), "Services / Scope name unavailable");
  assert.equal(explorerSourceScope({ status: "partition_only" }), "Creation scope unknown");
});

test("Only saved assistant parts with an available user turn can seed an experiment", () => {
  const withParts = { ...timeline, messages: [
    { role: "user", id: "user-1", content: "My prompt" },
    { role: "assistant", id: "completed", content: "Saved", request_user_part_id: "user-1", feedback: "thumbs_down" },
    { role: "assistant", id: "assistant_placeholder", content: "WIP", request_user_part_id: "user-1", feedback_part_id: null },
    { role: "assistant", id: "failed", request_user_part_id: "user-1", metadata: { is_error: true } },
    { role: "assistant", id: "orphan", request_user_part_id: "user-2" },
  ] };
  const messages = parseExplorerDetail(withParts, row.id, "tenant-a").messages;
  assert.deepEqual(messages.map(message => [message.partId, message.requestPartId, message.feedback]), [
    [null, null, null], ["completed", "user-1", "negative"], [null, "user-1", null],
    [null, "user-1", null], ["orphan", null, null],
  ]);
});

test("The tenant adapter freezes auth, strips selected hierarchy and retires an in-flight read without publishing its value", async () => {
  const endpoint = "https://service.invalid";
  let requested!: () => void, deliver!: () => void;
  const sent = new Promise<void>(resolve => { requested = resolve; });
  const pending = new Promise<void>(resolve => { deliver = resolve; });
  const seen: Headers[] = [];
  const client = fixtureSession({
    endpoint, strategy: { headers: async () => ({ Authorization: "Bearer synthetic" }), refresh: async () => {} },
    extra_headers: { "x-agentflow-tenant": "tenant-a", "X-AgentFlow-Scope-Id": "different-scope" },
  });
  const fetcher: typeof fetch = async (input, init) => {
    const path = new URL(String(input)).pathname;
    seen.push(new Headers(init?.headers));
    if (path === "/api/v1/settings") return Response.json({ user_id: "user", tenant_name: "tenant-a" });
    if (path === "/api/v1/conversation-topics") return Response.json({ topics: [] });
    if (path === "/api/v1/agents") return Response.json([]);
    requested();
    await pending;
    return Response.json(timeline);
  };
  const repo = createSdkAdminExplorer({ client, verifiedTenantAdmin: true, fetch: fetcher });
  const signal = new AbortController().signal;
  await assert.rejects(repo.detail(row.id, signal), ExplorerAccessError);
  await repo.authorize(signal);
  const result = assert.rejects(repo.detail(row.id, signal));
  await sent;
  repo.retire?.();
  deliver();
  await result;
  assert.ok(seen.length >= 4);
  assert.ok(seen.every(headers => headers.get("x-agentflow-tenant") === "tenant-a" && !headers.has("X-AgentFlow-Scope-Id")));
});

test("Explorer names every agent from one Core agent list and still opens when that list fails", async () => {
  for (const status of [200, 503]) {
    const requests: string[] = [];
    const fetcher: typeof fetch = async input => {
      const url = new URL(String(input));
      requests.push(url.pathname + url.search);
      if (url.pathname === "/api/v1/settings") return Response.json({ user_id: "user", tenant_name: "tenant-a" });
      if (url.pathname === "/api/v1/conversation-topics") return Response.json({ topics: [] });
      if (url.pathname === "/api/v1/agents") return Response.json([
        { id: "agent-1", name: "support", display_name: "Support agent" },
        { id: "agent-2", name: "billing", display_name: "Billing agent" },
      ], { status });
      return Response.json({ detail: "Not Found" }, { status: 404 });
    };
    const client = fixtureSession({
      endpoint: "https://service.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic" }) },
      extra_headers: { "x-agentflow-tenant": "tenant-a" },
    });
    const repo = createSdkAdminExplorer({ client, verifiedTenantAdmin: true, fetch: fetcher });
    const { agentNames } = await repo.authorize(new AbortController().signal);
    assert.deepEqual([...agentNames], status === 200 ? [["agent-1", "Support agent"], ["agent-2", "Billing agent"]] : []);
    assert.deepEqual(requests.sort(), ["/api/v1/agents?include_unavailable=true", "/api/v1/conversation-topics", "/api/v1/settings"]);
  }
});
