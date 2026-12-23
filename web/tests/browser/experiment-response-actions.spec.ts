import { evaluationPage } from "../fixtures/core-pages";
import {labFulfill} from './lab-sdk3-wire';
import {sdk3LabWire} from '../fixtures/sdk3-contract.ts';
import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import { expect, test } from "@playwright/test";
import type { BrowserContext, Page } from "@playwright/test";
import {
  createUiReviewCapture, createUiReviewProbes,
} from "../../vendor/bugspray-ui-review/probes/bugspray-probes.mjs";
import { grantAccessToken } from "./auth0-fixture";
import { connect } from "./sdk-workspace-fixture";

const catalog = "/lab/experiments";
const stamp = "2026-11-20T17:00:00Z";
const agent = { id: "slot-1", agent_id: "alpha", kind: "agent", name: "Intake agent", display_name: "Intake agent",
  tool_count: 0, is_available: true };
const lane = { candidate_id: "slot-1", conversation_id: "lane-1" };
const response = (id: string) => ({ ...lane, message_id: id, status: "completed" });
const turns = [
  { id: "turn-1", prompt: "First prompt", created_at: stamp, lanes: [response("request-1")] },
  { id: "turn-2", prompt: "Second prompt", created_at: stamp, lanes: [response("request-2")] },
];
const handoffRunId = "original-eval";
const handoffAttemptId = "original-answer";
const handoffAnswer = "Use the saved intake checklist for new requests.";
const handoffModels = { model_id: "test-reviewer", reasoning: { mode: "default" } };
const handoffQuestionId = "intake-review-question";
const handoffMetric = { value: 1, status: "available", unit: "ratio" };
const handoffRun = {
  id: handoffRunId, owner_user_id: "fixture-user", status: "completed", created_at: stamp, updated_at: stamp,
  question_set_ids: [], max_cost_usd: null, judge: handoffModels,
  source_evaluation: { session_id: "evaluation-lab", run_id: "baseline-evaluation" },
  questions: [{
    id: handoffQuestionId, position: 0, scenario_id: null, eval_environment: null,
    turns: [{ question: "Where is the intake checklist?", expected_answer: "Find it in the workspace handbook." }],
    candidate_attempts: ["Checklist variant", "Intake agent"].map((label, position) => ({
      ...handoffModels, id: position === 1 ? handoffAttemptId : "comparison-answer-other", label,
      question_id: handoffQuestionId, agent_id: "alpha", candidate_position: position, attempt_number: 1,
      status: "completed", conversation_id: null,
      candidate_answer: position === 1 ? handoffAnswer : "Ask the support lead for the checklist.",
      judge_attempts: [{ ...handoffModels, id: `judge-${position}`, attempt_number: 1,
        status: "completed", conversation_id: null, verdict: { verdict: "pass", reason: "Provides an action." } }],
    })),
  }],
};
const handoffReport = {
  run_id: handoffRunId, status: "completed", questions: [{ question_id: handoffQuestionId }],
  candidates: [0, 1].map(candidate_position => ({
    candidate_position, model_id: handoffModels.model_id, planned_attempts: 1, scored_attempts: 1,
    planned_task_success: handoffMetric, conditional_accuracy: handoffMetric, scoring_coverage: handoffMetric,
    cost: { ...handoffMetric, unit: "usd_total" }, latency: { ...handoffMetric, unit: "seconds" },
    tokens: { ...handoffMetric, unit: "tokens" },
  })),
  total_cost: { ...handoffMetric, unit: "usd_total" }, total_execution_time: { ...handoffMetric, unit: "seconds" },
};
type Feedback = "thumbs_up" | "thumbs_down" | null;

