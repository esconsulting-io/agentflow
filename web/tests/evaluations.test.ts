import { followReview } from "../src/lib/evaluations/follow-review.ts";
import { IncompleteStreamError } from "@es-agentflow/sdk";
import { chartProblem, snapshotChartValue } from "../node_modules/@es-agentflow/acorn-ui-elements/dist/internal/chart-data.js";
import assert from "node:assert/strict";
import test from "node:test";
import { evaluationPage } from "./fixtures/core-pages.ts";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createDemoEvaluationsRepository } from "../src/lib/evaluations/demo-repository.ts";
import { savedChatId, sdkChatApi } from "./fixtures/sdk-chat-api.ts";
import { artifactWire } from "./fixtures/sdk3-contract.ts";
import { createSdkEvaluationsRepository, EvaluationUnavailable, parseQuestionAnswers } from "../src/lib/evaluations/sdk-repository.ts";
import { createAnswerStore } from "../src/lib/evaluations/answer-store.ts";
import type { EvaluationsRepository, QuestionAnswers, Run } from "../src/lib/evaluations/contracts.ts";
import { canEditQuestionSet, evaluationHref, evaluationLocation, questionSetInput, reasoningChoice, reasoningDisplay, evaluationCandidateLabel, validInput } from "../src/lib/evaluations/state.ts";
import { highlightPaints, highlightPalette, otherPaint, paretoChart } from "../src/components/lab/evaluations/evaluation-scatter.ts";
import { formatUsd } from "../src/components/lab/evaluations/evaluation-format.ts";
import { candidateStats, defaultTarget, paretoFrontier, runProgress } from "../src/lib/evaluations/analysis.ts";
import type { Metric } from "../src/lib/evaluations/contracts.ts";

const input = { name: "Team policies", eval_environment: null, questions: [
  { scenario_id: "case-one", eval_environment: null, turns: [{ question: "  Where are the policies?  ", expected_answer: "In the handbook." }] },
] };
const saved = { ...input, id: "set-one", source: "user" as const, owner_user_id: "creator" };
const signal = new AbortController().signal;
const setup = {
  question_set_ids: [saved.id], agent_id: "available-agent",
  candidates: [{ model_id: "candidate", reasoning: { mode: "default" } }], max_cost_usd: "2.00",
};
const judge = { model_id: "judge", reasoning: { mode: "default" } };

function adapter(fetcher: typeof fetch, admin = false, expectedTenant?: string) {
  const client = fixtureSession({
    endpoint: "https://synthetic.invalid",
    strategy: { headers: async () => ({ Authorization: "Bearer synthetic-auth" }), refresh: async () => {} },
    extra_headers: { "x-agentflow-tenant": "verified-tenant", "X-AgentFlow-Scope-Id": "product-one" },
  });
  return createSdkEvaluationsRepository({ client, admin, expectedTenant, fetch: fetcher });
}
function settings(user = "creator", tenant = "verified-tenant") {
  return Response.json({ settings: {}, tenant_name: tenant, user_id: user });
}
function route(input: URL | Request | string) { return new URL(input instanceof Request ? input.url : input).pathname; }

test("an idle review stream recovers the saved result without launching another review", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const conversation = { id: savedChatId, title: "Review", agentId: "judge", agentName: "Judge", canSend: true };
  const saved = { conversation: { ...conversation, active: false }, entries: [] };
  const updates = followReview({
    async *followSaved(_id, signal) {
      yield { conversation: { ...conversation, active: true }, entries: [] };
      await new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason)));
    },
    async load(id) { assert.equal(id, savedChatId); return saved; },
  }, savedChatId, signal);
  assert.equal((await updates.next()).value?.conversation.active, true);
  const next = updates.next();
  t.mock.timers.tick(30_000);
  assert.deepEqual((await next).value, saved);
  assert.equal((await updates.next()).done, true);
});

