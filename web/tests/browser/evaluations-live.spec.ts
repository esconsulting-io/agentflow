import { createUiReviewCapture, createUiReviewProbes } from "../../vendor/bugspray-ui-review/probes/bugspray-probes.mjs";
import { config } from "../fixtures/sdk/state";
import { savedChatId, sdkChatApi } from "../fixtures/sdk-chat-api";
import { connectLiveChat } from "./chat-live-fixture";
import { evalImproverId, reviewNextStep } from "../../src/lib/evaluations/contracts";
import { evaluationPage } from "../fixtures/core-pages";
import { addFirstManualQuestion, chooseSetAction, setActionTrigger, expectSetActionDisabled } from './evaluation-set-actions';
import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { grantScope, grantAccessToken } from "./auth0-fixture";
import { connect } from "./sdk-workspace-fixture";
import { productId } from "../fixtures/sdk-agents-api";
import { modelInfo } from "../fixtures/sdk/create";
import type { Attempt, CandidateReport, CaseInput, Measures, Metric, QuestionSet, Run, RunInput } from "../../src/lib/evaluations/contracts";
import { clickSettledClose } from './drawer-actions';

const path = "/lab/evals", endpoint = "/api/v1/evals";
const setPage = (page: Page, name: string) => page.getByRole("main", { name, exact: true });
const backToSets = (page: Page) => page.getByRole("navigation", { name: "Breadcrumb", exact: true }).getByRole("link", { name: "Question sets", exact: true });
const setActionsHost = (page: Page) => page.locator('acorn-main-work-area > [slot="surface-header"]').filter({ has: backToSets(page) });
const infoDrawer = (page: Page) => page.getByRole("dialog", { name: "Question set info", exact: true });
const setHeading = (page: Page, name: string) => page.getByRole("heading", { name, level: 1, exact: true });
async function renameSet(page: Page, name: string) {
  await chooseSetAction(setActionsHost(page), "Rename question set");
  const dialog = page.getByRole("dialog", { name: "Rename question set", exact: true });
  await dialog.getByRole("textbox", { name: "Name", exact: true }).fill(name);
  await dialog.getByRole("button", { name: "Apply name", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect(setHeading(page, name)).toBeVisible();
}
const creator: QuestionSet = { id: "creator", name: "My support questions", source: "user", owner_user_id: "support-member", eval_environment: null,
  questions: [{ scenario_id: null, eval_environment: null, turns: [{ question: "Where is the handbook?", expected_answer: "In the help center." }] }] };
const other: QuestionSet = { ...creator, id: "other", name: "Team policies", owner_user_id: "d38459b8-8e8b-43d6-a272-7839917ecc42" };
const builtin: QuestionSet = { ...creator, id: "builtin", name: "Reference questions", source: "packaged", owner_user_id: null };
const now = "2026-11-19T15:30:00Z";
const metric = { value: null, status: "incomplete", unit: "usd_total" };
const judge = { model_id: "fixture-judge", reasoning: { mode: "default" } };
const summary = { id: "run-one", owner_user_id: "a-colleague", status: "completed", created_at: now, updated_at: now,
  question_set_ids: ["other"], max_cost_usd: null, judge, first_question: "Shared support evaluation", question_count: 1,
  candidate_attempt_count: 0, completed_candidate_attempt_count: 0, total_cost: metric, total_execution_time: metric };
function setResponse(set: QuestionSet) {
  const ids = set.questions.flatMap(question => question.id ? [question.id] : []);
  return Response.json(ids.length === set.questions.length ? {
    ...set,
    question_item_ids: ids,
    questions: set.questions.map(({ id: _id, ...question }) => question),
  } : set);
}
function fixture() {
  return {
    unavailable: false, failNextRunRead: false, holdRun: null as Promise<void> | null, runReads: 0, runId: summary.id, holdoutIds: [] as string[], settingsTenant: "sdk-tenant",
    sets: new Map([creator, other, builtin].map(set => [set.id, structuredClone(set)])),
    agentConfiguration: null as Run["agent_configuration"],
    runStatus: "completed" as Run["status"],
    runAttempts: [] as Attempt[],
    runQuestion: creator.questions[0]!,
    reportUnavailable: false,
    runCost: metric as Metric,
    reportCandidates: [] as CandidateReport[],
    setPageSize: 50,
    requests: [] as { path: string; method: string; headers: Headers; body: Record<string, unknown> }[],
  };
}
async function open(context: BrowserContext, page: Page, options: { admin?: boolean; query?: string; wire?: ReturnType<typeof fixture> } = {}) {
  const wire = options.wire ?? fixture();
  grantScope(context, options.admin ? "agentflow:admin" : "openid profile");
  grantAccessToken(context, { scope: options.admin ? "agentflow:admin" : "openid" });
  await connect(context, page, options.query ?? "provider=standalone&scopeType=tenant", api => {
    const existing = api.fetcher;
    api.fetcher = async (input, init) => {
      const url = new URL(String(input)), route = url.pathname.slice(url.pathname.indexOf("/api/v1/"));
      if (route === "/api/v1/settings") return Response.json({ settings: {}, tenant_name: wire.settingsTenant, user_id: "support-member" });
      if (!route.startsWith(endpoint)) return existing(input, init);
      const method = init?.method ?? "GET", body = init?.body ? JSON.parse(String(init.body)) : {};
      wire.requests.push({ path: route, method, headers: new Headers(init?.headers), body });
      if (route === endpoint + "/runs") {
        if (wire.unavailable) return Response.json({ detail: "Not Found" }, { status: 404 });
        if (wire.failNextRunRead) { wire.failNextRunRead = false; return Response.json({}, { status: 503 }); }
        url.searchParams.set("limit", "1");
        const { json, status } = evaluationPage(url, "runs", [{ ...summary, id: wire.runId }, { ...summary, id: "run-two", first_question: "Earlier support evaluation" }]);
        return Response.json(json, { status });
      }
      if (method === "POST" && route === endpoint + "/runs/run-one/configurations/0/adopt") {
        const id = "1b89b8ba-fda3-4a11-8385-989fac4894e5";
        api.configs[id] = config(body.name);
        const created = { ...api.roots[0], id, name: body.name, display_name: body.name, role: "agent", can_be_chat_root: true };
        api.roots.push(created);
        return Response.json({ agent_id: id });
      }
      if (route === endpoint + "/runs/" + wire.runId) {
        const isHeldRead = ++wire.runReads === 1 && wire.holdRun;
        if (isHeldRead) await isHeldRead;
        return Response.json({ ...summary, id: wire.runId, holdout_set_ids: wire.holdoutIds, status: wire.runStatus, owner_user_id: isHeldRead ? "Retired reviewer" : "Current reviewer",
          agent_configuration: wire.agentConfiguration,
          questions: [{ ...wire.runQuestion, id: "question-one", position: 0, candidate_attempts: wire.runAttempts }] });
      }
      if (route === endpoint + "/runs/" + wire.runId + "/judge-reviews") return Response.json({ labels: [] });
      if (route === endpoint + "/runs/" + wire.runId + "/report") {
        if (wire.reportUnavailable) return Response.json({ detail: "Report unavailable" }, { status: 503 });
        return Response.json({ run_id: wire.runId, status: "completed", questions: [{ question_id: "question-one" }], candidates: wire.reportCandidates, total_cost: wire.runCost, total_execution_time: metric });
      }
      if (route === endpoint + "/question-sets") {
        url.searchParams.set("limit", String(wire.setPageSize));
        const { json, status } = evaluationPage(url, "question_sets", [...wire.sets.values()]);
        return Response.json(json, { status });
      }
      const parent = endpoint + "/question-sets/";
      if (route.startsWith(parent)) {
        const [id, resource, itemId] = route.slice(parent.length).split("/");
        const set = wire.sets.get(id!);
        if (!set) return Response.json({ detail: "Question set was not found" }, { status: 404 });
        if (resource === "questions" && itemId && method === "PUT") {
          if (set.source !== "user" || !options.admin && set.owner_user_id !== "support-member") return Response.json({ detail: "Forbidden" }, { status: 403 });
          if (body.expected_updated_at !== set.updated_at) return Response.json({ detail: "Question set changed" }, { status: 409 });
          const index = set.questions.findIndex(question => question.id === itemId);
          const question = { ...body.question as CaseInput, id: itemId };
          if (index === -1) set.questions.push(question);
          else set.questions[index] = question;
          set.updated_at = new Date(Date.parse(set.updated_at!) + 1000).toISOString();
          return setResponse(set);
        }
        if (method === "PUT") {
          if (set.source !== "user" || !options.admin && set.owner_user_id !== "support-member") return Response.json({ detail: "Forbidden" }, { status: 403 });
          Object.assign(set, body);
        }
        if (method === "DELETE") {
          if (set.source !== "user" || !options.admin && set.owner_user_id !== "support-member") return Response.json({ detail: "Forbidden" }, { status: 403 });
          wire.sets.delete(id!);
          return new Response(null, { status: 204 });
        }
        return setResponse(set);
      }
      return Response.json({ detail: "Not Found" }, { status: 404 });
    };
  }, path);
  return wire;
}

test("reserved reviews keep their purpose separate from the original evaluation title", async ({ page, context }) => {
  const wire = fixture();
  const set = wire.sets.get(creator.id)!;
  set.name = "Judge holdout · Parcel desk · Independent review";
  Object.assign(set.questions[0]!.turns[0]!, { reviewed_turn_count: 1, reviewer_type: "human", review_split: "holdout",
    expected_answer: "fail" });
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&tab=sets&set=creator" });
  const title = "Parcel desk (Independent review)";
  await expect(setHeading(page, title)).toBeVisible();
  await expect(setActionsHost(page)).toContainText(title);
  await expect(page.getByRole("paragraph").filter({ hasText: "Judge validation" })).toBeVisible();
  await backToSets(page).click();
  await expect(page.getByRole("link", { name: title, exact: true })).toBeVisible();
});

async function enableEvaluationSetup(page: Page) {
  await page.route("**/api/agentflow/api/v1/agent-lab/candidates", route => route.fulfill({ json: { candidates: [
    { id: "support", agent_id: "support", name: "Support", display_name: "Support", kind: "agent", tool_count: 0, is_available: true },
  ] } }));
  await page.route("**/api/agentflow/api/v1/models", route => route.fulfill({ json: [modelInfo("model-ready"), modelInfo("fixture-judge")] }));
}

test("run held-out questions reuses the saved setup with only the linked split", async ({ page, context }) => {
  const wire = fixture();
  wire.holdoutIds = [creator.id];
  wire.sets.get(creator.id)!.questions[0]!.turns[0]!.review_split = "holdout";
  wire.runAttempts = [{ candidate_position: 0, id: "answer-one", question_id: "question-one", model_id: "model-ready",
    agent_id: "support", reasoning: { mode: "default" }, attempt_number: 1, conversation_id: null,
    candidate_answer: "In the help center.", status: "completed", judge_attempts: [] }];
  await open(context, page, { wire, admin: true });
  await enableEvaluationSetup(page);
  await page.getByRole("link", { name: "Shared support evaluation", exact: true }).click();
  await page.getByRole("button", { name: "Run actions" }).click();
  await page.route("**/evals/runs/preflight", route => route.fulfill({ json: {
    budget_status: "available", judge, candidate_slots: 1, judge_slots: 1, max_cost_usd: null,
    shared_budget: { cap_usd: "10", remaining_usd: "10", settled_usd: "0", held_usd: "0" }, user_budget: null,
  } }));
  const preflight = page.waitForRequest("**/evals/runs/preflight");
  await page.getByRole("menuitem", { name: "Run held-out questions" }).click();
  const expected = (await preflight).postDataJSON();
  expect(expected).toMatchObject({
    source_run_id: summary.id, use_current_question_sets: true, question_set_ids: [creator.id],
    candidates: [{ model_id: "model-ready", source_candidate_position: 0, reasoning: { mode: "omitted" } }],
  });
  const launch = page.getByRole("button", { name: "Run evaluation", exact: true });
  await expect(launch).toBeEnabled();
  const probes = createUiReviewProbes(createUiReviewCapture(page, path, "Held-out replay"), 250);
  await probes.run("no-horizontal-overflow", { workspace: page.locator("html"), width: 390 });
  const request = page.waitForRequest(request => request.method() === "POST" && request.url().endsWith("/evals/runs"));
  await launch.click();
  expect((await request).postDataJSON()).toEqual(expected);
});

test("improvement skips the dataset picker even when reserved questions exist", async ({ page, context }) => {
  const wire = fixture();
  wire.runId = "eval_0123456789abcdef01234567";
  const set = wire.sets.get(creator.id)!;
  await open(context, page, { wire, admin: true });
  await enableEvaluationSetup(page);
  await page.route("**/agents/" + evalImproverId + "/chat", route => route.fulfill({
    contentType: "text/event-stream", body: ["stream_accepted", "stream_run_started"].map(type =>
      "data: " + JSON.stringify({ type, call_id: "root", content: { conversation_id: "conv_review", conversation_run_id: "run_review" } }) + "\n\n").join(""),
  }));
  await page.getByRole("link", { name: "Shared support evaluation", exact: true }).click();
  await page.getByRole("button", { name: "Run actions" }).click();
  set.questions[0]!.turns[0]!.review_split = "holdout";
  await page.getByRole("menuitem", { name: "Start improvement review" }).click();
  await expect(page.getByRole("link", { name: "Open review in chat" })).toHaveAttribute("href", /conversation=conv_review/);
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("held-out questions stay separate when saving a dataset", async ({ page, context }) => {
  const wire = await open(context, page);
  await page.getByRole("tab", { name: "Question sets", exact: true }).click();
  await page.getByRole("button", { name: "New question set" }).click();
  await page.getByRole("textbox", { name: "Name", exact: true }).fill("Delivery");
  await addFirstManualQuestion(page, "When?", "Monday");
  await page.getByRole("button", { name: "Add question", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Add question" });
  await dialog.getByRole("textbox", { name: "Question", exact: true }).fill("Where?");
  await dialog.getByRole("textbox", { name: "Expected answer" }).fill("Front desk");
  await dialog.getByRole("button", { name: "Add question" }).click();
  const reserve = page.getByRole("checkbox", { name: "Set aside 1 random question for independent testing" });
  await expect(reserve).not.toBeChecked();
  await reserve.check();
  const probes = createUiReviewProbes(createUiReviewCapture(page, path, "Optional test split"), 250);
  await probes.run("no-horizontal-overflow", { workspace: page.locator("html"), width: 390 });
  await page.route("**/evals/question-sets", async route => {
    if (route.request().method() !== "POST") return route.fallback();
    const body = route.request().postDataJSON();
    const questions: CaseInput[] = body.questions;
    const test = questions.filter(q => q.turns[0]?.review_split === "holdout");
    expect(test).toHaveLength(1);
    const saved = { ...creator, ...body, id: "delivery", holdout_set_id: "reserved", questions: questions.filter(q => !test.includes(q)) };
    wire.sets.set("delivery", saved);
    wire.sets.set("reserved", { ...creator, ...body, id: "reserved", questions: test });
    await route.fulfill({ status: 201, json: saved });
  });
  await page.getByRole("button", { name: "Save question set" }).click();
  await expect(setHeading(page, "Delivery")).toBeVisible();
  await expect(page.getByRole("link", { name: "View held-out questions" })).toHaveAttribute("href", /set=reserved/);
});

test("a scored candidate opens validation and creates a new agent ready to chat", async ({ page, context }) => {
  const wire = fixture();
  const score = { status: "available", value: 100 * 11 / 12, unit: "percent" };
  wire.agentConfiguration = { name: "Support configuration", source_run_id: "eval_0123456789abcdef01234567" };
  wire.reportCandidates = [{ candidate_position: 0, model_id: "openai/gpt-5.4", planned_attempts: 12, scored_attempts: 12,
    conditional_accuracy: score, planned_task_success: score, scoring_coverage: { ...score, value: 100 },
    cost: { unit: "usd", status: "available", value: 0.02 }, latency: metric, tokens: metric }];
  wire.runAttempts = [{ candidate_position: 0, id: "answer-one", question_id: "question-one", model_id: "openai/gpt-5.4",
    agent_id: "support-agent", reasoning: { mode: "default" }, attempt_number: 1, conversation_id: null,
    candidate_answer: "In the help center.", status: "completed", judge_attempts: [] }];
  await open(context, page, { wire, admin: true });
  await page.getByRole("link", { name: "Shared support evaluation", exact: true }).click();
  await page.getByRole("tab", { name: "Run details", exact: true }).click();
  await expect(page.getByRole("link", { name: "View original evaluation" })).toHaveAttribute("href", /run=eval_0123456789abcdef01234567/);
  await page.getByRole("tab", { name: "Overview", exact: true }).click();
  const quickView = page.getByRole("tabpanel", { name: "Overview" });
  const trigger = quickView.getByRole("button", { name: "Configuration actions", exact: true });
  const menu = page.getByRole("menu", { name: "Configuration actions", exact: true });
  await trigger.click();
  await expect(menu.getByRole("menuitem")).toHaveText([
    "Run this configuration again", "Validate configuration", "Create agent from configuration",
  ]);
  await menu.getByRole("menuitem", { name: "Validate configuration", exact: true }).click();
  const validation = page.getByRole("dialog", { name: "Validate configuration", exact: true });
  const start = validation.getByRole("button", { name: "Start validation" });
  const cap = validation.getByRole("textbox", { name: "Validation cost cap (USD)" });
  await cap.fill("1");
  await expect(start).toBeDisabled();
  const sets = validation.getByRole("combobox", { name: "Question sets" });
  await sets.click();
  await page.getByRole("option").first().click();
  await sets.press("Escape");
  await expect(start).toBeEnabled();
  await cap.fill("0");
  await expect(start).toBeDisabled();
  await validation.getByRole("button", { name: "Close dialog" }).click();
  await expect(trigger).toBeFocused();
  await trigger.click();
  await menu.getByRole("menuitem", { name: "Create agent from configuration", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "New agent", exact: true });
  await expect(dialog.getByRole("button", { name: "Create agent", exact: true })).toBeDisabled();
  await expect(dialog.getByRole("textbox", { name: "Name", exact: true })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(trigger).toBeFocused();
  expect(wire.requests.every(request => request.method === "GET")).toBe(true);
  await page.setViewportSize({ width: 390, height: 844 });
  await quickView.getByRole("button", { name: /GPT-5.4/ }).first().click();
  await page.locator("acorn-panel").getByRole("button", { name: "Configuration actions" }).click();
  await menu.getByRole("menuitem", { name: "Create agent from configuration" }).click();
  await dialog.getByRole("textbox", { name: "Name" }).fill("Returns desk");
  await expect(dialog.getByRole("checkbox")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Create agent", exact: true }).click();
  await expect(page.getByRole("button", { name: "Agent: Returns desk", exact: true })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Message" })).toBeEditable();
});

test("evaluation preflight requires reasoning and retries only the matching launch", async ({ page, context }, testInfo) => {
  await open(context, page);
  const setup = Promise.withResolvers<void>();
  await page.route("**/api/agentflow/api/v1/agent-lab/candidates", async route => {
    await setup.promise;
    await route.fulfill({ json: { candidates: [{ id: "support", agent_id: "support", name: "Support", display_name: "Support",
      kind: "agent", tool_count: 0, is_available: true }] } });
  });
  await page.route("**/api/agentflow/api/v1/models", route => route.fulfill({ json: [
    { ...modelInfo("reasoning-model", { name: "Reasoning model" }), supported_reasoning_efforts: ["low", "medium"] },
  ] }));
  const monthlyBudget = {
    budget_status: "available",
    budget_unavailable_reason: null,
    shared_budget: { cap_usd: "100.00", settled_usd: "25.00", held_usd: "2.50", remaining_usd: "72.50" },
    user_budget: { cap_usd: "25.00", settled_usd: "6.00", held_usd: "1.00", remaining_usd: "18.00" },
  };
  await page.route("**/api/agentflow/api/v1/evals/monthly-budget", route => route.fulfill({ json: monthlyBudget }));
  const preflights: (Omit<RunInput, "max_cost_usd"> & { max_cost_usd?: string | null })[] = [];
  const checkLimits = Promise.withResolvers<void>();
  await page.route("**/api/agentflow/api/v1/evals/runs/preflight", async route => {
    const body: (typeof preflights)[number] = route.request().postDataJSON();
    preflights.push(body);
    if (body.max_cost_usd === null) {
      await route.fulfill({ status: 422, json: { detail: "Omit max_cost_usd for an uncapped run." } });
      return;
    }
    if (body.candidates[0]?.reasoning.mode !== "effort") {
      await route.fulfill({ status: 422, json: { detail: "Choose an effort for the candidate." } });
      return;
    }
    await checkLimits.promise;
    await route.fulfill({ json: {
      ...monthlyBudget, candidate_slots: 1, judge_slots: 1, judge: body.judge ?? judge,
      shared_budget: { ...monthlyBudget.shared_budget, settled_usd: "26.25", remaining_usd: "71.25" },
      user_budget: { ...monthlyBudget.user_budget, settled_usd: "7.00", remaining_usd: "17.00" },
      max_cost_usd: body.max_cost_usd ?? null,
    } });
  });
  const finishLaunch = Promise.withResolvers<void>();
  const launches: (string | undefined)[] = [];
  await page.route("**/api/agentflow/api/v1/evals/runs", async route => {
    if (route.request().method() !== "POST") { await route.fallback(); return; }
    launches.push(route.request().headers()["idempotency-key"]);
    if (launches.length === 1) {
      await finishLaunch.promise;
      await route.abort("connectionreset");
      return;
    }
    await route.fulfill({ json: { ...summary, status: "queued", questions: [] } });
  });
  await page.getByRole("button", { name: "New evaluation", exact: true }).click();
  const wizard = page.getByRole("form", { name: "New evaluation", exact: true });
  const cap = wizard.getByRole("switch", { name: "Limit run cost", exact: true });
  const run = wizard.getByRole("button", { name: "Run evaluation", exact: true });
  const headroom = page.getByRole("complementary", { name: "Monthly budget remaining", exact: true });
  const setupStatus = wizard.getByRole("status").filter({ hasText: "Loading evaluation setup…" });
  try {
    await expect(setupStatus.locator("acorn-loading-indicator")).toBeVisible();
    await expect(wizard.getByRole("button", { name: "Cancel", exact: true })).toBeEnabled();
  } finally {
    setup.resolve();
  }
  await expect(setupStatus).toBeHidden();
  await expect(headroom.getByText("$72.50", { exact: true })).toBeVisible();
  await expect(headroom.getByText("$18.00", { exact: true })).toBeVisible();
  expect(preflights).toHaveLength(0);
  await cap.check();
  await wizard.getByRole("textbox", { name: "Maximum cost (USD)", exact: true }).fill("10");
  await wizard.getByRole("combobox", { name: "Question sets", exact: true }).click();
  await page.getByRole("option", { name: other.name, exact: true }).click();
  await wizard.getByRole("combobox", { name: "Question sets", exact: true }).press("Escape");
  await expect(run).toBeDisabled();
  const agent = wizard.getByRole("combobox", { name: "Agent under test", exact: true });
  await expect(agent).toHaveText("Choose an agent");
  await agent.click();
  await page.getByRole("option", { name: "Support", exact: true }).click();
  await wizard.getByRole("button", { name: "Edit Model not selected", exact: true }).press("Enter");
  const editor = wizard.getByRole("region", { name: "Edit Model not selected", exact: true });
  const model = editor.getByRole("button", { name: /^Model/ });
  await expect(model).toHaveAccessibleName(/^Model.*Choose model/);
  await model.click();
  await page.getByRole("menuitem", { name: /^Model:/ }).click();
  await page.getByRole("menuitemradio", { name: "Reasoning model", exact: true }).click();
  await expect(model).toHaveAccessibleName(/Reasoning model.*Choose reasoning/);
  const apply = editor.getByRole("button", { name: "Apply candidate", exact: true });
  await expect(apply).toBeDisabled();
  await model.click();
  await page.getByRole("menuitem", { name: "Effort: Choose", exact: true }).click();
  await expect(page.getByRole("menuitemradio", { name: "Low", exact: true })).toBeVisible();
  await expect(page.getByRole("menuitemradio", { name: /^Model default$/i })).toHaveCount(0);
  expect(preflights).toHaveLength(0);
  await page.getByRole("menuitemradio", { name: "Low", exact: true }).click();
  await expect(model).toHaveAccessibleName(/Reasoning model.*Low/);
  await expect(apply).toBeEnabled();
  await apply.click();
  const limitsStatus = wizard.getByRole("button", { name: "Checking limits…", exact: true });
  try {
    await expect(limitsStatus).toHaveAttribute("aria-busy", "true");
    await expect(limitsStatus).toBeDisabled();
  } finally {
    checkLimits.resolve();
  }
  await expect(limitsStatus).toBeHidden();
  await expect(wizard.getByText(/Configured judge unavailable/)).toBeVisible();
  await expect(run).toBeDisabled();
  const judgePicker = wizard.getByRole("region", { name: "Judge settings" }).getByRole("button", { name: /^Model and reasoning/ });
  await judgePicker.click();
  await page.getByRole("menuitem", { name: /^Model:/ }).click();
  await page.getByRole("menuitemradio", { name: "Reasoning model" }).click();
  await judgePicker.click();
  await page.getByRole("menuitem", { name: /^Effort:/ }).click();
  await page.getByRole("menuitemradio", { name: "Low", exact: true }).click();
  try {
    await expect(run).toBeEnabled({ timeout: 5000 });
  } catch (error) {
    await page.screenshot({ path: testInfo.outputPath("explicit-reasoning-preflight.png") });
    throw error;
  }
  await expect(headroom.getByRole("term")).toHaveText(["Shared remaining", "Personal remaining"]);
  await expect(headroom.getByText("$71.25", { exact: true })).toBeVisible();
  await expect(headroom.getByText("$17.00", { exact: true })).toBeVisible();
  expect(preflights.at(-1)).toHaveProperty("max_cost_usd", "10");
  expect(preflights.at(-1)?.candidates[0]?.reasoning).toEqual({ mode: "effort", effort: "low" });

  await cap.uncheck();
  await expect(run).toBeEnabled();
  expect(preflights.at(-1)).not.toHaveProperty("max_cost_usd");
  const launched = page.waitForRequest(request => request.method() === "POST" && request.url().endsWith(`${endpoint}/runs`));
  await run.click();
  try {
    expect((await launched).postDataJSON()).toEqual(preflights.at(-1));
    await expect(run).toHaveAttribute("aria-busy", "true");
    await expect(run).toBeFocused();
    await expect(wizard.getByText("Starting evaluation…", { exact: true })).toBeHidden();
    await run.press("Enter");
  } finally {
    finishLaunch.resolve();
  }
  const retryLaunch = wizard.getByRole("button", { name: "Retry launch", exact: true });
  const unconfirmed = wizard.getByText(/Couldn’t confirm the launch/);
  await expect(unconfirmed).toBeVisible();
  await expect(retryLaunch).toBeEnabled();
  await expect(retryLaunch).toHaveAccessibleDescription("Couldn’t confirm the launch of this evaluation.");
  expect(launches).toHaveLength(1);

  await cap.check();
  await expect(unconfirmed).toBeHidden();
  await expect(run).toBeEnabled();
  await cap.uncheck();
  await expect(unconfirmed).toBeVisible();
  await expect(retryLaunch).toBeEnabled();
  await retryLaunch.click();
  await expect(page).toHaveURL(/run=run-one/);
  expect(launches).toHaveLength(2);
  expect(launches[0]).toBeTruthy();
  expect(launches[1]).toBe(launches[0]);
});

test("the evaluation question-set picker retries a failed page and searches the full catalog", async ({ page, context }) => {
  const wire = fixture();
  wire.setPageSize = 1;
  await open(context, page, { wire });
  await page.route("**/api/agentflow/api/v1/agent-lab/candidates", route => route.fulfill({ json: {
    candidates: [{ id: "support", agent_id: "support", name: "Support", display_name: "Support",
      kind: "agent", tool_count: 0, is_available: true }],
  } }));
  const cursors: (string | null)[] = [];
  await page.route("**/api/agentflow/api/v1/evals/question-sets?**", async route => {
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    cursors.push(cursor);
    if (cursor === "after-1" && cursors.filter(value => value === "after-1").length === 1) {
      await route.fulfill({ status: 503, json: {} });
    } else await route.fallback();
  });
  await page.getByRole("button", { name: "New evaluation", exact: true }).click();
  await expect(page.getByText("Couldn’t load question sets.", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Retry question sets", exact: true }).click();
  await page.getByRole("combobox", { name: "Question sets", exact: true }).fill("reference");
  await page.getByRole("option", { name: builtin.name, exact: true }).click();
  await expect(page.getByRole("button", { name: `Remove ${builtin.name}`, exact: true })).toBeVisible();
  expect(cursors).toEqual([null, "after-1", null, "after-1", "after-2"]);
});

test("candidate details retain the selection and the matrix shows the recovered attempt", async ({ page, context }, info) => {
  const wire = fixture();
  const agentId = "a0b4e680-c12e-4da9-a4f6-4d41c78390f3";
  const missingAgentId = "793ce814-a70c-4b4a-b7a9-364db2662159";
  const score = { status: "available", value: 1, unit: "ratio" };
  wire.runAttempts = [agentId, missingAgentId].map((agent_id, candidate_position) => ({
    id: `answer-${candidate_position}`, question_id: "question-one", agent_id, model_id: null,
    reasoning: { mode: "default" }, candidate_position, attempt_number: 1, conversation_id: null,
    label: `Candidate ${candidate_position + 1}`, candidate_answer: "In the help center.", status: "completed", judge_attempts: [],
  }));
  wire.reportCandidates = wire.runAttempts.map(({ candidate_position }) => ({
    candidate_position, model_id: null, conditional_accuracy: score, planned_task_success: score,
    scoring_coverage: score, cost: metric, latency: metric, tokens: { status: "available", value: 150, unit: "count" },
  }));
  const recovered = wire.runAttempts[0]!;
  wire.runAttempts.push({ ...recovered, id: "first-error", status: "failed", candidate_answer: null });
  recovered.attempt_number = 2;
  recovered.metrics = {
    cost: metric, execution_time: metric,
    tokens: { status: "available", total: 150, input: 120, output: 30, cached: 80, reasoning: 10 },
  };
  await page.route("**/api/agentflow/api/v1/agent-lab/candidates", route => route.fulfill({ json: { candidates: [{
    id: "retired-catalog-entry", agent_id: agentId, kind: "agent",
    name: "SupportAgent", display_name: "Support assistant", tool_count: 0, is_available: false,
  }] } }));
  await page.setViewportSize({ width: 1440, height: 900 });
  await open(context, page, { wire });
  await page.getByRole("link", { name: "Shared support evaluation", exact: true }).click();
  const leaderboard = page.getByRole("table", { name: "Candidate comparison" });
  await expect(page.getByRole("button", { name: /Candidate 1, question 1: not judged .*attempt 2/i })).toHaveCount(1);
  await leaderboard.getByRole("button", { name: "Candidate 1", exact: true }).click();
  const firstPanel = page.locator('acorn-panel[label="Candidate 1"]');
  const information = firstPanel.locator('acorn-information-list[layout="stacked"] > dl[aria-label="Candidate overview"]');
  await expect(information.locator("div").filter({ hasText: "Tokens per attempt" }).locator("dd")).toHaveText("150");
  await expect(information.getByText(/Cached 80/)).toBeVisible();
  const agent = information.locator("div").filter({ hasText: "Agent" });
  await expect(agent.locator("dd")).toHaveText("Support assistant");
  await expect(information.getByText("Task success", { exact: true })).toBeVisible();
  const stacked = await agent.evaluate(row => {
    const label = row.querySelector("dt")!.getBoundingClientRect();
    const value = row.querySelector("dd")!.getBoundingClientRect();
    return value.top >= label.bottom && Math.abs(value.left - label.left) < 1;
  });
  expect(stacked).toBe(true);
  await firstPanel.screenshot({ path: info.outputPath("stacked-candidate-overview.png"), animations: "disabled" });
  await firstPanel.getByRole("button", { name: "Close candidate details" }).click();
  await leaderboard.getByRole("button", { name: "Candidate 2", exact: true }).click();
  const secondPanel = page.locator('acorn-panel[label="Candidate 2"]');
  await expect(secondPanel.locator('dl[aria-label="Candidate overview"] dd').first()).toHaveText("Name unavailable");
  await expect(secondPanel.getByText("Task success", { exact: true })).toBeVisible();
  await secondPanel.getByRole("button", { name: "Close candidate details" }).click();
  await expect(leaderboard.getByRole("row", { selected: true })).toContainText("Candidate 2");
});

test("editing incomplete packaged questions preserves their hidden environment", async ({ page, context }, info) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const wire = fixture();
  const question = "Read the wiki page projects/launch.md and briefly summarize the launch checklist.";
  const answer = "The launch checklist is to finalize release notes, run an accessibility smoke test, and publish the customer announcement.";
  Object.assign(wire.sets.get(builtin.id)!, {
    incomplete_questions: [{ scenario_id: "greeting", eval_environment: null, turns: [{ question: "Say hello", expected_answer: "" }] }],
    excluded_scenario_count: 1, eval_environment: "Support wiki", mocked_tools: ["load_wiki"], live_tools: null,
    questions: [{ scenario_id: null, eval_environment: null, turns: [{ question, expected_answer: answer }] }],
  });
  Object.assign(wire.sets.get(creator.id)!, {
    eval_environment: "Support wiki", mocked_tools: ["load_wiki"], live_tools: ["search_tickets"],
  });
  await open(context, page, { wire });
  await page.getByRole("tab", { name: "Question sets", exact: true }).click();
  await page.getByRole("link", { name: builtin.name, exact: true }).click();
  const questions = page.getByRole("region", { name: "Questions", exact: true });
  const coverage = questions.locator('acorn-inline-alert[tone="warning"]');
  await expect(questions.getByRole("row").filter({ hasText: "Say hello" })).toContainText("—");
  const heading = setPage(page, builtin.name).getByRole("heading", { name: builtin.name, level: 1 });
  const table = questions.getByRole("table", { name: "Question turns" });
  const rowQuestion = table.getByRole("button", { name: question, exact: true });
  const drawer = page.getByRole("dialog", { name: "Question 1", exact: true });
  for (const width of [1440, 390, 360]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(heading).toBeInViewport({ ratio: 1 });
    if (width <= 390) {
      await expect(table.getByRole("columnheader", { name: "Question and expected answer" })).toBeVisible();
      await expect(table.getByRole("columnheader", { name: "Forbidden tools", exact: true })).toBeHidden();
    } else {
      await expect(table.getByRole("columnheader", { name: "Expected answer" })).toBeInViewport({ ratio: 0.99 });
      await expect(table.getByRole("columnheader", { name: "Forbidden tools", exact: true })).toBeInViewport({ ratio: 1 });
    }
    await expect(rowQuestion).toBeInViewport({ ratio: 0.99 });
    await expect(table.getByText(answer, { exact: true })).toBeInViewport({ ratio: 0.99 });
    await page.screenshot({ path: info.outputPath(`question-set-${width}.png`), animations: "disabled" });
    await rowQuestion.click();
    await expect(drawer.getByRole("definition").filter({ hasText: answer })).toBeVisible();
    await expect(drawer.getByRole("definition").filter({ hasText: /^None$/ })).toHaveCount(2);
    await expect(drawer.getByText("Enter exact tool names, one per line.")).toHaveCount(0);
    await expect(drawer.getByRole("textbox")).toHaveCount(0);
    await page.screenshot({ path: info.outputPath(`question-read-only-${width}.png`), animations: "disabled" });
    await page.keyboard.press("Escape");
    await expect(drawer).toBeHidden();
    await expect(rowQuestion).toBeFocused();
  }
  await page.setViewportSize({ width: 1440, height: 900 });

  const capture = createUiReviewCapture(page, path, "Built-in question editing");
  const probes = createUiReviewProbes(capture, 250);
  await probes.run("dismiss-returns-focus", { launcher: page.getByRole("button", { name: question, exact: true, includeHidden: true }), dialog: drawer, dismiss: "Escape" });
  await questions.getByRole("searchbox").focus();
  await probes.run("keyboard-opens-record", { keyboardTarget: rowQuestion, destination: drawer });
  await drawer.getByRole("button", { name: "Edit question" }).click();
  await drawer.getByRole("textbox", { name: "Expected answer" }).fill("Discard this");
  await probes.run("no-horizontal-overflow", { workspace: drawer, width: 390 });
  const { observations } = await capture.evidence();
  expect(observations).toMatchObject([
    { probe: { id: "dismiss-returns-focus" }, before: false, after: true },
    { probe: { id: "keyboard-opens-record" }, before: false, after: true },
    { probe: { id: "no-horizontal-overflow" }, before: false, after: false },
  ]);
  await page.setViewportSize({ width: 390, height: 800 });
  await page.screenshot({ path: info.outputPath("question-edit-390.png"), animations: "disabled" });
  await page.setViewportSize({ width: 1440, height: 900 });
  await drawer.getByRole("button", { name: "Cancel", exact: true }).click();
  await page.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(drawer.getByRole("definition").filter({ hasText: answer })).toBeVisible();
  await drawer.getByRole("button", { name: "Edit question" }).click();
  await drawer.getByRole("textbox", { name: "Expected answer" }).fill("Updated checklist");
  await drawer.getByRole("button", { name: "Save as copy" }).click();
  const greeting = page.getByRole("dialog", { name: "Question 2" });
  await expect(greeting.getByRole("textbox", { name: "Expected answer" })).toHaveValue("");
  await greeting.getByRole("textbox", { name: "Expected answer" }).fill("Hello!");
  const saveCopy = greeting.getByRole("button", { name: "Save as copy" });
  await expect(saveCopy).toBeEnabled();
  await page.route("**/evals/question-sets", async route => {
    if (route.request().method() !== "POST") return route.fallback();
    const saved = { ...creator, ...route.request().postDataJSON(), id: "edited-copy" };
    wire.sets.set(saved.id, saved);
    await route.fulfill({ status: 201, json: saved });
  });
  await saveCopy.click();
  await expect(page.getByRole("heading", { name: builtin.name + " (copy)", exact: true })).toBeVisible();
  await expect(page.getByRole("row").filter({ hasText: question })).toContainText("Updated checklist");
  await expect(page.getByRole("row").filter({ hasText: "Say hello" })).toContainText("Hello!");
  expect(wire.sets.get("edited-copy")?.eval_environment).toBe("Support wiki");
  await expect(coverage).toHaveCount(0);
  await backToSets(page).click();
  await page.getByRole("link", { name: creator.name, exact: true }).click();
  await expect(coverage).toHaveCount(0);
});

function individualQuestionFixture() {
  const wire = fixture();
  const set = wire.sets.get(creator.id)!;
  set.updated_at = "2026-11-19T15:30:00.000Z";
  set.questions = [
    { ...set.questions[0]!, id: "question_set_item_000000000000000000000001",
      turns: [{ question: "Where is the handbook?", expected_answer: "In the help center." },
        { question: "Who maintains it?", expected_answer: "The support lead." }] },
    { id: "question_set_item_000000000000000000000002", scenario_id: null, eval_environment: null,
      turns: [{ question: "When should I escalate?", expected_answer: "When a case is blocked." }] },
  ];
  return wire;
}

test("removing a saved question confirms the named draft change before saving the set", async ({ page, context }, info) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const wire = individualQuestionFixture();
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&tab=sets&set=creator" });
  const detail = setPage(page, creator.name);
  const question = detail.getByRole("button", { name: "Where is the handbook?", exact: true });
  await question.click();
  const drawer = page.getByRole("dialog", { name: "Question 1", exact: true });
  const actions = drawer.getByRole("button", { name: "More question actions", exact: true });
  const confirm = page.getByRole("alertdialog", { name: "Remove question?", exact: true });
  const remove = async () => {
    await actions.click();
    await drawer.getByRole("menuitem", { name: "Remove question", exact: true }).click();
    await expect(confirm).toContainText("Where is the handbook?");
    await expect(confirm).toContainText("when you save the question set");
  };
  await drawer.getByRole("textbox", { name: "Expected answer" }).fill("In the onboarding hub.");
  await remove();
  await page.screenshot({ path: info.outputPath("remove-saved-question.png"), animations: "disabled" });
  await confirm.getByRole("button", { name: "Keep question", exact: true }).click();
  await expect(actions).toBeFocused();
  await expect(drawer.getByRole("textbox", { name: "Expected answer" })).toHaveValue("In the onboarding hub.");
  await remove();
  await confirm.getByRole("button", { name: "Remove question", exact: true }).click();
  await expect(drawer).toBeHidden();
  await expect(detail.getByRole("heading", { name: "Questions", exact: true })).toBeFocused();
  await expect(question).toHaveCount(0);
  expect(wire.sets.get(creator.id)!.questions).toHaveLength(2);
  await detail.getByRole("button", { name: "Save question set", exact: true }).click();
  await expect(detail.getByRole("status").filter({ hasText: "Question set saved." })).toBeVisible();
  expect(wire.sets.get(creator.id)!.questions.map(item => item.turns[0]!.question)).toEqual(["When should I escalate?"]);
});

test("saving a question in the drawer preserves draft edits to other turns and set settings", async ({ page, context }) => {
  const wire = individualQuestionFixture();
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&tab=sets&set=creator" });
  await renameSet(page, "Draft support questions");
  const first = page.getByRole("button", { name: "Where is the handbook?", exact: true });
  await first.click();
  const firstDrawer = page.getByRole("dialog", { name: "Question 1", exact: true });
  await firstDrawer.getByRole("textbox", { name: "Expected answer" }).fill("In the onboarding workspace.");
  await clickSettledClose(firstDrawer.getByRole("button", { name: "Close question settings" }));

  await page.getByRole("button", { name: "Who maintains it?", exact: true }).click();
  const followUp = page.getByRole("dialog", { name: "Follow-up 1 for question 1", exact: true });
  const answer = followUp.getByRole("textbox", { name: "Expected answer" });
  const unsaved = followUp.getByText("There are unsaved changes", { exact: true });
  await expect(unsaved).toBeHidden();
  await answer.fill("A temporary response.");
  await expect(unsaved).toBeVisible();
  await followUp.getByRole("button", { name: "Clear", exact: true }).click();
  await expect(answer).toHaveValue("The support lead.");
  await expect(unsaved).toBeHidden();
  await answer.fill("The operations lead.");
  const save = followUp.getByRole("button", { name: "Save question", exact: true });
  await expect(save).toBeInViewport();
  await save.click();
  await expect(followUp.getByRole("status").filter({ hasText: "Question saved." })).toBeVisible();
  await expect(save).toBeHidden();
  const server = wire.sets.get(creator.id)!;
  expect(server.name).toBe(creator.name);
  expect(server.questions[0]!.turns.map(turn => turn.expected_answer)).toEqual(["In the help center.", "The operations lead."]);
  expect(server.questions[1]!.turns[0]!.expected_answer).toBe("When a case is blocked.");
  await clickSettledClose(followUp.getByRole("button", { name: "Close question settings" }));
  await expect(setHeading(page, "Draft support questions")).toBeVisible();
  await first.click();
  await expect(firstDrawer.getByRole("textbox", { name: "Expected answer" })).toHaveValue("In the onboarding workspace.");
  await clickSettledClose(firstDrawer.getByRole("button", { name: "Close question settings" }));
  await expect(firstDrawer).toBeHidden();

  await page.setViewportSize({ width: 390, height: 844 });
  const questions = page.getByRole("region", { name: "Questions", exact: true });
  await questions.getByRole("button", { name: "Add questions", exact: true }).click();
  await page.getByRole("menuitem", { name: "Add question", exact: true }).click();
  const newDrawer = page.getByRole("dialog", { name: "Question 3", exact: true });
  await newDrawer.getByRole("textbox", { name: "Question", exact: true }).fill("How should we record the escalation?");
  await newDrawer.getByRole("textbox", { name: "Expected answer" }).fill("Add a note to the case.");
  const addSave = newDrawer.getByRole("button", { name: "Save question", exact: true });
  await expect(addSave).toBeInViewport();
  await addSave.click();
  await expect(newDrawer.getByRole("status").filter({ hasText: "Question saved." })).toBeVisible();
  expect(server.questions[2]?.turns[0]?.question).toBe("How should we record the escalation?");
  expect(wire.requests.filter(request => request.method === "PUT").map(request => request.body.create)).toEqual([false, true]);
});

test("an uncertain drawer save is confirmed by a read without repeating the write", async ({ page, context }) => {
  const wire = individualQuestionFixture();
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&tab=sets&set=creator" });
  let writes = 0;
  await page.route(/\/api\/v1\/evals\/question-sets\/creator\/questions\//, async route => {
    writes++;
    const set = wire.sets.get(creator.id)!;
    Object.assign(set.questions[0]!, route.request().postDataJSON().question);
    set.updated_at = "2026-11-19T15:31:00.000Z";
    await route.abort("connectionreset");
  });
  await page.getByRole("button", { name: "Where is the handbook?", exact: true }).click();
  const drawer = page.getByRole("dialog", { name: "Question 1", exact: true });
  await drawer.getByRole("textbox", { name: "Expected answer" }).fill("In the onboarding workspace.");
  await drawer.getByRole("button", { name: "Save question", exact: true }).click();
  await drawer.getByRole("button", { name: "Check saved question", exact: true }).click();
  await expect(drawer.getByRole("status").filter({ hasText: "Question saved." })).toBeVisible();
  expect(writes).toBe(1);
});

test("local/lab.evals.runs.browse New evaluation uses light text in the light theme", async ({ page, context }) => {
  await open(context, page);
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  const action = page.getByRole("button", { name: "New evaluation", exact: true });
  await expect(action).toBeVisible();
  await expect(action).toHaveCSS("color", "rgb(255, 255, 255)");
});

test("local/lab.evals.runs.browse shows the shared empty collection panel on desktop and phone", async ({ page, context }, info) => {
  await page.route(/\/api\/v1\/evals\/runs(?:\?|$)/, route =>
    route.fulfill(evaluationPage(new URL(route.request().url()), "runs", [])));
  await open(context, page);

  const heading = page.getByRole("heading", { name: "No evaluation runs yet", exact: true });
  const result = page.locator("[data-acorn-collection-result]").filter({ has: heading });
  await expect(result).toBeVisible();
  await expect(result).toHaveAttribute("variant", "panel");
  await expect(result.locator('svg[data-acorn-icon="database"]')).toBeVisible();
  await expect(result).toHaveCSS("border-top-width", "1px");
  await expect(result).not.toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
  const search = page.getByRole("searchbox", { name: "Search runs" });
  await expect(search).toBeVisible();
  await expect(page.getByRole("button", { name: "New evaluation", exact: true })).toBeVisible();

  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(heading).toHaveCSS("text-align", "center");
    await expect.poll(() => result.locator(".content").evaluate(content => {
      const resultBox = (content.getRootNode() as ShadowRoot).host.getBoundingClientRect();
      const contentBox = content.getBoundingClientRect();
      const leftSpace = contentBox.left - resultBox.left;
      const rightSpace = resultBox.right - contentBox.right;
      const topSpace = contentBox.top - resultBox.top;
      const bottomSpace = resultBox.bottom - contentBox.bottom;
      return Math.max(Math.abs(leftSpace - rightSpace), Math.abs(topSpace - bottomSpace));
    }), { message: `Uneven panel spacing at ${width}px` }).toBeLessThanOrEqual(1);
    const gap = await heading.evaluate(node => {
      const description = (node.getRootNode() as ShadowRoot).querySelector("p")!;
      return description.getBoundingClientRect().top - node.getBoundingClientRect().bottom;
    });
    expect(gap).toBeCloseTo(4);
    await page.screenshot({ path: info.outputPath(`evaluations-runs-${width}.png`) });
  }

  await search.fill("support");
  await expect(page.getByRole("heading", { name: "No matching runs", exact: true })).toBeVisible();
  await expect(result).toHaveCount(0);
  await search.clear();
  await expect(result).toBeVisible();
});

test("local/lab.evals.scope.authority reads tenant runs in a nested scope and never sends scope headers", async ({ page, context }) => {
  const wire = await open(context, page, { query: `provider=standalone&scopeType=product&scopeId=${productId}&keep=yes` });
  await expect(page.getByRole("link", { name: "Shared support evaluation", exact: true })).toBeVisible();
  const pager = page.getByRole("navigation", { name: "Evaluation runs pages" });
  await expect(pager.getByRole("button", { name: "Previous" })).toBeDisabled();
  await pager.getByRole("button", { name: "Next", exact: true }).click();
  await expect(page.getByRole("link", { name: "Earlier support evaluation", exact: true })).toBeVisible();
  await expect(pager.getByRole("button", { name: "Next", exact: true })).toBeDisabled();
  await pager.getByRole("button", { name: "Previous", exact: true }).click();
  await expect(page.getByRole("link", { name: "Shared support evaluation", exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "Question sets" }).click();
  await page.getByRole("link", { name: "Team policies" }).click();
  await chooseSetAction(setActionsHost(page), "See info");
  await expect(infoDrawer(page).getByText("Read-only question set")).toBeVisible();
  await expect(infoDrawer(page).getByRole("definition")).toHaveText("Creator unavailable");
  await expect(infoDrawer(page).getByText(other.owner_user_id!, { exact: true })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await setActionTrigger(setActionsHost(page)).click();
  await expect(page.getByRole("menuitem", { name: "Rename question set" })).toHaveCount(0);
  await expect(page.getByRole("menuitem", { name: "Delete question set" })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(/scopeId=/);
  await expect(page).toHaveURL(/keep=yes/);
  expect(wire.requests.every(request => ![...request.headers.keys()].some(key => key.startsWith("x-agentflow-scope-")))).toBe(true);
  expect(wire.requests.every(request => request.headers.get("authorization")?.startsWith("Bearer "))).toBe(true);
  expect(wire.requests.every(request => request.method === "GET")).toBe(true);
});

test("local/lab.evals.question-sets.manage creator independently reopens edits and can delete them", async ({ page, context }) => {
  const wire = await open(context, page);
  await page.getByRole("tab", { name: "Question sets" }).click();
  await page.getByRole("link", { name: creator.name }).click();
  const save = page.getByRole("button", { name: "Save question set" });
  await expect(save).toHaveCount(0);
  await renameSet(page, "Discarded support questions");
  await expect(setHeading(page, "Discarded support questions")).toBeInViewport({ ratio: 1 });
  await expect(save).toBeInViewport({ ratio: 1 });
  for (const dismiss of [
    () => backToSets(page).click(),
    () => page.goBack(),
  ]) {
    await dismiss();
    const keep = page.getByRole("button", { name: "Keep editing" });
    await keep.click();
    await expect(setHeading(page, "Discarded support questions")).toBeVisible();
  }
  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await expect(setHeading(page, creator.name)).toBeVisible();
  await expect(save).toHaveCount(0);
  await renameSet(page, "Updated support questions");
  await save.click();
  await expect(page.getByRole("heading", { name: "Updated support questions", level: 1 })).toBeVisible();
  await backToSets(page).click();
  await page.getByRole("link", { name: "Updated support questions" }).click();
  await expect(setHeading(page, "Updated support questions")).toBeVisible();
  await chooseSetAction(setActionsHost(page), "Delete question set");
  await page.getByRole("dialog", { name: "Delete this question set?" }).getByRole("button", { name: "Delete question set" }).click();
  const questionSets = page.getByRole("tabpanel", { name: "Question sets", exact: true });
  await expect(questionSets.getByText("Question set deleted.")).toBeVisible();
  await expect(page.getByRole("link", { name: "Updated support questions" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "New question set", exact: true })).toBeFocused();
  expect(wire.requests.filter(request => request.method === "PUT").map(request => request.path)).toEqual([endpoint + "/question-sets/creator"]);
});

test("local/lab.evals.scope.authority verified tenant admin can edit another creator’s set and can’t change packaged sets", async ({ page, context }) => {
  await open(context, page, { admin: true });
  await page.getByRole("tab", { name: "Question sets" }).click();
  await page.getByRole("link", { name: other.name }).click();
  await renameSet(page, "Unpersisted admin edit");
  await expect(page.getByRole("button", { name: "Save question set" })).toBeVisible();
  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await backToSets(page).click();
  await page.getByRole("link", { name: builtin.name }).click();
  await chooseSetAction(setActionsHost(page), "See info");
  await expect(infoDrawer(page).getByText("Read-only question set")).toBeVisible();
  await expect(infoDrawer(page).getByRole("definition")).toHaveText("Built-in");
  await page.keyboard.press("Escape");
  await setActionTrigger(setActionsHost(page)).click();
  await expect(page.getByRole("menuitem", { name: "Rename question set" })).toHaveCount(0);
  await expect(page.getByRole("menuitem", { name: "Delete question set" })).toHaveCount(0);
});

test("local/lab.evals.question-sets.manage returning from a question set restores the filtered catalog", async ({ page, context }) => {
  const wire = fixture();
  wire.setPageSize = 16;
  for (let number = 1; number <= 28; number++) {
    const id = `support-${number}`;
    wire.sets.set(id, {
      ...other, id, name: `Support policies ${number}`,
      owner_principal: { principal_id: other.owner_user_id!, display_name: "Jordan Lee" },
    });
  }
  await page.setViewportSize({ width: 1440, height: 720 });
  await open(context, page, { wire });
  await page.getByRole("tab", { name: "Question sets" }).click();
  const pager = page.getByRole("navigation", { name: "Saved question sets pages" });
  await pager.getByRole("button", { name: "Next", exact: true }).click();
  const search = page.getByRole("searchbox", { name: "Search question sets on this page" });
  await search.fill("policies");
  const selected = page.getByRole("checkbox", { name: "Select Support policies 14", exact: true });
  await selected.check();
  await expect(page.getByRole("button", { name: "Run selected (1)", exact: true })).toBeVisible();
  const name = page.getByRole("link", { name: "Support policies 27", exact: true });
  const row = page.getByRole("row").filter({ has: name });
  const cell = row.getByRole("cell", { name: "Jordan Lee", exact: true });
  await cell.scrollIntoViewIfNeeded();
  const rowTop = (await row.boundingBox())!.y;
  await cell.click();
  const detail = setPage(page, "Support policies 27");
  await chooseSetAction(setActionsHost(page), "See info");
  await expect(infoDrawer(page).getByRole("definition")).toHaveText("Jordan Lee");
  await expect(infoDrawer(page).getByText("Read-only question set")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.locator("acorn-data-table").filter({ hasText: "Support policies 27" })).toBeAttached();
  const question = detail.getByRole("button", { name: "Where is the handbook?", exact: true });
  const drawer = page.getByRole("dialog", { name: "Question 1", exact: true });
  await question.click();
  await expect(drawer).toBeVisible();
  await expect(drawer).toHaveCSS("width", "1024px");
  await clickSettledClose(drawer.getByRole("button", { name: "Close question settings" }));
  await expect(question).toBeFocused();
  await backToSets(page).click();
  await expect(detail).toBeHidden();
  await expect(row).toBeFocused();
  expect((await row.boundingBox())!.y).toBeCloseTo(rowTop, 0);
  await expect(search).toHaveValue("policies");
  await expect(selected).toBeChecked();
  await expect(pager.getByRole("button", { name: "Next", exact: true })).toBeDisabled();

  await page.setViewportSize({ width: 390, height: 844 });
  await name.press("Enter");
  await chooseSetAction(setActionsHost(page), "See info");
  await expect(infoDrawer(page).getByRole("definition")).toHaveText("Jordan Lee");
  await page.keyboard.press("Escape");
  await expect(infoDrawer(page)).toBeHidden();
  await question.press("Enter");
  await expect(drawer).toBeInViewport();
  expect((await drawer.boundingBox())!.width).toBeCloseTo(390, 0);
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(question).toBeFocused();
  await backToSets(page).click();
  await expect(detail).toBeHidden();
  await expect(name).toBeFocused();
  expect(wire.requests.filter(request => request.path === endpoint + "/question-sets")).toHaveLength(2);
});

test("local/lab.evals.question-sets.manage a lost save response cannot overwrite an intervening change", async ({ page, context }) => {
  const wire = await open(context, page);
  await page.getByRole("tab", { name: "Question sets" }).click();
  await page.getByRole("link", { name: creator.name }).click();
  const recordPath = /\/api\/v1\/evals\/question-sets\/creator$/;
  let writes = 0, failCheck = false;
  await page.route(recordPath, async route => {
    if (route.request().method() === "PUT" && ++writes === 1) {
      Object.assign(wire.sets.get(creator.id)!, route.request().postDataJSON());
      return route.abort("connectionreset");
    }
    if (route.request().method() === "GET" && failCheck) {
      failCheck = false;
      return route.fulfill({ status: 503, json: { detail: "Service unavailable" } });
    }
    return route.fallback();
  });
  const save = page.getByRole("button", { name: "Save question set", exact: true });
  await renameSet(page, "Weekly support questions");
  await save.click();
  const check = page.getByRole("button", { name: "Check saved state", exact: true });
  await expect(check).toBeFocused();
  await expect(save).toBeDisabled();
  await expect(page.getByRole("button", { name: "Clear", exact: true })).toBeDisabled();
  await expectSetActionDisabled(setActionsHost(page), "Delete question set");
  wire.sets.get(creator.id)!.name = "Quarterly support questions";
  failCheck = true;
  await check.click();
  await expect(page.getByText("Couldn’t load the saved question set. Try again.", { exact: true })).toBeVisible();
  await expect(save).toBeDisabled();
  await check.click();
  const reload = page.getByRole("button", { name: "Reload saved version", exact: true });
  await expect(reload).toBeFocused();
  await expect(setHeading(page, "Weekly support questions")).toBeVisible();
  await expect(save).toBeDisabled();
  await reload.click();
  await expect(setHeading(page, "Quarterly support questions")).toBeVisible();
  await expect(save).toHaveCount(0);
  expect(writes).toBe(1);
});

test("local/lab.evals.question-sets.manage read-back confirms a committed save without rewriting it", async ({ page, context }) => {
  const wire = await open(context, page);
  await page.getByRole("tab", { name: "Question sets" }).click();
  await page.getByRole("link", { name: creator.name }).click();
  let writes = 0;
  await page.route(/\/api\/v1\/evals\/question-sets\/creator$/, route => {
    if (route.request().method() !== "PUT") return route.fallback();
    writes++;
    const current = wire.sets.get(creator.id)!;
    Object.assign(current, route.request().postDataJSON());
    for (const question of current.questions) {
      for (const turn of question.turns) Object.assign(turn, { turn_id: null, required_tool_calls: [], forbidden_tool_calls: [] });
    }
    return route.abort("connectionreset");
  });
  await renameSet(page, "Weekly support questions");
  await page.getByRole("button", { name: "Save question set", exact: true }).click();
  await page.getByRole("button", { name: "Check saved state", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Weekly support questions", exact: true, level: 1 })).toBeFocused();
  expect(writes).toBe(1);
});

test("local/lab.evals.question-sets.manage a checked retry revalidates the editing baseline", async ({ page, context }) => {
  const wire = await open(context, page);
  await page.getByRole("tab", { name: "Question sets" }).click();
  await page.getByRole("link", { name: creator.name }).click();
  let writes = 0;
  await page.route(/\/api\/v1\/evals\/question-sets\/creator$/, route => {
    if (route.request().method() !== "PUT") return route.fallback();
    writes++;
    return route.abort("connectionreset");
  });
  const save = page.getByRole("button", { name: "Save question set", exact: true });
  await renameSet(page, "Weekly support questions");
  await save.click();
  await page.getByRole("button", { name: "Check saved state", exact: true }).click();
  await expect(save).toBeEnabled();
  wire.sets.get(creator.id)!.name = "Quarterly support questions";
  await save.click();
  await expect(page.getByRole("button", { name: "Reload saved version", exact: true })).toBeVisible();
  expect(writes).toBe(1);
});

test("local/lab.evals.question-sets.manage retries a transient detail error on the detail page", async ({ page, context }) => {
  await open(context, page);
  await page.getByRole("tab", { name: "Question sets" }).click();
  await page.route(/\/api\/v1\/evals\/question-sets\/creator$/, route =>
    route.fulfill({ status: 503, json: { detail: "Service unavailable" } }), { times: 1 });
  await page.getByRole("link", { name: creator.name }).click();
  const detail = setPage(page, creator.name);
  await expect(detail.getByText("Couldn’t load the question set.", { exact: true })).toBeVisible();
  await detail.getByRole("button", { name: "Retry question set", exact: true }).click();
  await expect(detail.getByRole("table", { name: "Question turns" })).toBeVisible();
  await expect(page.getByRole("heading", { name: creator.name, exact: true, level: 1 })).toBeFocused();
});

test("local/lab.evals.question-sets.manage returning from detail consumes its catalog history entry", async ({ page, context }) => {
  await open(context, page);
  await page.getByRole("tab", { name: "Question sets" }).click();
  await page.getByRole("link", { name: creator.name }).click();
  const detail = setPage(page, creator.name);
  await renameSet(page, "Uncommitted support changes");
  await page.goBack();
  await expect(page.getByRole("dialog", { name: "Discard the changes?" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(setHeading(page, "Uncommitted support changes")).toBeVisible();
  await backToSets(page).click();
  await page.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(detail).toBeHidden();
  await expect(page.getByRole("link", { name: creator.name })).toBeFocused();
  await page.goBack();
  await expect(page.getByRole("tab", { name: "Runs", exact: true })).toHaveAttribute("aria-selected", "true");
  await expect(detail).toBeHidden();
});

test("local/lab.evals.question-sets.manage a narrow direct detail page handles a long name and an opaque creator", async ({ page, context }) => {
  const wire = fixture();
  const name = "CustomerSupportEscalationPolicy".repeat(8);
  wire.sets.set(other.id, { ...other, name });
  await page.setViewportSize({ width: 320, height: 650 });
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&tab=sets&set=other" });
  const detail = setPage(page, name);
  await chooseSetAction(setActionsHost(page), "See info");
  await expect(infoDrawer(page).getByRole("definition")).toHaveText("Creator unavailable");
  await expect(infoDrawer(page).getByText(other.owner_user_id!, { exact: true })).toHaveCount(0);
  await page.keyboard.press("Escape");
  const headerTitle = setActionsHost(page).getByRole("navigation", { name: "Breadcrumb" }).getByText(name, { exact: true });
  await expect(headerTitle).toHaveCSS("text-overflow", "ellipsis");
  await expect.poll(() => headerTitle.evaluate(element => element.scrollWidth > element.clientWidth)).toBe(true);
  await expect(detail.getByRole("heading", { name, exact: true, level: 1 })).toBeVisible();
  await expect(backToSets(page)).toBeInViewport({ ratio: 0.99 });
  await expect(setActionsHost(page).getByRole("button", { name: "Run evaluation" })).toBeInViewport({ ratio: 0.99 });
  await backToSets(page).click();
  await expect(detail).toBeHidden();
  await expect(page.getByRole("link", { name, exact: true })).toBeVisible();
  await expect(page).toHaveURL(/tab=sets$/);
});

test("model performance selects nearby and overlapping markers when no candidate meets the target", async ({ page, context }) => {
  const wire = fixture();
  wire.reportCandidates = [50, 50, 52].map((accuracy, candidate_position) => {
    const score = { status: "available", value: accuracy, unit: "percent" };
    return { candidate_position, model_id: null, scored_attempts: 50, planned_attempts: 50,
      conditional_accuracy: score, planned_task_success: score, scoring_coverage: { ...score, value: 100 },
      cost: { status: "available", value: .02, unit: "usd" }, latency: metric, tokens: metric };
  });
  wire.runAttempts = wire.reportCandidates.map(({ candidate_position }) => ({
    id: `answer-${candidate_position}`, question_id: "question-one", agent_id: `Candidate ${candidate_position + 1}`,
    model_id: null, reasoning: { mode: "default" }, candidate_position, attempt_number: 1, conversation_id: null,
    candidate_answer: "In the help center.", status: "completed", judge_attempts: [],
  }));
  await page.setViewportSize({ width: 390, height: 844 });
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&run=run-one" });
  const chart = page.getByRole("region", { name: "Model performance" });
  await chart.getByRole("button", { name: /^Edit accuracy target/ }).click();
  const editor = page.getByRole("dialog", { name: "Accuracy target" });
  await editor.getByRole("slider").press("End");
  await editor.getByRole("button", { name: "Save" }).click();
  await expect(chart.getByRole("button", { name: "Edit accuracy target 100%" })).toBeVisible();
  await expect(chart.getByText("No plotted candidate", { exact: false })).toHaveCount(0);
  await expect(chart.locator("[data-chart-annotations] line")).toHaveCount(1);

  const markers = chart.locator('[data-chart-mark="scatter"]');
  await expect(markers).toHaveCount(3);
  async function clickNear(row: number, offset: number) {
    const marker = markers.nth(row);
    await marker.scrollIntoViewIfNeeded();
    const box = (await marker.boundingBox())!;
    await page.mouse.click(box.x + box.width / 2 + offset, box.y + box.height / 2);
  }
  const candidate = (number: number) => page.getByRole("region", { name: `Candidate ${number}`, exact: true });
  await clickNear(0, -20);
  await expect(candidate(3)).toBeVisible();
  await expect(candidate(3).locator(".evaluation-candidate-panel-line acorn-badge")).toHaveText(["On frontier"]);
  await clickNear(0, -10);
  await expect(candidate(1)).toBeVisible();
  await expect(candidate(1).locator(".evaluation-candidate-panel-line acorn-badge")).toHaveCount(0);
  await clickNear(0, -10);
  await expect(candidate(2)).toBeVisible();
  await clickNear(2, -10);
  await expect(candidate(3)).toBeVisible();
  await chart.getByRole("tab", { name: "Latency", exact: true }).click();
  await expect(candidate(3)).toBeVisible();
  await expect(candidate(3).locator(".evaluation-candidate-panel-line acorn-badge")).toHaveCount(0);
});

test("the chart trophy clears nearby candidates and identifies a winner among overlapping points", async ({ page, context }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  const wire = fixture();
  const available = (value: number, unit: string) => ({ value, unit, status: "available" as const });
  const candidates = [
    { position: 0, cost: 0.02, tokens: 150, accuracy: 1 },
    { position: 1, cost: 0.02001, tokens: 150, accuracy: 1 },
    { position: 2, cost: 0.05, tokens: 380, accuracy: 0.1 },
  ];
  wire.runAttempts = candidates.map(candidate => ({
    id: `answer-${candidate.position}`, question_id: "question-one", agent_id: `Candidate ${candidate.position + 1}`,
    model_id: null, reasoning: { mode: "default" }, candidate_position: candidate.position, attempt_number: 1,
    conversation_id: null, candidate_answer: "In the help center.", status: "completed", judge_attempts: [],
  }));
  wire.reportCandidates = candidates.map(candidate => ({
    candidate_position: candidate.position, model_id: null, planned_attempts: 10, scored_attempts: 10,
    planned_task_success: available(candidate.accuracy, "ratio"),
    conditional_accuracy: available(candidate.accuracy, "ratio"),
    scoring_coverage: available(1, "ratio"), cost: available(candidate.cost, "usd"),
    latency: metric, tokens: available(candidate.tokens, "count"),
  }));
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&run=run-one" });
  const chart = page.getByRole("region", { name: "Model performance" });
  const trophy = chart.getByRole("button", { name: "Best at target: Candidate 1", exact: true });
  const neighbor = chart.getByRole("figure").locator('[data-chart-mark="scatter"][data-chart-row="1"]');

  await expect(trophy).toBeVisible();
  await expect(chart.locator(".award-connector")).toBeVisible();
  const trophyBox = (await trophy.boundingBox())!;
  const neighborBox = (await neighbor.boundingBox())!;
  expect(trophyBox.x + trophyBox.width <= neighborBox.x || neighborBox.x + neighborBox.width <= trophyBox.x).toBe(true);
  await neighbor.click();
  await expect(page.getByRole("region", { name: "Candidate 2", exact: true })).toBeVisible();

  await chart.getByRole("tab", { name: "Tokens", exact: true }).click();
  await expect(page.getByRole("region", { name: "Candidate 2", exact: true }).locator(".evaluation-candidate-panel-line acorn-badge")).toHaveText(["On frontier"]);
  const ring = chart.getByRole("button", { name: "2 models at this point", exact: true });
  await expect(ring).toBeVisible();
  await expect(trophy).toBeHidden();
  await ring.press("Enter");
  const overlap = page.getByRole("dialog", { name: "2 models at this point", exact: true });
  await expect(overlap.getByRole("listitem")).toHaveCount(2);
  await expect(overlap.getByRole("listitem").filter({ hasText: "Candidate 1" })).toContainText("Best at target");
  await expect(overlap.getByRole("listitem").filter({ hasText: "Candidate 2" })).not.toContainText("Best at target");
  await page.keyboard.press("Escape");
  await expect(overlap).toBeHidden();
  await expect(ring).toBeFocused();
});

test("a completed passing evaluation shows metrics and keeps the numbered header and full question readable on a phone", async ({ page, context }, info) => {
  const wire = fixture();
  const question = "Read the wiki page projects/launch.md and briefly summarize the launch checklist.";
  const checklist = "Finalize the release notes, run an accessibility smoke test, and publish the customer announcement.";
  wire.runQuestion = { ...wire.runQuestion, turns: [{ question, expected_answer: checklist }] };
  wire.runAttempts = [{
    id: "answer-one", question_id: "question-one", agent_id: "support-agent", model_id: "fixture-model",
    reasoning: { mode: "default" }, candidate_position: 0, attempt_number: 1,
    conversation_id: "candidate-conversation", candidate_answer: checklist +
      '\n<artifact-marker type="draft_email" id="art_draft" stream_status="in_progress" has_renderable_payload="false" />' +
      '<artifact-marker type="draft_email" id="art_draft" stream_status="complete" has_renderable_payload="true" />', status: "completed",
    metrics: { cost: { value: 0.009, status: "complete", unit: "usd" } } as Measures,
    judge_attempts: [{ ...judge, id: "judge-one", attempt_number: 1, conversation_id: "judge-conversation-one", status: "completed",
      verdict: { verdict: "pass", reason: "Lists all three launch checklist items." },
      turn_verdicts: [{ verdict: "pass", reason: "The answer matches the wiki page." }],
      metrics: { cost: { value: 0.0535, status: "complete", unit: "usd" }, llm_calls: 1, tool_calls: 0 } as Measures }],
  }];
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&run=run-one" });
  const summary = page.getByRole("region", { name: "Run summary", exact: true });
  await expect(summary.getByRole("button", { name: "Passed attempts, 1" })).toBeVisible();
  await expect(summary.getByRole("heading")).toHaveCount(0);
  await expect(summary.locator("acorn-inline-alert")).toHaveCount(0);

  await summary.getByRole("button", { name: "Passed attempts, 1" }).click();
  await page.getByRole("table", { name: "Question results" }).getByRole("button", { name: question }).press("Enter");
  const panel = page.locator("acorn-panel").filter({ has: page.getByRole("heading", { name: "Question 1", exact: true }) });
  await expect(panel.getByRole("heading", { name: "Question 1", exact: true })).toBeFocused();
  await expect(page.getByRole("tooltip").filter({ hasText: question })).toHaveCount(0);
  await expect(panel.getByRole("button", { name: "Draft email", exact: true })).toBeVisible();
  await expect(panel).not.toContainText("<artifact-marker");
  await expect(panel.getByText("Lists all three launch checklist items.", { exact: true })).toBeVisible();
  await expect(panel.getByRole("button", { name: "View judge conversation", exact: true })).toBeVisible();
  await expect(panel.getByText("The answer matches the wiki page.", { exact: false })).toHaveCount(0);
  await expect(panel.getByText(/\$0\.0535|1 model calls|0 tool calls/)).toHaveCount(0);
  await expect(panel.getByText("$0.009", { exact: true })).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  const heading = panel.getByRole("heading", { name: "Question 1", exact: true });
  await expect.poll(() => heading.evaluate(element => ({
    clipped: element.scrollWidth > element.clientWidth,
    lines: element.clientHeight / parseFloat(getComputedStyle(element).lineHeight),
  }))).toEqual({ clipped: false, lines: 1 });
  await expect(panel.getByRole("button", { name: "Rerun", exact: true })).toBeInViewport();
  await expect(panel.getByRole("button", { name: "Back to results", exact: true })).toBeInViewport();
  await expect(panel.getByRole("definition").filter({ hasText: question })).toBeVisible();
  await panel.screenshot({ path: info.outputPath("answer-header-mobile.png"), animations: "disabled" });
});

test("long evaluation questions leave every results column in view on desktop", async ({ page, context }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const wire = fixture();
  const question = "A customer needs to change the billing contact on an account after a team reorganization. Explain how to verify their authority, update the account, and confirm that upcoming invoices will reach the new contact.";
  wire.runQuestion = { ...wire.runQuestion, turns: [{ question, expected_answer: "Verify the account owner and update the billing contact." }] };
  const attempt: Attempt = {
    id: "answer-one", question_id: "question-one", agent_id: "support-agent", model_id: "openai/gpt-5.4",
    reasoning: { mode: "default" }, candidate_position: 0, attempt_number: 1,
    conversation_id: null, candidate_answer: "Verify the account owner and update the billing contact.", status: "completed", judge_attempts: [],
  };
  wire.runAttempts = [attempt, { ...attempt, id: "answer-two", candidate_position: 1, model_id: "anthropic/claude-haiku-4-5" }];
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&run=run-one&runTab=questions" });

  const table = page.getByRole("table", { name: "Question results" });
  for (const [view, headings] of [
    ["By attempt", ["Question", "Candidate", "Attempt", "Status", "Verdict"]],
    ["By question", ["Question", "Attempts", "Passed", "Needs review"]],
  ] as const) {
    await page.getByRole("button", { name: view, exact: true }).click();
    await expect(table.getByRole("columnheader")).toHaveText([...headings]);
    for (const heading of await table.getByRole("columnheader").all()) {
      await expect(heading).toBeInViewport({ ratio: 1 });
    }
  }
});

test("an improvement review summarizes only shared verdicts and preserves the recommendation", async ({ page, context }) => {
  const wire = sdkChatApi();
  wire.conversations.get(savedChatId)!.agent_id = evalImproverId;
  const id = "eval_123456789012345678901234";
  const type = "evaluation_results";
  wire.artifactTypes.set(type, "inline");
  wire.artifacts.set("comparison", { id: "comparison", conversation_id: savedChatId, artifact_type: type, content: { run_id: id }, state: {} });
  wire.messages.set(savedChatId, [
    { id: "request", role: "user", content: "Review evaluation " + id + ". " + reviewNextStep },
    { id: "reply", role: "assistant", content: 'Repeat the interrupted attempts before deciding.\n<artifact-marker type="evaluation_results" id="comparison" title="Evaluation results" stream_status="completed" />' },
    { id: "followup", role: "user", content: "What next?" },
    { id: "answer", role: "assistant", content: "Check the missing judgments." },
  ]);
  const fetch = wire.fetcher;
  wire.fetcher = async (input, init) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/runs/" + id)) return Response.json({ ...summary, id, questions: [{
      ...creator.questions[0], id: "question-one", position: 0, candidate_attempts: [0, 1].map(candidate_position => ({
        candidate_position, id: "answer-" + candidate_position, question_id: "question-one", model_id: "openai/gpt-5.4",
        agent_id: "support-agent", reasoning: { mode: "default" }, attempt_number: 1, conversation_id: null,
        candidate_answer: "In the help center.", status: "completed", judge_attempts: [] })),
    }] });
    if (path.endsWith("/runs/" + id + "/report")) return Response.json({ run_id: id, status: "failed", questions: [{ question_id: "question-one" }],
      candidates: [0, 1].map(candidate_position => ({ candidate_position, planned_attempts: 6, scored_attempts: 6, matched: { passed: 2, scored: 4, excluded: 2 },
        conditional_accuracy: metric, planned_task_success: metric, scoring_coverage: metric, cost: metric, latency: metric, tokens: metric })),
      total_cost: { ...metric, status: "partial", value: 0.13, covered_attempts: 33, total_attempts: 36 }, total_execution_time: metric });
    return fetch(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(page.getByText("Check the missing judgments.")).toBeVisible();
    await expect(page.getByRole("table", { name: "Evaluation results" })).toContainText("2/4");
    await expect(page.getByText(/33 of 36 settled/)).toBeVisible();
    const prose = page.getByText("Repeat the interrupted attempts before deciding.");
    await expect(page.getByText("Matched passes tied at 2 of 4 across all configurations.")).toBeVisible();
    await expect(prose).toBeVisible();
  } finally { await close(); }
});

test("partial cost shows how many attempts settled instead of reporting final spend", async ({ page, context }) => {
  const wire = fixture();
  wire.runCost = { unit: "usd_total", status: "partial", value: 0.259834695, covered_attempts: 34, total_attempts: 36 };
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&run=run-one&runTab=settings" });
  await expect(page.getByText("$0.26 (34 of 36 settled)", { exact: true })).toBeVisible();
});

test("review answers hides the judge and returns to filtered questions", async ({ page, context }) => {
  const wire = fixture();
  wire.runAttempts = [{
    id: "answer-one", question_id: "question-one", agent_id: "support-agent", model_id: "fixture-model",
    reasoning: { mode: "default" }, candidate_position: 0, attempt_number: 1, conversation_id: null,
    candidate_answer: "Check the help center.", status: "completed",
    judge_attempts: [{ ...judge, id: "judge-one", attempt_number: 1, conversation_id: null, status: "completed",
      human_review_available: true, verdict: { verdict: "pass", reason: "Identifies the correct location." } }],
  }];
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&run=run-one&runTab=questions&q=handbook" });
  await page.getByRole("button", { name: "Review answers", exact: true }).click();
  await expect(page.getByText("Check the help center.", { exact: true })).toBeVisible();
  await expect(page.getByText("Identifies the correct location.")).toBeHidden();
  await page.getByRole("button", { name: "Back to questions" }).click();
  await expect(page.getByRole("searchbox", { name: "Search questions and answers" })).toHaveValue("handbook");
  await page.getByRole("tab", { name: "Run details" }).click();
  await expect(page.getByRole("button", { name: "Review answers", exact: true })).toBeHidden();
});

test("an uncertain judge charge leaves the saved answer available for judge-only recovery", async ({ page, context }) => {
  const wire = fixture();
  wire.runAttempts = [{
    id: "answer-one", question_id: "question-one", agent_id: "support-agent", model_id: "fixture-model",
    reasoning: { mode: "default" }, candidate_position: 0, attempt_number: 1, conversation_id: null,
    candidate_answer: "In the help center.", status: "completed",
    judge_attempts: [{ ...judge, id: "judge-one", attempt_number: 1, conversation_id: null, status: "unknown",
      verdict: null, error_category: "charge_unknown", error: "ProviderAcceptedStreamError" }],
  }];
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&run=run-one&runTab=questions&answer=answer-one" });
  const panel = page.locator("acorn-panel").filter({ hasText: "In the help center." });
  await expect(panel.getByText(/provider may have charged for judging/)).toBeVisible();
  await expect(panel).not.toContainText("ProviderAcceptedStreamError");
  await page.getByRole("button", { name: "Rerun", exact: true }).click();
  await expect(page.getByRole("menuitem")).toHaveText(["This answer", "Judge only"]);
  await expect(page.getByRole("menuitem", { name: "Judge only" })).toBeEnabled();
});

test("completed runs with no scores warn only after attempts settle", async ({ page, context }) => {
  const wire = fixture();
  const attempt: Attempt = {
    id: "answer-one", question_id: "question-one", agent_id: "support-agent", model_id: "fixture-model",
    reasoning: { mode: "default" }, candidate_position: 0, attempt_number: 1,
    conversation_id: null, candidate_answer: "In the help center.", status: "completed", judge_attempts: [],
  };
  wire.runAttempts = [attempt, { ...attempt, id: "answer-two", candidate_position: 1, status: "failed", error: "The candidate timed out." }];
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&run=run-one" });
  const summary = page.getByRole("region", { name: "Run summary", exact: true });
  await expect(summary.getByRole("button", { name: "Errors, 1", exact: true })).toBeVisible();
  await expect(summary.getByRole("button", { name: "Not judged, 1", exact: true })).toBeVisible();
  await expect(summary.locator("acorn-inline-alert")).toHaveText("No scores available");

  wire.runAttempts.push({ ...attempt, id: "answer-three", candidate_position: 2, status: "running", candidate_answer: null });
  await page.reload();
  await expect(summary.getByRole("button", { name: "Running, 1", exact: true })).toBeVisible();
  await expect(summary.locator("acorn-inline-alert")).toHaveCount(0);
});

test("run status is the only overview banner after a comparison refresh fails", async ({ page, context }) => {
  const wire = fixture();
  wire.runStatus = "running";
  wire.runAttempts = [{ id: "answer-one", question_id: "question-one", agent_id: "support-agent", model_id: null,
    reasoning: { mode: "default" }, candidate_position: 0, attempt_number: 1, conversation_id: null,
    label: "Support assistant", candidate_answer: null, status: "running", judge_attempts: [] }];
  wire.reportCandidates = [{ candidate_position: 0, planned_attempts: 1, scored_attempts: 0,
    conditional_accuracy: metric, planned_task_success: metric, scoring_coverage: metric, cost: metric, latency: metric, tokens: metric } as CandidateReport];
  await page.clock.install();
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&run=run-one" });
  const overview = page.locator(".evaluation-results-page");
  const statusBanner = page.getByRole("region", { name: "Run summary", exact: true }).locator("acorn-inline-alert");
  const leaderboard = page.getByRole("table", { name: "Candidate comparison" });
  await expect(statusBanner).toHaveText("Run in progress");
  await expect(leaderboard).toBeVisible();

  wire.runStatus = "failed";
  wire.runAttempts[0]!.status = "failed";
  wire.reportUnavailable = true;
  const reportFailure = page.waitForResponse(response => response.url().endsWith("/runs/run-one/report") && response.status() === 503);
  await page.clock.fastForward(5000);
  await (await reportFailure).finished();
  await expect(statusBanner).toHaveText("Run failed");
  await expect(leaderboard).toBeVisible();
  await expect(overview.locator("acorn-inline-alert:visible")).toHaveCount(1);
  await expect(overview.getByRole("button", { name: "Retry report", exact: true })).toHaveCount(0);
});

test("local/lab.evals.runs.browse a deployment without evaluation endpoints stays unavailable", async ({ page, context }) => {
  const wire = fixture(); wire.unavailable = true;
  await open(context, page, { wire });
  await expect(page.getByRole("status").filter({ hasText: "Evaluations are unavailable in this workspace." })).toBeVisible();
  await expect(page.getByText("Demo data", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "New evaluation" })).toHaveCount(0);
});

test("local/lab.evals.runs.browse transient collection failure can be recovered", async ({ page, context }) => {
  const wire = fixture(); wire.failNextRunRead = true;
  await open(context, page, { wire });
  await expect(page.getByRole("alert").filter({ hasText: "Couldn’t load evaluation runs." })).toBeVisible();
  await page.getByRole("button", { name: "Retry runs" }).click();
  await expect(page.getByRole("link", { name: "Shared support evaluation" })).toBeVisible();
});

test("local/lab.evals.scope.authority late run details cannot replace Question sets", async ({ page, context }) => {
  let release!: () => void;
  const wire = fixture(); wire.holdRun = new Promise<void>(resolve => { release = resolve; });
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&answer=outside" });
  await page.getByRole("link", { name: "Shared support evaluation", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Loading evaluation results…" })).toBeVisible();
  await page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Runs", exact: true }).click();
  await page.getByRole("tab", { name: "Question sets" }).click();
  await expect(page.getByRole("link", { name: other.name })).toBeVisible();
  release();
  await expect(page.getByText("Answer unavailable")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: other.name, exact: true })).toHaveCount(0);
  await expect(page).not.toHaveURL(/run=run-one/);
});

test("local/lab.evals.scope.authority context changes retire pending reads while retaining the run identity", async ({ page, context }) => {
  let release!: () => void;
  const wire = fixture();
  wire.holdRun = new Promise<void>(resolve => { release = resolve; });
  await open(context, page, { admin: true, wire, query: "provider=standalone&scopeType=tenant&keep=yes" });
  await page.getByRole("link", { name: "Shared support evaluation", exact: true }).click();
  try {
    await expect.poll(() => wire.runReads).toBe(1);
    await page.getByRole("button", { name: /^Switch scope\. Current:/ }).filter({ visible: true }).click();
    const picker = page.locator("[data-acorn-popover-content]:visible");
    await picker.getByRole("combobox", { name: "Product", exact: true }).click();
    await page.getByRole("option", { name: "Connected product", exact: true }).click();
    await picker.getByRole("button", { name: "Apply context", exact: true }).click();
    await expect(page).toHaveURL(/scopeType=product/);
    await expect(page).toHaveURL(/run=run-one/);
    await expect(page).toHaveURL(/keep=yes/);
    await page.getByRole("tab", { name: "Run details", exact: true }).click();
    await expect(page.getByRole("tabpanel", { name: "Run details", exact: true }).getByText("Current reviewer", { exact: true })).toBeVisible();
  } finally { release(); }
  await expect(page.getByText("Retired reviewer", { exact: true })).toHaveCount(0);
  expect(wire.requests.every(({headers}) => !headers.has("X-AgentFlow-Scope-Id"))).toBe(true);
});

test("a lost create response lets the user check the catalog without resending the write", async ({ page, context }) => {
  const wire = await open(context, page);
  await page.getByRole("tab", { name: "Question sets", exact: true }).click();
  await page.getByRole("button", { name: "New question set", exact: true }).click();
  await page.getByRole("textbox", { name: "Name", exact: true }).fill("Support handover checks");
  await addFirstManualQuestion(page, "Where is the handover checklist?", "In the support handbook.");
  await expect(page.getByRole("checkbox", { name: /Set aside/ })).toHaveCount(0);
  let creates = 0;
  await page.route(/\/api\/v1\/evals\/question-sets$/, async route => {
    if (route.request().method() !== "POST") return route.fallback();
    creates++;
    expect(route.request().postDataJSON().questions[0].turns[0].review_split).toBeUndefined();
    wire.sets.set("new-support-handover", {
      ...route.request().postDataJSON(),
      id: "new-support-handover", source: "user", owner_user_id: "support-member",
    });
    await route.abort("connectionreset");
  });
  const save = page.getByRole("button", { name: "Save question set", exact: true });
  await save.click();
  const check = page.getByRole("button", { name: "Check question-set list", exact: true });
  await expect(check).toBeFocused();
  await expect(save).toBeDisabled();
  await check.click();
  await page.getByRole("button", { name: "Keep editing", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Name", exact: true })).toHaveValue("Support handover checks");
  await check.click();
  await page.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(page.getByRole("link", { name: "Support handover checks", exact: true })).toBeVisible();
  expect(creates).toBe(1);
});

test("a lost delete response blocks another mutation until a read confirms deletion", async ({ page, context }) => {
  const wire = await open(context, page, { query: "provider=standalone&scopeType=tenant&tab=sets&set=creator" });
  let deletes = 0;
  await page.route(/\/api\/v1\/evals\/question-sets\/creator$/, async route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deletes++;
    wire.sets.delete(creator.id);
    await route.abort("connectionreset");
  });
  await chooseSetAction(setActionsHost(page), "Delete question set");
  await page.getByRole("dialog", { name: "Delete this question set?" }).getByRole("button", { name: "Delete question set" }).click();
  const check = page.getByRole("button", { name: "Check deletion", exact: true });
  await expect(check).toBeFocused();
  await expectSetActionDisabled(setActionsHost(page), "Delete question set");
  await check.click();
  await expect(page.getByText("Question set deleted.", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: creator.name, exact: true })).toHaveCount(0);
  expect(deletes).toBe(1);
});

test("a pending mock template blocks saving and clearing the question draft", async ({ page, context }) => {
  const wire = individualQuestionFixture();
  await open(context, page, { wire, query: "provider=standalone&scopeType=tenant&tab=sets&set=creator" });
  await page.route(/\/api\/v1\/evals\/mock-tools$/, route =>
    route.fulfill({ json: [{ tool_id: "handbook-search", tool_name: "handbook_search", label: "Handbook search" }] }));
  let releaseTemplate!: () => void;
  const pending = new Promise<void>(resolve => { releaseTemplate = resolve; });
  await page.route(/\/api\/v1\/evals\/mock-tools\/handbook-search$/, async route => {
    await pending;
    await route.fulfill({ json: {
      tool_id: "handbook-search", tool_name: "handbook_search", contract_hash: "support-tool",
      response: { answer: "Open the handbook." }, is_mcp: false, output_schema: null,
    } });
  });

  await page.getByRole("button", { name: "Where is the handbook?", exact: true }).click();
  const drawer = page.getByRole("dialog", { name: "Question 1", exact: true });
  const answer = drawer.getByRole("textbox", { name: "Expected answer", exact: true });
  await answer.fill("Open it from the onboarding workspace.");
  const save = drawer.getByRole("button", { name: "Save question", exact: true });
  const clear = drawer.getByRole("button", { name: "Clear", exact: true });
  await expect(save).toBeEnabled();
  try {
    await drawer.getByRole("button", { name: "Add mocked response", exact: true }).click();
    await drawer.getByRole("combobox", { name: "Mocked tool", exact: true }).click();
    await page.getByRole("option", { name: "Handbook search", exact: true }).click();
    await drawer.getByRole("button", { name: "Load response template", exact: true }).click();
    await expect(save).toBeDisabled();
    await expect(clear).toBeDisabled();
    expect(wire.requests.filter(request => request.method === "PUT")).toHaveLength(0);
  } finally {
    releaseTemplate();
  }
  await drawer.getByRole("button", { name: "Use mock response", exact: true }).click();
  await expect(save).toBeEnabled();
  await save.click();
  await expect(drawer.getByText("Question saved.", { exact: true })).toBeVisible();
  expect(wire.sets.get(creator.id)!.questions[0]?.tool_mocks?.[0]?.tool_name).toBe("handbook_search");
});