async function fixture(page: Page, context: BrowserContext, options: {
  readOnly?: boolean; viewer?: boolean; missingValidator?: boolean; record?: string; query?: string; sharedSettings?: boolean; prepareVariant?: boolean;
  roundTrip?: boolean;
} = {}) {
  const calls: { method: string; path: string; body: unknown; key: string | undefined }[] = [];
  const record = options.record ?? "work";
  if (record === "evaluation-lab" || options.sharedSettings) grantAccessToken(context, { scope: "agentflow:admin" });
  const feedback = new Map<string, Feedback>();
  let promoted = false, lookupDenied = false, responseLost = false, validated = false, validationLost = false;
  let proposalStatus: "recommended" | "approved" | "rejected" | undefined;
  const variantReady = () => !options.prepareVariant || proposalStatus === "approved";
  const standard = { id: "work", title: "Response experiment", created_at: stamp, updated_at: stamp,
    candidates: [agent], lanes: [lane], messages: turns, read_only: Boolean(options.readOnly) };
  const legacy = () => ({
    id: "evaluation-lab", title: "Evaluation follow-up", created_at: stamp, updated_at: stamp,
    candidates: [{ ...agent, conversation_id: "lane-1" }, ...(variantReady()
      ? [{ ...agent, id: "slot-2", display_name: "Checklist variant", conversation_id: "lane-2" }] : [])],
    read_only: Boolean(options.readOnly),
    source_seed: { source_conversation_id: "original-conversation", source_assistant_part_id: "original-answer",
      source_user_part_id: "original-request", source_agent_id: "alpha" },
    evaluation_source: { run_id: "original-eval", attempt_id: "original-answer" },
    evaluation_runs: [
      { run_id: "prior-eval", status: "completed", scope: "attempt", candidate_ids: ["slot-1", "slot-2"] },
      ...(options.roundTrip ? [{ run_id: handoffRunId, status: "completed", scope: "attempt", candidate_ids: ["slot-2", "slot-1"] }] : []),
      ...(validated ? [{ run_id: "validated", status: "completed", scope: "question_set", candidate_ids: ["slot-2"] }] : []),
    ],
    messages: [{ id: "baseline-turn", prompt: "Evaluate the intake checklist", created_at: stamp, responses: [
      { candidate_id: "slot-1", message_id: "request-1", status: "completed", observed: true, content: "Original recorded answer." },
      ...(variantReady() ? [{ candidate_id: "slot-2", message_id: "request-3", status: "idle" }] : []),
    ] }],
    ...(proposalStatus ? { auto: { mode: "auto", attempt: { id: "proposal-attempt", status: "completed" },
      proposals: [{ proposal: { id: "variant-proposal", title: "Add a checklist", hypothesis: "Keep the answer actionable.",
        expected_tradeoffs: "A longer answer.", changes: [], effective_config: { runtime_overrides: {} } },
      status: proposalStatus, revision: 1, approved_candidate_id: variantReady() ? "slot-2" : null }] } } : {}),
  });
  const meta = (id: string) => ({ id, agent_id: "alpha", origin_type: "agent_lab", access_level: options.viewer ? "viewer" : "editor",
    creation_scope: { status: "unknown" } });
  const event = (type: string, id: string, root: string, label: string, ms: number, seq: number, content: unknown) => ({
    type, call_id: id, root_call_id: root, parent_call_id: id === root ? null : root,
    call_type: id === root ? "agent" : "tool", call_name: label,
    timestamp: new Date(Date.parse(stamp) + ms).toISOString(), seq, metadata: {}, content,
  });
  const timeline = () => [1, 2].flatMap(index => {
    const root = `root-${index}`, tool = `tool-${index}`, start = (index - 1) * 1000;
    return [
      { type: "message", id: `request-${index}`, role: "user", content: `Prompt ${index}`, seq: index * 2 - 1 },
      { type: "message", id: `assistant-${index}`, role: "assistant", content: `Saved response ${index}`, seq: index * 2,
        request_user_part_id: `request-${index}`, feedback_part_id: `part-${index}`, feedback_enabled: true,
        feedback: feedback.get(`part-${index}`) ?? null, metadata: { root_call_id: root, cost: "0.00123" },
        unifiedEvents: [
          event("start", root, root, "Intake agent", start, 1, null),
          event("start", tool, root, index === 1 ? "First lookup" : "Second lookup", start + 15, 2, { lookup: index }),
          event("end", tool, root, index === 1 ? "First lookup" : "Second lookup", start + 95, 3, { matches: index }),
          event("end", root, root, "Intake agent", start + 140, 4, null),
        ] },
    ];
  });
  await page.route("**/api/agentflow/api/v1/**", async route => {
    const request = route.request(), method = request.method(), url = new URL(request.url());
    const path = url.pathname.split("/api/v1")[1];
    const handled = path === "/settings" || /^\/(agent-lab|conversations|evals)(\/|$)/.test(path) ||
      path === "/agents/alpha/sub-agents";
    if (!handled) { await route.fallback(); return; }
    const body = request.postData() ? request.postDataJSON() : undefined;
    calls.push({ method, path, body, key: request.headers()["idempotency-key"] });
    const reply = (json: unknown, status = 200) => labFulfill(route,{ json:sdk3LabWire(json), status });
    if (path === "/settings") { await reply({ tenant_name: "fixture-tenant", user_id: options.sharedSettings ? null : "fixture-user", settings: {} }); return; }
    if (path === "/agent-lab/sessions") { await reply({ sessions: [record === "work" ? standard : legacy()], total: 1, limit: 25, offset: 0 }); return; }
    if (path === "/agent-lab/sessions/work") { await reply(standard); return; }
    if (path === "/agent-lab/sessions/evaluation-lab") { await reply(legacy()); return; }
    if (options.roundTrip) {
      if (path === `/evals/runs/${handoffRunId}`) { await reply(handoffRun); return; }
      if (path === `/evals/runs/${handoffRunId}/report`) { await reply(handoffReport); return; }
      if (path === "/evals/runs/baseline-evaluation") {
        await reply({ ...handoffRun, id: "baseline-evaluation", source_evaluation: null }); return;
      }
      if (path === "/evals/question-sets") { await route.fulfill(evaluationPage(url, "question_sets", [])); return; }
    }
    if (path === "/conversations/lane-1/timeline") { await reply({ conversation: meta("lane-1"), messages: timeline() }); return; }
    if (path === "/conversations/lane-1/trace") { await reply({ detail: "Debug permission required" }, 403); return; }
    if (/^\/conversations\/[^/]+$/.test(path)) { await reply(meta(path.split("/").at(-1)!)); return; }
    if (path === "/conversations/lane-1/parts/part-1/feedback" && method === "PATCH") {
      feedback.set("part-1", body.feedback);
      if (responseLost) { responseLost = false; await route.abort("connectionreset"); return; }
      await reply({ success: true, conversation_id: "lane-1", part_id: "part-1", feedback: body.feedback }); return;
    }
    if (path === "/agent-lab/sessions/work/messages/turn-1/responses/slot-1/promote" && method === "POST") {
      promoted = true;
      await reply({ agent_id: "promoted-1", name: body.name, description: body.description }, 201); return;
    }
    if (path === "/agent-lab/candidates") {
      if (lookupDenied) { await reply({ detail: "Unavailable" }, 503); return; }
      await reply({ candidates: [agent, ...(promoted ? [{ ...agent, id: "promoted-1", agent_id: "promoted-1", parent_agent_id: "alpha",
        kind: "sub_agent", name: "Checklist specialist", display_name: "Checklist specialist" }] : [])] }); return;
    }
    if (path === "/agent-lab/sessions/evaluation-lab/recommendations" && method === "POST") {
      proposalStatus = "recommended";
      await reply(legacy()); return;
    }
    if (path === "/agent-lab/sessions/evaluation-lab/recommendations/proposals/variant-proposal/approve" && method === "POST") {
      proposalStatus = "approved";
      await reply(legacy()); return;
    }
    if (path === "/agent-lab/sessions/evaluation-lab/recommendations/proposals/variant-proposal/reject" && method === "POST") {
      proposalStatus = "rejected";
      await reply(legacy()); return;
    }
    if (path === "/agent-lab/sessions/evaluation-lab/evaluations" && method === "POST") {
      if (options.missingValidator) { await reply({ detail: "Not Found" }, 404); return; }
      validated = true;
      if (validationLost) { validationLost = false; await route.abort("connectionreset"); return; }
      await reply({ id: "validated", status: "queued", source_evaluation: {
        run_id: "original-eval", attempt_id: "original-answer", session_id: "evaluation-lab",
        candidate_ids: body.candidate_ids, scope: body.scope,
      } }, 202); return;
    }
    await reply({ detail: "Not Found" }, 404);
  });
  await connect(context, page, options.query, undefined, `${catalog}/${record}`);
  return {
    calls,
    loseFeedback: () => { responseLost = true; },
    loseValidation: () => { validationLost = true; },
    denyCatalog: (deny: boolean) => { lookupDenied = deny; },
  };
}