test("an improvement review reopens only for the same user and run after a confirmed start", async t => {
  const storage = new Map<string, string>();
  const previous = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => storage.set(key, value),
  } });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, "localStorage", previous);
    else Reflect.deleteProperty(globalThis, "localStorage");
  });
  const id = "eval_0123456789abcdef01234567";
  const accepted = { type: "stream_accepted", call_id: "root", content: { conversation_id: "conv_review" } };
  const started = { type: "stream_run_started", call_id: "root", content: { conversation_id: "conv_review", conversation_run_id: "run_review" } };
  let frames = [accepted, started];
  const repository = adapter(async (input, init) => {
    if (route(input) === "/api/v1/settings") return settings();
    assert.equal(route(input), "/api/v1/agents/7c07bebd-a1d8-4b35-8a93-f6a930e854df/chat");
    const body = await new Request(input, init).json();
    assert.equal(body.origin_metadata.run_id, id);
    assert.ok(body.message.includes(id));
    assert.ok(!body.message.includes("holdout_set_id="));
    assert.equal(body.model, "judge");
    assert.ok(!body.message.includes("disabled-model"));
    return new Response(frames.map(frame => `data: ${JSON.stringify(frame)}\n\n`).join(""), {
      headers: { "Content-Type": "text/event-stream" },
    });
  }, true);
  const run = { ...answersRun(), id };
  repository.setup = async () => ({
    agents: [{ id: "7c07bebd-a1d8-4b35-8a93-f6a930e854df", name: "Improver", model: "disabled-model" }],
    models: [
      { id: "candidate", name: "Candidate", tools: false, judge: false, reasoning: [] },
      { id: "judge", name: "Judge", tools: true, judge: true, reasoning: [] },
    ],
  });
  frames = [accepted];
  await assert.rejects(repository.startImprovement!(run, signal), IncompleteStreamError);
  assert.equal(repository.reviewConversation!(id), null);
  frames = [accepted, started];
  assert.equal(await repository.startImprovement!(run, signal), "conv_review");
  const reopened = adapter(async () => settings(), true);
  await reopened.viewer(signal);
  assert.equal(reopened.reviewConversation!(id), "conv_review");
  assert.equal(reopened.reviewConversation!("another-run"), null);
  const colleague = adapter(async () => settings("another-reviewer"), true);
  await colleague.viewer(signal);
  assert.equal(colleague.reviewConversation!(id), null);
});

test("recorded evaluation conversations preserve visible tool activity and fence unrelated conversations and artifacts", async () => {
  const run = await createDemoEvaluationsRepository().run("demo-onboarding", signal);
  run.questions[0]!.candidate_attempts[0]!.judge_attempts[0]!.conversation_id = savedChatId;
  const wire = sdkChatApi();
  const root = { call_id: "judge-turn", root_call_id: "judge-turn" };
  const tool = { call_id: "handbook-search", parent_call_id: root.call_id, call_type: "tool", call_name: "Search handbook" };
  wire.messages.set(savedChatId, [
    { id: "judge-prompt", role: "user", content: "Verify the onboarding reference." },
    { id: "judge-response", role: "assistant", call_id: root.call_id, content: "The checklist is in the handbook.", unifiedEvents: [
      { ...root, type: "delta", seq: 1, content: "The checklist " },
      { ...tool, type: "start", seq: 2, content: { input: { query: "onboarding checklist" } } },
      { ...tool, type: "end", seq: 3, content: { result: "Employee handbook" } },
      { ...root, type: "delta", seq: 4, content: "Hidden system text", display_config: { show_in_timeline: false } },
      { ...root, type: "delta", seq: 5, content: "is in the handbook." },
    ] },
    { id: "structured-verdict", role: "assistant", content: { verdict: "pass", reason: "The handbook names the checklist." } },
  ]);
  const repository = adapter((request, init) => route(request).endsWith("/settings") ? Promise.resolve(settings()) : wire.fetcher(request, init));
  try {
    await assert.rejects(repository.conversation(run, "outside-evaluation", signal));
    assert.equal(wire.calls.length, 0);
    const { entries } = await repository.conversation(run, savedChatId, signal);
    assert.deepEqual(entries.map(entry => entry.kind), ["user", "assistant", "tool", "assistant"]);
    assert.deepEqual(entries[1]?.timeline, [
      { kind: "text", text: "The checklist " },
      { kind: "call", callId: tool.call_id },
      { kind: "text", text: "is in the handbook." },
    ]);
    assert.deepEqual(JSON.parse(entries[2]?.input ?? "null"), { query: "onboarding checklist" });
    assert.equal(entries[2]?.text, "Employee handbook");
    assert.deepEqual(JSON.parse(entries[3]?.text ?? "null"), { verdict: "pass", reason: "The handbook names the checklist." });
    await assert.rejects(repository.artifact(run, savedChatId, "unrelated-artifact", signal));
    assert.deepEqual(wire.calls.map(({ path, method }) => [path, method]), [
      [`/api/v1/conversations/${savedChatId}/timeline`, "GET"],
      [`/api/v1/conversations/${savedChatId}/artifacts`, "GET"],
    ]);
  } finally { repository.retire(); }
});

test("recorded conversation diagnostics are read on request for a tenant admin and fenced to the evaluation", async () => {
  const run = await createDemoEvaluationsRepository().run("demo-onboarding", signal);
  run.questions[0]!.candidate_attempts[0]!.judge_attempts[0]!.conversation_id = savedChatId;
  const wire = sdkChatApi();
  const owner = wire.conversations.get(savedChatId)!.owner_user_id;
  const diagnostics = { conversation_id: savedChatId, owner_user_id: owner, total_cost_usd: "0.015",
    message_count: 2, tool_call_count: 1, artifact_count: 0, duration_seconds: 4 };
  let returnedId = savedChatId;
  let infoReads = 0;
  const fetcher: typeof fetch = async (request, init) => {
    if (route(request).endsWith("/settings")) return settings();
    if (route(request) === `/api/v1/conversations/${savedChatId}/info`) {
      infoReads++;
      return Response.json({ ...diagnostics, conversation_id: returnedId });
    }
    return wire.fetcher(request, init);
  };
  const admin = adapter(fetcher, true);
  const member = adapter(fetcher);
  try {
    assert.equal((await admin.conversation(run, savedChatId, signal)).infoAccess?.ownerId, owner);
    assert.equal((await member.conversation(run, savedChatId, signal)).infoAccess, undefined);
    assert.equal(await member.conversationInfo!(run, savedChatId, signal), null);
    await assert.rejects(admin.conversationInfo!(run, "outside-evaluation", signal), /could not be verified/);
    assert.equal(infoReads, 0);
    assert.deepEqual(await admin.conversationInfo!(run, savedChatId, signal), diagnostics);
    returnedId = "another-conversation";
    await assert.rejects(admin.conversationInfo!(run, savedChatId, signal), /could not be verified/);
  } finally {
    admin.retire();
    member.retire();
  }
});

