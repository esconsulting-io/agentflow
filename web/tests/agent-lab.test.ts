import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { filteredConversations, labPath, parseLabRoute, visibleExperiments } from "../src/lib/agent-lab.ts";
import { parseExperiments, parseLabConversations } from "../src/lib/demo-lab-repository.ts";

const experimentData = JSON.parse(await readFile(new URL("../public/demo/lab/experiments.json", import.meta.url), "utf8"));
const conversationData = JSON.parse(await readFile(new URL("../public/demo/lab/conversations.json", import.meta.url), "utf8"));

test("Agent Lab routes distinguish supported pages/record IDs and preserve unrelated context when editing a query", () => {
  for (const path of ["/lab/experiments-extra", "/lab/explorer/a/b", "/lab/experiments/%", "/lab/experiments/a%2Fb"]) assert.equal(parseLabRoute(path), null);
  const route = parseLabRoute("/lab/experiments/saved%20experiment", "?q=guide&sort=title&direction=asc&scopeId=scope-1")!;
  assert.equal(route.recordId, "saved experiment");
  const next = new URL(labPath(route, null, { q: null }), "http://localhost");
  assert.equal(next.pathname, "/lab/experiments");
  assert.equal(next.searchParams.get("scopeId"), "scope-1");
  assert.equal(next.searchParams.get("sort"), "title");
  assert.equal(next.searchParams.has("q"), false);
  assert.equal(parseLabRoute("/lab/explorer", "?feedback=unsupported&limit=-1")!.feedback, "all");
  assert.equal(parseLabRoute("/lab/explorer", "?limit=6")!.limit, 6);
  assert.equal(parseLabRoute("/lab/explorer", "?limit=8")!.limit, 8);
  assert.equal(parseLabRoute("/lab/explorer", "?limit=3.5")!.limit, 3);
});

test("experiment browsing searches candidate names and sorts dates without mutating the catalog", () => {
  const records = parseExperiments(experimentData), before = records.map(r => r.id);
  const route = parseLabRoute("/lab/experiments", "?q=+SUPPORT+GUIDE+&sort=title&direction=asc")!;
  assert.deepEqual(visibleExperiments(records, route).map(r => r.id), ["handoff", "onboarding", "refund-consistency"]);
  assert.deepEqual(visibleExperiments(records, { query: "no such record", sort: "updated", ascending: false }), []);
  assert.deepEqual(visibleExperiments(records, { query: "", sort: "updated", ascending: false }).map(r => r.id), before);
  assert.deepEqual(visibleExperiments(records, { query: "", sort: "updated", ascending: true }).map(r => r.id), [...before].reverse());
  const mixedOffsets = parseExperiments([
    { ...experimentData[0], updated: "2026-11-09T10:15:00-05:00" },
    { ...experimentData[1], updated: "2026-11-09T14:59:00Z" },
  ]);
  assert.deepEqual(visibleExperiments(mixedOffsets, { query: "", sort: "updated", ascending: false }).map(r => r.id), before.slice(0, 2));
  assert.deepEqual(records.map(r => r.id), before);
});

test("demo catalog parsing rejects ambiguous identities and malformed saved responses, while retaining a saved lane error", () => {
  assert.deepEqual(parseExperiments([]), []);
  assert.deepEqual(parseLabConversations([]), []);
  const record = experimentData[0];
  for (const id of [".", "..", "sample/parent", "\ud800"]) {
    assert.throws(() => parseExperiments([{ ...record, id }]), /Invalid Agent Lab identity/);
    assert.throws(() => parseLabConversations([{ ...conversationData[0], id }]), /Invalid Agent Lab identity/);
  }
  assert.equal(parseExperiments([{ ...record, id: "shared guide 📎" }])[0]!.id, "shared guide 📎");
  for (const data of [{ experiments: [] }, [record, record], [{ ...record, updated: "not a date" }], [{ ...record, candidates: ["Same", "Same"] }], [{ ...record, turns: [{ prompt: "Question", lanes: [{ name: "Unknown", content: "Answer", feedback: "None" }] }] }]]) assert.throws(() => parseExperiments(data));
  const parsed = parseExperiments(experimentData);
  assert.match(parsed.find(r => r.id === "handoff")!.turns[0]!.lanes[1]!.error!, /could not be completed/);
  parsed[0]!.candidates[0] = "Changed";
  parsed[0]!.turns[0]!.lanes[0]!.content = "Changed";
  assert.equal(parseExperiments(experimentData)[0]!.candidates[0], "Support guide");
  assert.notEqual(parseExperiments(experimentData)[0]!.turns[0]!.lanes[0]!.content, "Changed");
  assert.throws(() => parseLabConversations([{ ...conversationData[0], feedback: "unknown" }]));
  assert.throws(() => parseLabConversations([{ ...conversationData[0], feedback: ["Positive"] }]));
  assert.throws(() => parseExperiments([{ ...record, turns: [{ prompt: "Question", lanes: [{ name: record.candidates[0], content: "Answer", feedback: ["None"] }] }] }]));
});

test("Explorer combines owner and feedback filters and preserves the original conversation catalog", () => {
  const records = parseLabConversations(conversationData);
  assert.deepEqual(filteredConversations(records, { owner: "Maya Chen", feedback: "positive" }).map(r => r.id), ["workspace-invite"]);
  assert.deepEqual(filteredConversations(records, { owner: "Maya Chen", feedback: "negative" }), []);
  assert.equal(filteredConversations(records, { owner: "all", feedback: "none" }).length, 2);
  assert.equal(filteredConversations(records, { owner: "all", feedback: "all" }).length, 6);
  assert.equal(records.length, 6);
});