function first(page: Page) { return page.getByRole("article", { name: "Saved turn 1", exact: true }); }

test("sdk/lab.feedback.set and lab.feedback.clear address the exact assistant part", async ({ page, context }) => {
  const { calls } = await fixture(page, context);
  const positive = first(page).getByRole("button", { name: "Positive feedback", exact: true });
  const negative = first(page).getByRole("button", { name: "Negative feedback", exact: true });
  await positive.click();
  await expect(positive).toHaveAttribute("aria-pressed", "true");
  await negative.click();
  await expect(negative).toHaveAttribute("aria-pressed", "true");
  await page.reload();
  await expect(negative).toHaveAttribute("aria-pressed", "true");
  await negative.click();
  await expect(negative).toHaveAttribute("aria-pressed", "false");
  expect(calls.filter(call => call.method === "PATCH").map(call => [call.path, call.body])).toEqual(
    ["thumbs_up", "thumbs_down", null].map(feedback => ["/conversations/lane-1/parts/part-1/feedback", { feedback }]));
});

test("sdk/lab.feedback.recover confirms a lost response without replay", async ({ page, context }) => {
  const { calls, loseFeedback } = await fixture(page, context);
  loseFeedback();
  const button = first(page).getByRole("button", { name: "Positive feedback", exact: true });
  await button.click();
  await expect(button).toHaveAttribute("aria-pressed", "true");
  expect(calls.filter(call => call.method === "PATCH")).toHaveLength(1);
});