test("the Pareto chart colours frontier and extreme points, keys reasoning by shape, and marks the target", () => {
  const rate = (value: number): Metric => ({ status: "available", value, unit: "ratio" });
  const usd = (value: number): Metric => ({ status: "available", value, unit: "usd_per_candidate_execution" });
  const report = { run_id: "r", status: "completed" as const, questions: [], total_cost: usd(1), total_execution_time: usd(1),
    candidates: [["openrouter/openai/gpt-6-luna", 0.9, 0.05], ["openai/gpt-6-mini", 0.7, 0.01], ["google/gemini-3", 0.6, 0.02], ["x/slow", 0.5, 0.03]].map(([model_id, accuracy, cost], candidate_position) => ({
      model_id: model_id as string, candidate_position, planned_task_success: rate(accuracy as number), conditional_accuracy: rate(accuracy as number),
      scoring_coverage: rate(1), cost: usd(cost as number), latency: usd(1), tokens: usd(10) })) };
  const run = { id: "r", owner_user_id: "me", status: "completed" as const, created_at: "", updated_at: "", question_set_ids: [], max_cost_usd: null, judge, questions: [] };
  const interrupted = candidateStats(run, { ...report, candidates: report.candidates.map(candidate => ({
    ...candidate, planned_attempts: 5, scored_attempts: 1, conditional_accuracy: rate(1),
  })) });
  assert.deepEqual(paretoFrontier(interrupted, "cost"), [], "partial 100% results cannot win");
  const reasoning = [{ mode: "effort", effort: "low" }, null, { mode: "effort", effort: "high" }, { mode: "omitted" }];
  const stats = candidateStats(run, report).map((item, index) => ({ ...item, reasoning: reasoning[index] ?? null, partial: index === 2 }));
  const frontier = paretoFrontier(stats, "cost");
  const paints = highlightPaints(stats, "cost", true, frontier);
  const chart = paretoChart({ stats, axis: "cost", log: true, target: 80, frontier, selected: "0", label: String, paints, labels: true });
  assert.deepEqual(frontier, ["1", "0"]);
  assert.deepEqual([...paints.keys()], ["1", "0"], "the frontier already holds the most accurate and most expensive points");
  const marker = (id: string) => chart.value.data.find(row => row.id === id)?.styles?.accuracy?.marker;
  assert.equal(marker("2")?.color, otherPaint, "dominated points are drawn in the foreground colour");
  assert.notEqual(marker("0")?.color, marker("1")?.color);
  assert.deepEqual(["0", "1", "2", "3"].map(id => marker(id)?.shape), ["square", "circle", "sparkle", "circle"]);
  assert.ok(["0", "1", "2", "3"].every(id => marker(id)?.radius === 4 && marker(id)?.hoverRadius === 4));
  assert.deepEqual(["0", "1", "2", "3"].map(id => [marker(id)?.fillOpacity, marker(id)?.strokeOpacity]), [
    [0.9, 0.9], [0.5, 0.5], [0.5, 0.5], [0.5, 0.5],
  ]);
  assert.deepEqual(chart.reasoningLegend.map(item => item.label), ["No explicit effort", "Low reasoning", "High reasoning"]);
  assert.deepEqual(chart.modelLegend.find(group => group.label === "Google")?.models, [
    { id: "2", label: "2", marker: { paint: otherPaint, shape: "sparkle" } },
  ], "a dominated candidate is still listed with its chart marker");
  assert.equal(chart.value.series.find(series => series.id === "frontier")?.stroke, "solid");
  const defaultOnly = paretoChart({ stats: [stats[1]!, stats[3]!], axis: "cost", log: true,
    target: null, frontier: [], selected: null, label: String, paints: new Map() });
  assert.deepEqual(defaultOnly.reasoningLegend, [], "a neutral marker needs no reasoning key when all candidates use it");
  assert.ok(defaultOnly.value.data.every(row => row.styles?.accuracy?.marker?.fillOpacity === 0.9));
  const missingCost = { ...stats[1]!, id: "4", position: 4, costPerAttempt: null };
  const unplottedSelection = paretoChart({ stats: [stats[1]!, stats[3]!, missingCost], axis: "cost", log: true,
    target: null, frontier: [], selected: "0", label: String, paints: new Map() });
  assert.ok(unplottedSelection.value.data.every(row => row.styles?.accuracy?.marker?.fillOpacity === 0.9));
  assert.deepEqual(unplottedSelection.modelLegend.find(group => group.label === "OpenAI")?.models, [
    { id: "1", label: "1", marker: { paint: otherPaint, shape: "circle" } },
    { id: "4", label: "4", marker: null },
  ], "the provider column includes candidates with missing metrics");
  assert.deepEqual(chart.value.data.filter(row => row.id.startsWith("frontier")).map(row => row.x), [0.01, 0.05]);
  assert.deepEqual(chart.config.annotations?.[0], { kind: "y", y: 0.8, label: "Target 80%" });
  assert.deepEqual(chart.config.annotations?.slice(1).map(item => item.label), ["0", "1"], "labels name only the coloured points");
  assert.equal(chart.config.grid, "horizontal");
  assert.deepEqual(chart.config.axisTitles, { x: "Cost per attempt", y: "Judged accuracy" });
  assert.equal(highlightPalette.length, 12);
  assert.equal(defaultTarget(stats), 82, "mean 67.5% plus one standard deviation of 14.8%");
  assert.equal(formatUsd(0.0175), "$0.02");
  assert.equal(formatUsd(0.00186), "$0.0019");
  const snapshot = snapshotChartValue(chart.value);
  assert.equal(chartProblem(snapshot, "scatter", "none", chart.config.valueDomain), null, "AcornChart accepts the value");
  const inspected = snapshot?.data.find(row => row.id === "0");
  assert.equal(inspected?.inspectionLabel, "0");
  assert.deepEqual(inspected?.inspectionRows, [{ label: "Judged accuracy", value: "90%" }, { label: "Cost", value: "$0.05" }]);
  assert.deepEqual(snapshot?.data.find(row => row.id === "frontier-0")?.inspectionRows, inspected?.inspectionRows);
  assert.deepEqual(snapshot?.data.find(row => row.id === "2")?.inspectionRows?.at(-1), { label: "Scoring coverage", value: "Partial" });
  for (const edge of [[], stats.map(item => ({ ...item, accuracy: 1, interval: null }))]) {
    const empty = paretoChart({ stats: edge, axis: "cost", log: true, target: null, frontier: [], selected: null, label: String, paints: new Map() });
    const [low, high] = empty.config.valueDomain ?? [0, 1];
    assert.ok(low < high, "the value domain is never empty, with no points or every candidate at 100%");
  }
});

test("default and omitted reasoning never appear as a reasoning level", () => {
  assert.equal(reasoningDisplay("default"), "");
  assert.equal(reasoningDisplay("Omitted"), "");
  assert.equal(reasoningDisplay("medium"), "Medium");
  assert.equal(evaluationCandidateLabel("glm-5.3 · omitted"), "glm-5.3");
  assert.equal(evaluationCandidateLabel("gpt-6-luna · default · run 2"), "gpt-6-luna · run 2");
  assert.equal(reasoningDisplay("xhigh"), "Extra High");
  assert.equal(evaluationCandidateLabel("mistral-large · high", "High"), "mistral-large · High");
  assert.equal(evaluationCandidateLabel("gpt-5.4 · extra high · run 2", "Extra High"), "gpt-5.4 · Extra High · run 2");
  assert.equal(evaluationCandidateLabel("Defaulted model"), "Defaulted model");
});

test("evaluation links carry candidate-attempt identity and preserve unrelated query fields", () => {
  assert.equal(evaluationHref("run with spaces", "answer/one"), "/lab/evals?run=run+with+spaces&answer=answer%2Fone");
  const state = evaluationLocation("?run=run-one&answer=answer-one&candidate=0&candidate=2&keep=yes", "#review");
  assert.deepEqual([state.run, state.answer, state.tab, state.params.getAll("candidate"), state.params.get("keep"), state.hash],
    ["run-one", "answer-one", "results", ["0", "2"], "yes", "#review"]);
});
test("question sets preserve saved scenario and turn order while blocking duplicate IDs and exact non-owner writes", () => {
  const body = questionSetInput(input);
  assert.equal(body?.questions[0]?.turns[0]?.question, "Where are the policies?");
  assert.equal(body?.questions[0]?.scenario_id, "case-one");
  assert.equal(questionSetInput({ ...input, questions: [input.questions[0]!, input.questions[0]!] }), null);
  assert.equal(canEditQuestionSet(saved, { userId: "creator", admin: false }), true);
  assert.equal(canEditQuestionSet(saved, { userId: "somebody else", admin: false }), false);
  assert.equal(canEditQuestionSet(saved, { userId: "somebody else", admin: true }), true);
  assert.equal(canEditQuestionSet({ ...saved, source: "packaged" }, { userId: "creator", admin: true }), false);
});
test("a prompt edit can run against the same saved model, while labels alone cannot create a comparison", () => {
  const saved = { ...setup.candidates[0]!, label: "Saved" };
  const draft = { ...saved, label: "Draft" };
  assert.equal(validInput({ ...setup, candidates: [saved, draft] }), false);
  const overrides = { prompt_blocks: { unsaved: [{ name: "instructions", body: "Use the supplied facts.", message: "system" as const }] } };
  assert.equal(validInput({ ...setup, candidates: [saved, { ...draft, overrides }] }), true);
});
test("run setup refuses a zero cap and duplicate configuration, but allows distinct reasoning for the same model", () => {
  assert.equal(validInput(setup), true);
  assert.equal(reasoningChoice({ mode: "omitted" }), "default");
  assert.equal(validInput({ ...setup, max_cost_usd: "0.000" }), false);
  assert.equal(validInput({ ...setup, candidates: [...setup.candidates, { model_id: "candidate", reasoning: { mode: "default", effort: null } }] }), false);
  assert.equal(validInput({ ...setup, candidates: [...setup.candidates, { model_id: "candidate", reasoning: { mode: "effort", effort: "high" } }] }), true);
});
test("tenant lists retain the trusted tenant binding and never forward hierarchy headers", async () => {
  const calls: string[] = [];
  const repository = adapter(async (request, init) => {
    const path = route(request), headers = new Headers(init?.headers);
    calls.push(path);
    assert.equal(headers.get("Authorization"), "Bearer synthetic-auth");
    assert.equal(headers.get("x-agentflow-tenant"), "verified-tenant");
    assert.equal(headers.get("X-AgentFlow-Scope-Id"), null);
    if (path.endsWith("/settings")) return settings();
    return Response.json({ offset: 0, question_sets: [saved], has_more: false, next_cursor: null });
  });
  assert.equal((await repository.sets(null, signal)).rows[0]?.id, saved.id);
  assert.deepEqual(calls, ["/api/v1/settings", "/api/v1/evals/question-sets"]);
});
test("run and question-set lists page by Core's cursor and refuse one that does not advance", async () => {
  const run = (id: string) => ({ id, owner_user_id: "creator", status: "completed", created_at: "2026-11-19T15:30:00Z", updated_at: "2026-11-19T15:30:00Z",
    question_set_ids: [], max_cost_usd: null, first_question: id, question_count: 1, candidate_attempt_count: 0, completed_candidate_attempt_count: 0,
    judge: { model_id: "judge", reasoning: { mode: "default" } },
    total_cost: { value: null, status: "incomplete", unit: "usd_total" }, total_execution_time: { value: null, status: "incomplete", unit: "seconds" } });
  let stuck = false;
  const queries: Record<string, string>[] = [];
  const repository = adapter(async request => {
    const path = route(request);
    if (path.endsWith("/settings")) return settings();
    const url = new URL(request instanceof Request ? request.url : String(request));
    queries.push(Object.fromEntries(url.searchParams));
    url.searchParams.set("limit", "1");
    if (stuck) url.searchParams.delete("cursor");
    const { json, status } = path.endsWith("/runs") ? evaluationPage(url, "runs", [run("one"), run("two")])
      : evaluationPage(url, "question_sets", [saved, { ...saved, id: "second" }]);
    return Response.json(json, { status });
  });
  for (const [read, ids] of [[repository.runs, ["one", "two"]], [repository.sets, [saved.id, "second"]]] as const) {
    queries.length = 0;
    stuck = false;
    const first = await read(null, signal), last = await read(first.next, signal);
    assert.deepEqual([...first.rows, ...last.rows].map(row => row.id), ids);
    assert.equal(last.next, null);
    assert.deepEqual(queries, [{ limit: "50" }, { limit: "50", cursor: first.next }]);
    stuck = true;
    await assert.rejects(read(first.next, signal));
  }
});
test("the standalone adapter refuses a mismatched server tenant before loading an evaluation", async () => {
  const paths: string[] = [];
  const repository = adapter(async request => { paths.push(route(request)); return settings("creator", "other-tenant"); });
  await assert.rejects(repository.runs(null, signal), EvaluationUnavailable);
  assert.deepEqual(paths, ["/api/v1/settings"]);
});
test("saved evaluation file previews recheck membership and file identity before reading bytes", async () => {
  const run = await createDemoEvaluationsRepository().run("demo-onboarding", signal);
  const conversation = run.questions[0]!.candidate_attempts[0]!.conversation_id!;
  const content = { file_id: "guide-file", name: "guide.txt" };
  const artifact = artifactWire({ id: "saved-guide", artifact_type: "saved_file", conversation_id: conversation, content });
  let member = true;
  let fileId = "guide-file";
  let reads = 0;
  const repository = adapter(async request => {
    const path = route(request);
    if (path.endsWith("/settings")) return settings();
    if (path === `/api/v1/conversations/${conversation}/artifacts`) return Response.json(member ? [artifact] : []);
    if (path === "/api/v1/artifacts/saved-guide") return Response.json({ ...artifact, content: { ...content, file_id: fileId } });
    if (path === "/api/v1/attachments/guide-file/download") {
      assert.equal(new URL(String(request)).searchParams.get("artifact_id"), "saved-guide");
      reads++;
      return new Response("Start with the handbook.");
    }
    throw new Error(`Unexpected request ${path}`);
  });
  try {
    const preview = await repository.artifact(run, conversation, "saved-guide", signal);
    assert.equal(await (await preview.download!(undefined, signal)).text(), "Start with the handbook.");
    fileId = "replacement-file";
    await assert.rejects(preview.download!(undefined, signal), /saved file changed/i);
    member = false;
    await assert.rejects(preview.download!(undefined, signal), /does not belong/i);
    await assert.rejects(repository.artifact(run, conversation, "saved-guide", signal), /does not belong/i);
    assert.equal(reads, 1);
  } finally { repository.retire(); }
});
test("saved evaluation podcasts can read the recorded audio without write capabilities", async () => {
  const run = await createDemoEvaluationsRepository().run("demo-onboarding", signal);
  const conversation = run.questions[0]!.candidate_attempts[0]!.conversation_id!;
  const artifact = artifactWire({ id: "episode", artifact_type: "podcast_episode", conversation_id: conversation,
    content: { audio_file_id: "episode-audio", audio_filename: "episode.mp3" } });
  const repository = adapter(async (request, init) => {
    assert.equal(init?.method ?? "GET", "GET");
    const url = new URL(String(request));
    if (url.pathname.endsWith("/settings")) return settings();
    if (url.pathname === `/api/v1/conversations/${conversation}/artifacts`) return Response.json([artifact]);
    if (url.pathname === "/api/v1/artifacts/episode") return Response.json(artifact);
    if (url.pathname === "/api/v1/attachments/episode-audio/download" && url.searchParams.get("artifact_id") === "episode") {
      return new Response(new Uint8Array([1, 2, 3]));
    }
    throw new Error(`Unexpected request ${url.pathname}`);
  });
  try {
    const preview = await repository.artifact(run, conversation, "episode", signal);
    const audio = await preview.media!.resolveAsset!({ context: { id: "episode" }, asset: { id: "episode-audio", filename: "episode.mp3" }, signal });
    assert.equal(audio.type, "audio/mpeg");
    assert.deepEqual(new Uint8Array(await audio.arrayBuffer()), new Uint8Array([1, 2, 3]));
    assert.equal(preview.media?.notify, undefined);
    assert.equal(preview.media?.regeneratePodcast, undefined);
  } finally { repository.retire(); }
});
test("other-owner and packaged-set writes stop before mutation, even when a valid ID is supplied directly", async () => {
  for (const [owner, admin, source] of [["other-owner", false, "user"], [null, true, "packaged"]] as const) {
    const methods: string[] = [];
    const repository = adapter(async (request, init) => {
      methods.push(init?.method ?? "GET");
      return route(request).endsWith("/settings") ? settings() : Response.json({ ...saved, source, owner_user_id: owner });
    }, admin);
    await assert.rejects(repository.saveSet(saved.id, input, signal), /Only the creator or a tenant admin/);
    assert.deepEqual(methods, ["GET", "GET"]);
  }
});
test("preflight and launch retain the run name, saved settings and launch idempotency", async () => {
  const name = "Support escalation quality";
  const calls: { body: unknown; key: string | null }[] = [];
  const repository = adapter(async (request, init) => {
    if (route(request).endsWith("/settings")) return settings();
    calls.push({ body: JSON.parse(String(init?.body)), key: new Headers(init?.headers).get("Idempotency-Key") });
    if (route(request).endsWith("/preflight")) return Response.json({ budget_status: "available", candidate_slots: 1, judge_slots: 1, judge });
    const now = "2026-11-19T15:30:00Z";
    return Response.json({ id: "queued", name, created_at: now, updated_at: now, owner_user_id: "creator", question_set_ids: [saved.id], status: "queued", judge, questions: [] });
  });
  const explicitCandidate = { model_id: "candidate", reasoning: { mode: "effort", effort: "low" }, source_candidate_position: 1 };
  const body = { ...setup, name: ` ${name} `, judge, source_run_id: "saved-run", use_current_question_sets: false,
    candidates: [{ ...setup.candidates[0]!, source_candidate_position: 0 }, explicitCandidate] };
  const expected = {
    ...body,
    name,
    judge: { ...judge, reasoning: { mode: "omitted" } },
    candidates: [{ ...body.candidates[0], reasoning: { mode: "omitted" } }, explicitCandidate],
  };
  await repository.preflight(body, signal);
  const run = await repository.launch(body, "explicit-request-key", signal);
  assert.equal(run.id, "queued");
  assert.equal(run.name, name);
  assert.deepEqual(calls, [{ body: expected, key: null }, { body: expected, key: "explicit-request-key" }]);
});
test("retiring a workspace discards a late response even when transport completes after abort", async () => {
  let release!: (response: Response) => void, reached!: () => void;
  const entered = new Promise<void>(resolve => { reached = resolve; });
  const response = new Promise<Response>(resolve => { release = resolve; });
  const repository = adapter(async request => {
    if (route(request).endsWith("/settings")) return settings();
    reached();
    return response;
  });
  const pending = repository.sets(null, signal);
  const rejected = assert.rejects(pending, { name: "AbortError" });
  await entered;
  repository.retire();
  release(Response.json({ offset: 0, question_sets: [saved], has_more: false, next_cursor: null }));
  await rejected;
});