test("sdk/lab.trace.open and lab.trace.inspect-step stay within a reused lane turn", async ({ page, context }) => {
  await fixture(page, context, { viewer: true });
  const trigger = first(page).getByRole("button", { name: "View execution trace", exact: true });
  await trigger.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Execution trace", exact: true });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "First lookup", exact: true }).click();
  await expect(dialog.getByText("80 ms", { exact: true }).last()).toBeVisible();
  await expect(dialog.getByText('"matches": 1', { exact: false })).toBeVisible();
  await expect(dialog.getByText("Second lookup", { exact: true })).toHaveCount(0);
  await dialog.getByRole("button", { name: "Load debug details", exact: true }).click();
  await expect(dialog.getByText("Debug details require additional access.")).toBeVisible();
  await expect(dialog.getByRole("button", { name: "First lookup", exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await expect(first(page).getByRole("button", { name: "Create agent from this run" })).toHaveCount(0);
  await expect(first(page).getByRole("button", { name: "Positive feedback" })).toHaveCount(0);
});

test("sdk/lab.agent.promote recovers by the accepted new agent ID", async ({ page, context }) => {
  const { calls, denyCatalog } = await fixture(page, context);
  await first(page).getByRole("button", { name: "Create agent from this run", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Create agent from this run", exact: true });
  await dialog.getByLabel("Agent name").fill("  Checklist specialist  ");
  await dialog.getByLabel("Description (optional)").fill(" Uses the tested checklist. ");
  denyCatalog(true);
  await dialog.getByRole("button", { name: "Create agent", exact: true }).click();
  const verify = dialog.getByRole("button", { name: "Check agent catalog", exact: true });
  await expect(verify).toBeVisible();
  denyCatalog(false);
  await verify.click();
  await expect(dialog.getByText("Checklist specialist is available in the agent catalog.")).toBeVisible();
  const posts = calls.filter(call => call.method === "POST");
  expect(posts.map(call => [call.path, call.body])).toEqual([
    ["/agent-lab/sessions/work/messages/turn-1/responses/slot-1/promote", { name: "Checklist specialist", description: "Uses the tested checklist." }],
  ]);
});

test("sdk/lab.experiments.evaluation.validation preserves source answer and saved run selection", async ({ page, context }) => {
  const { calls } = await fixture(page, context, { record: "evaluation-lab",
    query: "provider=standalone&scopeType=tenant&evaluation_run_id=prior-eval&candidate_position=1", sharedSettings: true });
  await expect(page.getByRole("link", { name: "View source evaluation", exact: true })).toHaveAttribute("href", "/lab/evals?run=original-eval&answer=original-answer");
  await expect(page.getByText("Evaluated configuration", { exact: true })).toBeVisible();
  await expect(page.getByText("Read only", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: "Shared prompt", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Validate configuration", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Validate configuration", exact: true });
  await dialog.getByLabel("Maximum cost (USD)").fill("1.25");
  const evidenceDir = process.env.AGENTFLOW_EXPERIMENTS_REVIEW_DIR;
  if (evidenceDir) {
    await page.setViewportSize({ width: 320, height: 568 });
    expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
    await page.screenshot({ path: join(evidenceDir, "experiments-response-validation-mobile.png"), animations: "disabled" });
  }
  await dialog.getByRole("button", { name: "Queue validation", exact: true }).click();
  await expect(page.locator('a[href="/lab/evals?run=validated"]')).toBeVisible();
  const submit = calls.find(call => call.method === "POST");
  expect(submit?.body).toEqual({ candidate_ids: ["slot-2"], scope: "question_set", max_cost_usd: "1.25" });
  expect(submit?.key).toBeTruthy();
});

test("an Experiment and its evaluation round-trip through the exact saved answer and candidate slot", async ({ page, context }) => {
  const { calls } = await fixture(page, context, { record: "evaluation-lab", sharedSettings: true, roundTrip: true });
  await page.getByRole("link", { name: "View source evaluation", exact: true }).click();
  await expect(page).toHaveURL(url => url.pathname === "/lab/evals" &&
    url.searchParams.get("run") === handoffRunId && url.searchParams.get("answer") === handoffAttemptId);
  const selected = page.locator("acorn-panel").filter({
    has: page.getByRole("heading", { name: "Where is the intake checklist?", exact: true }),
  });
  await expect(selected.getByText(handoffAnswer, { exact: true })).toBeVisible();
  const candidateEvidence = selected.getByRole("definition").filter({ hasText: "Intake agent" });
  const candidateChip = candidateEvidence.locator("acorn-model-chip");
  await expect(candidateChip).toHaveText("Intake agent");
  await expect(candidateChip).toHaveAttribute("model", handoffModels.model_id);
  await expect(candidateEvidence.getByText("Attempt 1", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Close answer", exact: true }).click();

  await page.getByRole("tab", { name: "Overview", exact: true }).click();
  await page.getByRole("table", { name: "Candidate comparison" }).getByRole("row", { name: /^Intake agent, rank/ }).press("Enter");
  const candidate = page.locator("acorn-panel").filter({ has: page.getByRole("heading", { name: "Intake agent", exact: true }) });
  await expect(candidate.getByRole("tab", { name: "Overview", exact: true })).toBeVisible();
  await candidate.getByRole("button", { name: "Close candidate details", exact: true }).click();

  const frontier = page.getByRole("region", { name: "Model performance", exact: true }).getByRole("figure");
  await frontier.press("Home");
  await frontier.press("ArrowRight");
  await frontier.press("Enter");
  await page.locator(".evaluation-candidate-panel").getByRole("button", { name: "Configuration actions", exact: true }).click();
  await page.getByRole("menuitem", { name: "Open configuration in Experiments", exact: true }).click();
  await expect(page).toHaveURL(url => url.pathname === "/lab/experiments/evaluation-lab" &&
    url.searchParams.get("evaluation_run_id") === handoffRunId && url.searchParams.get("candidate_position") === "1");
  const cards = page.getByRole("article", { name: "Saved turn 1", exact: true }).locator(".experiment-track");
  const target = cards.filter({ has: page.getByRole("heading", { name: "Intake agent", exact: true }) });
  await expect(target.getByText("Evaluated configuration", { exact: true })).toBeVisible();
  await expect(cards.filter({ hasText: "Checklist variant" }).getByText("Evaluated configuration", { exact: true })).toHaveCount(0);
  expect(calls.every(call => call.method === "GET")).toBe(true);
});


test("sdk/evaluation deployment without the validation route explains the unavailable action", async ({ page, context }) => {
  const { calls } = await fixture(page, context, { record: "evaluation-lab", missingValidator: true });
  await page.getByRole("button", { name: "Validate configuration", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Validate configuration", exact: true });
  await dialog.getByRole("button", { name: "Queue validation", exact: true }).click();
  await expect(dialog.getByText("Lab validation is unavailable in this deployment.", { exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(page.getByRole("button", { name: "Validate configuration", exact: true })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "View source evaluation", exact: true })).toBeVisible();
  expect(calls.filter(call => call.method === "POST")).toHaveLength(1);
});

test("sdk/evaluation validation rejects a zero budget and reuses the saved request after a lost response", async ({ page, context }) => {
  const { calls, loseValidation } = await fixture(page, context, { record: "evaluation-lab" });
  await page.getByRole("button", { name: "Validate configuration", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Validate configuration", exact: true });
  const cost = dialog.getByLabel("Maximum cost (USD)");
  const queue = dialog.getByRole("button", { name: "Queue validation", exact: true });
  await cost.fill("0");
  await queue.click();
  await expect(dialog.getByText("Choose an eligible variant and enter a positive cost cap.")).toBeVisible();
  expect(calls.filter(call => call.method === "POST")).toHaveLength(0);
  await cost.fill("2.50");
  await dialog.getByRole("radio", { name: "Original question", exact: true }).check();
  loseValidation();
  await queue.click();
  await expect(cost).toBeDisabled();
  await dialog.getByRole("button", { name: "Retry validation", exact: true }).click();
  await expect(page.locator('a[href="/lab/evals?run=validated"]')).toBeVisible();
  const posts = calls.filter(call => call.method === "POST");
  expect(posts).toHaveLength(2);
  expect(posts[0].key).toBeTruthy();
  expect(posts[0]).toEqual(posts[1]);
  expect(posts[1].body).toEqual({ candidate_ids: ["slot-2"], scope: "attempt", max_cost_usd: "2.50" });
});

test("sdk/a saved evaluation proposal can become the configuration submitted for validation", async ({ page, context }) => {
  const { calls } = await fixture(page, context, { record: "evaluation-lab", prepareVariant: true });
  await page.getByRole("textbox", { name: "Variant guidance (optional)", exact: true }).fill("Make the checklist actionable.");
  await page.getByRole("button", { name: "Generate variants", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Add a checklist", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Reject variant", exact: true }).click();
  await page.getByRole("button", { name: "Generate variants", exact: true }).click();
  await page.getByRole("button", { name: "Approve variant", exact: true }).click();
  await page.getByRole("button", { name: "Validate configuration", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Validate configuration", exact: true });
  await expect(dialog.getByRole("radio", { name: "Checklist variant", exact: true })).toBeChecked();
  await dialog.getByRole("button", { name: "Queue validation", exact: true }).click();
  await expect(page.locator('a[href="/lab/evals?run=validated"]')).toBeVisible();
  const posts = calls.filter(call => call.method === "POST");
  expect(posts.map(call => call.path)).toEqual([
    "/agent-lab/sessions/evaluation-lab/recommendations",
    "/agent-lab/sessions/evaluation-lab/recommendations/proposals/variant-proposal/reject",
    "/agent-lab/sessions/evaluation-lab/recommendations",
    "/agent-lab/sessions/evaluation-lab/recommendations/proposals/variant-proposal/approve",
    "/agent-lab/sessions/evaluation-lab/evaluations",
  ]);
  expect(posts[0].body).toEqual({ feedback: { text: "Make the checklist actionable." } });
});

test("Experiment response actions restore focus and fit a 320px viewport", async ({ page, context }, testInfo) => {
  const evidenceDir = process.env.AGENTFLOW_EXPERIMENTS_REVIEW_DIR;
  const artifact = (name: string) => evidenceDir ? join(evidenceDir, name) : testInfo.outputPath(name);
  await page.setViewportSize({ width: 320, height: 568 });
  const warnings: string[] = [];
  page.on("pageerror", error => warnings.push(error.message));
  page.on("console", event => {
    if (event.type() === "warning" && /acorn-|Vue warn/.test(event.text())) warnings.push(event.text());
  });
  await fixture(page, context);
  const capture = createUiReviewCapture(page, catalog, "Saved experiment trace and promotion dialogs with synthetic data");
  const probes = createUiReviewProbes(capture, 250);
  const launchers = page.locator('article[aria-label="Saved turn 1"] button');
  const traceTrigger = launchers.filter({ hasText: /^View execution trace$/ });
  const trace = page.getByRole("dialog", { name: "Execution trace", exact: true });
  await probes.run("dialog-restores-focus", { launcher: traceTrigger, dialog: trace, dismiss: "Escape" });
  await expect(traceTrigger).toBeFocused();
  await traceTrigger.press("Enter");
  await trace.getByRole("button", { name: "First lookup", exact: true }).click();
  await probes.run("no-horizontal-overflow", { workspace: trace, width: 320 });
  await capture.readText("surface-title", trace.getByRole("heading", { name: "Execution trace", exact: true }));
  await page.screenshot({ path: artifact("experiments-response-trace-mobile.png"), animations: "disabled" });
  await page.keyboard.press("Escape");
  const promoteTrigger = launchers.filter({ hasText: /^Create agent from this run$/ });
  const promote = page.getByRole("dialog", { name: "Create agent from this run", exact: true });
  await probes.run("dismiss-returns-focus", { launcher: promoteTrigger, dialog: promote, dismiss: "Escape" });
  await expect(promoteTrigger).toBeFocused();
  await promoteTrigger.press("Enter");
  await expect(promote.getByLabel("Agent name")).toBeVisible();
  await expect(promote.getByRole("button", { name: "Create agent", exact: true })).toBeInViewport();
  expect(await promote.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await capture.readText("action-label", promote.getByRole("button", { name: "Create agent", exact: true }));
  await page.screenshot({ path: artifact("experiments-response-promotion-mobile.png"), animations: "disabled" });
  const evidence = await capture.evidence();
  await writeFile(artifact("experiments-response-probes.json"), JSON.stringify(evidence, null, 2));
  expect(evidence.observations.map(item => item.before)).toEqual([true, false, false, false]);
  expect(evidence.observations.map(item => item.after)).toEqual([false, true, false, true]);
  expect(warnings).toEqual([]);
});

test("sdk/historical sessions keep the execution trace readable while response writes are hidden", async ({ page, context }) => {
  const { calls } = await fixture(page, context, { readOnly: true });
  await expect(page.locator("acorn-composer")).toHaveCount(0);
  await expect(first(page).getByRole("button", { name: "Positive feedback" })).toHaveCount(0);
  await expect(first(page).getByRole("button", { name: "Create agent from this run" })).toHaveCount(0);
  await first(page).getByRole("button", { name: "View execution trace", exact: true }).click();
  await expect(page.getByRole("button", { name: "First lookup", exact: true })).toBeVisible();
  expect(calls.filter(call => call.method === "PATCH" || call.method === "POST")).toHaveLength(0);
});