test("CSV round-trips quoted fields, while structured export preserves tool settings and refuses lossy CSV", async () => {
  const { importQuestions, exportQuestions, canExportCsv } = await import("../src/lib/evaluations/transfer.ts");
  const fromCsv = importQuestions('question,expected_answer\r\n"Where is ""Setup""?","Under Settings, then Setup."');
  assert.deepEqual(importQuestions(exportQuestions({ name: "Portable", eval_environment: null, questions: fromCsv }, "csv")), fromCsv);
  const structured = importQuestions(JSON.stringify([{ id: "handbook", turns: [
    { user_message: "Where is the guide?", reference_response: "In the handbook.", turn_id: "start", required_tool_calls: ["handbook_search"] },
  ], tool_mocks: [{ tool_id: "handbook", tool_name: "handbook_search", contract_hash: "fixture", response: { title: "Handbook" } }] }]));
  const set = { name: "Tool questions", questions: structured, eval_environment: "Support handbook" };
  const exported = importQuestions(exportQuestions(set, "json"))[0]!;
  assert.equal(exported.scenario_id, "handbook");
  assert.equal(exported.eval_environment, "Support handbook");
  assert.deepEqual(exported.turns[0]?.required_tool_calls, ["handbook_search"]);
  assert.deepEqual(exported.tool_mocks?.[0]?.response, { title: "Handbook" });
  assert.equal(canExportCsv(set), false);
  assert.throws(() => exportQuestions(set, "csv"), /Use JSON/);
});

function answersRun(omitted = true): Run {
  const attempt = (id: string, candidate_position: number, candidate_answer: string | null) => ({
    id, question_id: "question-1", agent_id: "agent", model_id: "candidate", reasoning: { mode: "default" },
    candidate_position, attempt_number: 1, conversation_id: null, candidate_answer, status: "completed",
    judge_attempts: [{ ...judge, id: `judge-${id}`, attempt_number: 1, conversation_id: null, status: "completed",
      verdict: { verdict: "pass" as const, reason: "Matches." }, turn_verdicts: null }],
  });
  return {
    id: "run-1", owner_user_id: "creator", status: "completed", created_at: "2026-12-01T00:00:00Z", updated_at: "2026-12-01T00:00:00Z",
    question_set_ids: ["set-one"], max_cost_usd: null, judge, answers_omitted: omitted,
    questions: [{ id: "question-1", position: 0, scenario_id: null, eval_environment: null,
      turns: [{ question: "Where?", expected_answer: "Here." }],
      candidate_attempts: [attempt("attempt-a", 0, omitted ? null : "Inline A"), attempt("attempt-b", 1, omitted ? null : "Inline B")] }],
  };
}
function answersBody(run: Run, ids = ["attempt-a", "attempt-b"]) {
  return {
    run_id: run.id, question_id: "question-1",
    attempts: ids.map((id, index) => ({ id, candidate_position: index, attempt_number: 1, status: "completed",
      candidate_answer: `Answer ${id}`, error: null, failed_turn: null,
      judge_attempts: [{ id: `judge-${id}`, attempt_number: 1, status: "completed", verdict: { verdict: "pass", reason: "Matches." },
        turn_verdicts: [{ turn: 1, verdict: "pass", reason: "Matches." }], error: null }] })),
  };
}

test("question answers must name the requested run and question", () => {
  const run = answersRun();
  assert.throws(() => parseQuestionAnswers({ ...answersBody(run), run_id: "run-2" }, run, "question-1"));
  assert.throws(() => parseQuestionAnswers({ ...answersBody(run), question_id: "question-2" }, run, "question-1"));
  assert.throws(() => parseQuestionAnswers(answersBody(run), run, "question-2"));
});
test("question answers accept good input and treat an attempt the run does not hold as stale", () => {
  const run = answersRun();
  const good = parseQuestionAnswers(answersBody(run), run, "question-1");
  assert.deepEqual(good.attempts.map(item => item.candidate_answer), ["Answer attempt-a", "Answer attempt-b"]);
  assert.equal(good.stale, undefined);
  const body = answersBody(run, ["attempt-a", "attempt-b"]);
  body.attempts.push({ ...body.attempts[1]!, id: "attempt-new", attempt_number: 2 });
  const stale = parseQuestionAnswers(body, run, "question-1");
  assert.deepEqual(stale.attempts.map(item => item.id), ["attempt-a", "attempt-b"]);
  assert.equal(stale.stale, true);
  const badVerdict = answersBody(run);
  badVerdict.attempts[0]!.judge_attempts[0]!.verdict = { verdict: "maybe", reason: "Unsure." };
  assert.throws(() => parseQuestionAnswers(badVerdict, run, "question-1"));
});
test("run reads ask the backend to omit answer text and answers load per question", async () => {
  const run = answersRun();
  const requests: URL[] = [];
  const repository = adapter(async request => {
    const url = new URL(request instanceof Request ? request.url : request);
    requests.push(url);
    if (url.pathname.endsWith("/settings")) return settings();
    if (url.pathname.endsWith("/answers")) return Response.json(answersBody(run));
    return Response.json(run);
  });
  await repository.run("run-1", signal);
  const runRead = requests.find(url => url.pathname === "/api/v1/evals/runs/run-1");
  assert.equal(runRead?.searchParams.get("answers"), "omit");
  const answers = await repository.answers(run, "question-1", signal);
  assert.equal(answers.attempts.length, 2);
  assert.ok(requests.some(url => url.pathname === "/api/v1/evals/runs/run-1/questions/question-1/answers"));
});

function storeRepository(answers: (run: Run, questionId: string) => Promise<QuestionAnswers>) {
  return { answers } as unknown as EvaluationsRepository;
}
const tick = () => new Promise(resolve => setTimeout(resolve, 0));

test("the answer store shares one request per question and refetches only when the question changes", async () => {
  let run = answersRun(), calls = 0;
  const store = createAnswerStore({ repository: storeRepository(async current => { calls++; return parseQuestionAnswers(answersBody(current), current, "question-1"); }), run });
  const first = store.get("question-1"), second = store.get("question-1");
  assert.equal(first.state, "loading");
  await tick();
  assert.equal(calls, 1);
  assert.equal(second.state, "ready");
  assert.equal(store.attempt("question-1", "attempt-a")?.candidate_answer, "Answer attempt-a");
  store.update({ ...run, updated_at: "2026-12-01T00:01:00Z" });
  store.get("question-1");
  await tick();
  assert.equal(calls, 1, "an unchanged question is not refetched");
  run = answersRun();
  run.questions[0]!.candidate_attempts[1]!.status = "running";
  store.update(run);
  assert.equal(store.get("question-1").stale || (calls as number) === 2, true);
  await tick();
  assert.equal(calls, 2);
  store.dispose();
});
test("the answer store reports errors with a retry that recovers", async () => {
  const run = answersRun();
  let fail = true;
  const store = createAnswerStore({ repository: storeRepository(async current => {
    if (fail) throw new Error("offline");
    return parseQuestionAnswers(answersBody(current), current, "question-1");
  }), run });
  const entry = store.get("question-1");
  await tick();
  assert.equal(entry.state, "error");
  fail = false;
  entry.retry();
  await tick();
  assert.equal(entry.state, "ready");
});
test("the answer store reads inline answers from a backend that does not omit them", () => {
  let called = false;
  const store = createAnswerStore({ repository: storeRepository(async () => { called = true; throw new Error("unused"); }), run: answersRun(false) });
  const entry = store.get("question-1");
  assert.equal(entry.state, "ready");
  assert.equal(store.attempt("question-1", "attempt-b")?.candidate_answer, "Inline B");
  assert.equal(called, false);
});
test("the answer store asks the owner to reload the run when answers name an unknown attempt", async () => {
  const run = answersRun();
  let reloads = 0;
  const store = createAnswerStore({ run, onStale: () => reloads++, repository: storeRepository(async current => {
    const body = answersBody(current);
    body.attempts.push({ ...body.attempts[1]!, id: "attempt-new", attempt_number: 2 });
    return parseQuestionAnswers(body, current, "question-1");
  }) });
  store.get("question-1");
  await tick();
  assert.equal(reloads, 1);
});

test("moving a held-out judge set preserves its split, source and verdict across JSON transfer", async () => {
  const { importQuestions, exportQuestions, canExportCsv } = await import("../src/lib/evaluations/transfer.ts");
  const turn = { question: "Blinded evidence", expected_answer: "fail", reviewed_turn_count: 2,
    reviewer_type: "ai" as const, review_split: "holdout" as const };
  const item = { scenario_id: "answer-1", eval_environment: null, tool_effects_mode: "isolated" as const, turns: [turn] };
  const set = { name: "Review", eval_environment: null, questions: [item] };
  const [restored] = importQuestions(exportQuestions(set, "json"));
  assert.deepEqual(restored?.turns, [turn]);
  assert.equal(restored?.scenario_id, item.scenario_id);
  assert.equal(restored?.tool_effects_mode, "isolated");
  assert.equal(canExportCsv(set), false);
  assert.throws(() => importQuestions(JSON.stringify([{ ...item, turns: [{ ...turn, review_split: undefined }] }])));
});

test("a retry replaces a scored attempt without adding another trial to the leaderboard or progress", async () => {
  const run = answersRun();
  const attempts = run.questions[0]!.candidate_attempts;
  const previous = attempts[0]!;
  attempts.push({ ...previous, id: "retry", attempt_number: 2 });
  const report = await createDemoEvaluationsRepository().report(run, signal);
  assert.equal(candidateStats(run, report)[0]!.judged, 1);
  assert.equal(runProgress(run).scored, 2);
});
