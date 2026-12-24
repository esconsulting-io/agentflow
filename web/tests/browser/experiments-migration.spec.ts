import {labFulfill} from './lab-sdk3-wire';
import {agentWire, artifactWire, knowledgeBaseWire, promptBlockWire, sdk3LabWire, toolWire} from '../fixtures/sdk3-contract.ts';
import { modelInfo } from "../fixtures/sdk/create";
import { instructionsBlock } from "../fixtures/sdk/instructions.ts";
import { expect, test } from "@playwright/test";
import type { BrowserContext, Locator, Page } from "@playwright/test";
import { productId } from "../fixtures/sdk-agents-api";
import { grantAccessToken, grantScope } from "./auth0-fixture";
import { connect } from "./sdk-workspace-fixture";
import { addExperimentAgent, experimentConfiguration, experimentsBreadcrumb, openRunManagement } from "./experiment-actions";
import { clickSettledClose } from './drawer-actions';

const path = "/lab/experiments";
const stamp = "2026-11-20T15:00:00Z";
const candidate = (id: string, name: string) => ({
  id, agent_id: id, display_name: name, name, kind: "agent", is_available: true, tool_count: 0,
});
const alpha = candidate("alpha", "Intake agent"), beta = candidate("beta", "Support agent");
const gamma = candidate("gamma", "Review agent");
const agents = [alpha, beta, gamma];
const reportRef = { artifact_id: "handoff-report", artifact_type: "report", title: "Handoff report" };
const fileRef = { artifact_id: "handoff-file", artifact_type: "saved_file", title: "Handoff notes" };
const handoffFile = artifactWire({ id: fileRef.artifact_id, artifact_type: fileRef.artifact_type, conversation_id: "new-lane-2",
  preview: { title: fileRef.title }, content: { file_id: "handoff-notes", name: "handoff.txt" } });
const handoffReport = artifactWire({ id: reportRef.artifact_id, artifact_type: "report", conversation_id: "new-lane-2",
  content: { title: reportRef.title, content: "Confirm the customer’s workspace before handoff." } });
const resultLane = {
  candidate_id: "alpha", conversation_id: "lane-alpha", message_id: "lane-message-1",
  content: "Saved intake answer.", observed: true, status: "completed",
};
const saved = {
  id: "saved", title: "Intake experiment", created_at: stamp, updated_at: stamp,
  candidates: [alpha], lanes: [{ candidate_id: "alpha", conversation_id: "lane-alpha" }],
  messages: [{ id: "message-1", prompt: "A saved prompt", created_at: stamp, lanes: [resultLane] }],
  read_only: false, evaluation_source: { run_id: "eval-run-17", attempt_id: "try-41" },
};
const proposal = {
  id: "proposal-1", title: "Use a consistent checklist", hypothesis: "A checklist makes the answer easier to follow.",
  expected_tradeoffs: "Less free-form explanation.", changes: [],
  effective_config: { runtime_overrides: { temperature: 0.3 }, selected_tools: ["checklist"], skills: null, artifacts: null,
    prompt_blocks: null, prompt_block_removals: null },
};
const shared = { ...saved, id: "shared", title: "Shared experiment", evaluation_source: null,
  auto: { mode: "auto", feedback: { text: "Improve consistency." }, attempt: { id: "attempt-1", status: "completed" },
    proposals: [{ proposal, status: "recommended", revision: 1 }] },
};
type Session = Omit<typeof saved, "evaluation_source"> & { evaluation_source: typeof saved.evaluation_source | null; auto?: typeof shared.auto; source_seed?: unknown };
const records = () => new Map<string, Session>([["saved", structuredClone(saved)], ["shared", structuredClone(shared)]]);
const sourceQuery = "provider=standalone&scopeType=tenant&source_conversation_id=original&source_assistant_part_id=reply&source_user_part_id=prompt&source_agent_id=alpha";
const savedSource = { source_conversation_id: "original", source_assistant_part_id: "reply", source_user_part_id: "prompt", source_agent_id: "alpha" };

async function fixture(context: BrowserContext, page: Page, detail?: string, query?: string, richRuns = false) {
  const sessions = records();
  const calls: { method: string; path: string; body: unknown; query: URLSearchParams; scope?: string }[] = [];
  let denyList = false, lostPromptResponse = false, deniedRun: string | null = null;
  let principal = "fixture-owner", failNextSuggestion = false, failOverride = false;
  let pausedSuggestion: { started: () => void; wait: Promise<void> } | null = null;
  const review = Promise.withResolvers<void>();
  const answers = new Map<string, { content: string; prompt: string; metadata?: unknown; unifiedEvents?: unknown; artifact_refs?: unknown }>();
  await page.route("**/api/agentflow/api/v1/**", async route => {
    const request = route.request(), method = request.method();
    const url = new URL(request.url()), api = url.pathname.split("/api/v1")[1] ?? "";
    const isLab = api.startsWith("/agent-lab"), info = /^\/conversations\/([^/]+)$/.exec(api);
    const chat = /^\/agents\/([^/]+)\/chat$/.exec(api);
    const timeline = /^\/conversations\/([^/]+)\/timeline$/.exec(api);
    if (api === "/models") {
      const model = modelInfo("openai/gpt-4.1-mini", { name: "GPT-4.1 Mini" });
      const reasoningModel = modelInfo("openai/gpt-5.4-mini", { name: "GPT-5.4 Mini" });
      await route.fulfill({ json: [
        { ...model, provider: "openai", capabilities: { ...model.capabilities, supported_sampling_parameters: ["temperature"] } },
        { ...reasoningModel, provider: "openai", supported_reasoning_efforts: ["low", "high"],
          capabilities: { ...reasoningModel.capabilities, supports_reasoning: true, supported_sampling_parameters: ["temperature"] } },
      ] });
      return;
    }
    if (api === "/settings") { await labFulfill(route,{ json: { tenant_name: "fixture-tenant", user_id: principal } }); return; }
    if (richRuns && api === "/conversations/new-lane-2/artifacts") { await route.fulfill({ json: [handoffReport, handoffFile] }); return; }
    if (richRuns && api === "/artifacts/handoff-report") { await route.fulfill({ json: handoffReport }); return; }
    if (richRuns && api === "/artifacts/handoff-file") { await route.fulfill({ json: handoffFile }); return; }
    if (richRuns && api === "/attachments/handoff-notes/download" && method === "GET" && url.searchParams.get("artifact_id") === fileRef.artifact_id) {
      await route.fulfill({ contentType: "text/plain", body: "Confirm workspace membership before the handoff." });
      return;
    }
    if (!isLab && !info && !chat && !timeline) { await route.fallback(); return; }
    const body = request.postData() ? request.postDataJSON() : null;
    calls.push({ method, path: api, body, query: url.searchParams, scope: request.headers()["x-agentflow-scope-id"] });
    const ok = (json: unknown) => labFulfill(route,{ json:sdk3LabWire(json) });
    if (api === "/agent-lab/seed") {
      const source = answers.get(url.searchParams.get("source_user_part_id") ?? "");
      await ok({ ...Object.fromEntries(url.searchParams), prompt: source?.prompt ?? "Original support question", response: source?.content ?? "Original support answer" }); return;
    }
    if (api === "/agent-lab/candidates") { await ok({ candidates: [...agents, { ...beta, id: "retired", is_available: false }] }); return; }
    if (api === "/agent-lab/sessions" && method === "GET") {
      if (denyList) { await labFulfill(route,{ status: 503, json: { detail: "Unavailable" } }); return; }
      const rows = [...sessions.values()].filter(item => item.id !== "shared").map(item => ({ ...item, messages: [] }));
      await ok({ sessions: rows, total: rows.length, limit: 25, offset: 0 }); return;
    }
    if (api === "/agent-lab/sessions" && method === "POST") {
      const value: Session = { ...saved, id: "created", title: body.title || "New experiment", evaluation_source: null,
        candidates: body.candidate_ids.map((id: string, index: number) => ({ ...agents.find(item => item.id === id)!, id: `slot-${index + 1}` })),
        lanes: body.candidate_ids.map((_id: string, index: number) => ({ candidate_id: `slot-${index + 1}`, conversation_id: `new-lane-${index + 1}` })),
        messages: [], ...(body.seed ? { source_seed: body.seed } : {}) };
      if (body.seed) value.messages = [{ id: "seed-turn", prompt: "Original support question", created_at: stamp,
        lanes: value.lanes.map((lane, index) => ({ ...resultLane, ...lane, message_id: `seed-response-${index}`,
          content: index === 0 ? "Original support answer" : "", observed: index === 0, status: index === 0 ? "completed" : "idle" })) }];
      sessions.set(value.id, value); await labFulfill(route,{ status: 201, json: value }); return;
    }
    if (api === "/agent-lab/sessions/created/candidates" && method === "POST") {
      const value = sessions.get("created")!;
      value.candidates.push({ ...beta, id: "slot-2" });
      value.lanes.push({ candidate_id: "slot-2", conversation_id: "new-lane-2" });
      await ok(value); return;
    }
    const recommendation = /^\/agent-lab\/sessions\/created\/recommendations(?:\/proposals\/proposal-1\/(approve|reject))?$/.exec(api);
    if (recommendation && method === "POST") {
      const value = sessions.get("created")!;
      if (!recommendation[1] && pausedSuggestion) {
        const paused = pausedSuggestion;
        pausedSuggestion = null;
        paused.started();
        await paused.wait;
        await route.abort(); return;
      }
      if (!recommendation[1] && failNextSuggestion) {
        failNextSuggestion = false;
        Object.assign(value, { auto: { mode: "auto", feedback: body.feedback,
          attempt: { id: "attempt-1", status: "failed", error: "Suggestion service unavailable" }, proposals: [] } });
        await ok(value); return;
      }
      const approved = recommendation[1] === "approve";
      if (approved) {
        value.candidates.push(Object.assign({ ...alpha, id: "slot-2" }, { runtime_overrides: proposal.effective_config.runtime_overrides }));
        value.lanes.push({ candidate_id: "slot-2", conversation_id: "new-lane-2" });
        value.messages[0].lanes.push(Object.assign({ ...resultLane, ...value.lanes[1], message_id: "suggestion-response",
          content: "", observed: false, status: "dispatch_pending" },
        { effective_config: proposal.effective_config, runtime_overrides: proposal.effective_config.runtime_overrides }));
      }
      Object.assign(value, { auto: { mode: "auto", feedback: { text: body?.feedback?.text ?? "Improve consistency." },
        attempt: { id: "attempt-1", status: "completed" },
        proposals: [{ proposal, status: approved ? "approved" : recommendation[1] === "reject" ? "rejected" : "recommended",
          revision: approved ? 2 : 1, approved_candidate_id: approved ? "slot-2" : null }] } });
      await ok(value); return;
    }
    const slot = /^\/agent-lab\/sessions\/created\/candidates\/([^/]+)(\/overrides)?$/.exec(api);
    if (slot && method !== "GET") {
      const value = sessions.get("created")!;
      const index = value.candidates.findIndex(candidate => candidate.id === slot[1]);
      if (slot[2] && failOverride) {
        failOverride = false;
        await labFulfill(route, { status: 400, json: { detail: "Run settings rejected once" } });
        return;
      }
      if (slot[2]) Object.assign(value.candidates[index], { runtime_overrides: body.runtime_overrides });
      else if (method === "DELETE") { value.candidates.splice(index, 1); value.lanes.splice(index, 1); }
      else value.candidates[index] = { ...alpha, id: slot[1] };
      await ok(value); return;
    }
    const retry = /^\/agent-lab\/sessions\/created\/messages\/([^/]+)\/responses\/([^/]+)$/.exec(api);
    if (retry && method === "PATCH") {
      const lane = sessions.get("created")!.messages.find(message => message.id === retry[1])!.lanes.find(item => item.candidate_id === retry[2])!;
      lane.message_id = body.message_id;
      lane.status = "dispatch_pending";
      await ok({ response:lane }); return;
    }
    if (api === "/agent-lab/sessions/created/messages" && method === "POST") {
      const value = sessions.get("created")!;
      const message = { id: "new-prompt", prompt: body.message, created_at: stamp, lanes: value.lanes.map(lane => ({
        ...lane, message_id: `request-${lane.candidate_id}`, content: "", observed: false, status: "dispatch_pending",
      })) };
      value.messages.push(message);
      if (lostPromptResponse) { await route.abort("connectionreset"); return; }
      await ok({ message }); return;
    }
    if (chat) {
      const value = sessions.get("created")!;
      const found = value.messages.flatMap(message => message.lanes).find(lane => lane.message_id === body.message_id &&
        lane.conversation_id === body.conversation_id);
      if (!found) { await labFulfill(route,{ status: 400, json: { detail: "Wrong saved lane identity" } }); return; }
      if (chat[1] === deniedRun) {
        found.status = "failed";
        await labFulfill(route,{ status: 503, json: { detail: "Model unavailable" } }); return;
      }
      const answer = `Authoritative answer from ${chat[1]}.`;
      if (richRuns && chat[1] === "gamma") await review.promise;
      const root = `root-${found.candidate_id}`;
      const baseEvent = { call_id: root, root_call_id: root, parent_call_id: null, call_type: "agent", conversation_id: body.conversation_id };
      const tool = { ...baseEvent, call_id: `lookup-${found.candidate_id}`, parent_call_id: root, call_type: "tool", call_name: "Workspace lookup" };
      const activity = chat[1] === "alpha" ? [
        { ...baseEvent, type: "delta", seq: 2, content: "**Check workspace access**\nThe workspace policy determines the handoff.", metadata: { content_type: "reasoning" } },
        { ...tool, type: "start", seq: 3, content: { input: { query: "workspace handoff" } } },
        { ...tool, type: "end", seq: 4, content: { result: "Workspace policy found." } },
        { ...baseEvent, type: "delta", seq: 5, content: "**Check the escalation path**\nThe workspace policy outlines the handoff.", metadata: { content_type: "reasoning" } },
      ] : chat[1] === "beta" ? [{
        ...baseEvent, type: "delta", seq: 2, content: { type: "artifact_result_delta", ...reportRef,
          conversation_id: body.conversation_id, content: (handoffReport as Record<string, unknown>).content },
      }] : [];
      const richEvents = [
        { ...baseEvent, type: "start", seq: 1, content: {} }, ...activity,
        { ...baseEvent, type: "delta", seq: 6, content: answer },
        { ...baseEvent, type: "end", seq: 7, content: { result: answer } },
      ];
      answers.set(found.message_id, { prompt: body.message, content: answer, ...(richRuns && {
        metadata: { root_call_id: root, ...(chat[1] === "alpha" ? {} : { cost: "0.00375" }) },
        unifiedEvents: richEvents, artifact_refs: chat[1] === "beta" ? [reportRef, fileRef] : [],
      }) });
      found.status = "completed";
      const events = richRuns ? richEvents : [{ type: "final_response", content: answer, message_id: body.message_id, conversation_id: body.conversation_id }];
      await labFulfill(route,{ contentType: "text/event-stream", body: events.map(event => `data: ${JSON.stringify(event)}\n\n`).join("") });
      return;
    }
    if (info || timeline) {
      const id = (info || timeline)![1];
      const created = sessions.get("created");
      const slot = created?.lanes.find(lane => lane.conversation_id === id);
      const conversation = { id, owner_user_id: "fixture-owner", access_level: id === "shared" ? "viewer" : "owner",
        agent_id: created?.candidates.find(candidate => candidate.id === slot?.candidate_id)?.agent_id ?? "alpha", origin_type: "agent_lab", created_at: stamp, updated_at: stamp,
        creation_scope: id === "lane-alpha" ? { status: "recorded", version: 1, path: [
          { provider: "standalone", scope_type: "product", scope_id: "historical", display_name: "Recorded product" },
        ] } : { status: "unknown" } };
      if (timeline) {
        const lanes = sessions.get("created")?.messages.flatMap(message => message.lanes).filter(lane => lane.conversation_id === id) ?? [];
        const messages = lanes.flatMap((lane, index) => {
          const answer = answers.get(lane.message_id);
          if (!answer) return [];
          return [
            { type: "message", id: lane.message_id, role: "user", content: answer.prompt, seq: index * 2 },
            { type: "message", id: `answer-${lane.message_id}`, role: "assistant", content: answer.content, seq: index * 2 + 1, request_user_part_id: lane.message_id,
              metadata: answer.metadata, unifiedEvents: answer.unifiedEvents, artifact_refs: answer.artifact_refs },
          ];
        });
        await ok({ conversation, messages }); return;
      }
      await ok(conversation); return;
    }
    const session = sessions.get(api.replace("/agent-lab/sessions/", ""));
    if (session) { await ok(session); return; }
    await labFulfill(route,{ status: 404, json: { detail: "Not found" } });
  });
  await connect(context, page, query, undefined, detail ? `${path}/${detail}` : path);
  return {
    calls, releaseReview: review.resolve, failNextOverride: () => { failOverride = true; }, failList: (fail: boolean) => { denyList = fail; },
    failSuggestion: () => { failNextSuggestion = true; },
    pauseSuggestion: () => {
      let signalStarted!: () => void, release!: () => void;
      const started = new Promise<void>(resolve => { signalStarted = resolve; });
      pausedSuggestion = { started: signalStarted, wait: new Promise<void>(resolve => { release = resolve; }) };
      return { started, release };
    },
    losePrompt: () => { lostPromptResponse = true; },
    failRun: (id: string | null) => { deniedRun = id; },
    changePrincipal: () => { principal = "unexpected-principal"; },
  };
}

test("sdk/lab.experiments.access.saved-session", async ({ context, page }) => {
  grantScope(context, "openid");
  const { calls } = await fixture(context, page, "shared");
  await expect(page.getByRole("heading", { name: "Shared experiment", exact: true })).toBeVisible();
  await expect(page.locator("acorn-composer")).toHaveCount(0);
  await expect(page.getByText("Saved intake answer.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Send", exact: true })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Shared experiment", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Review suggestions", exact: true }).click();
  await expect(page.getByRole("heading", { name: proposal.title, exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Use this configuration" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Generate suggestions" })).toHaveCount(0);
  await page.goto(`${path}/denied?provider=standalone&scopeType=tenant`);
  await expect(page.getByRole("heading", { name: "Experiment unavailable", exact: true })).toBeVisible();
  await expect(page.getByText("Saved intake answer.")).toHaveCount(0);
  expect(calls.filter(call => call.path.startsWith("/agent-lab")).every(call => !call.scope)).toBe(true);
});

test("sdk/lab.experiments.setup.create", async ({ context, page }) => {
  const { calls } = await fixture(context, page);
  await expect(page.getByRole("link", { name: "Intake experiment", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page.getByRole("heading", { name: "New experiment", exact: true })).toBeVisible();
  await expect(page.getByText("Compare configurations", { exact: true })).toBeVisible();
  await expect(page.getByText("Test consistency", { exact: true })).toBeVisible();
  await page.getByLabel("Name (optional)").fill("New intake comparison");
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page.getByRole("heading", { name: "New intake comparison", exact: true })).toBeVisible();
  await expect(page).toHaveURL(/\/lab\/experiments\/created/);
  expect(calls.find(call => call.path === "/agent-lab/sessions" && call.method === "POST")?.body)
    .toEqual({ candidate_ids: ["alpha"], title: "New intake comparison" });
  await page.reload();
  await expect(page.getByRole("heading", { name: "New intake comparison", exact: true })).toBeVisible();
});

test("sdk/lab.experiments.setup.configure-runs", async ({ context, page }) => {
  const { calls } = await fixture(context, page);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page.getByRole("heading", { name: "New experiment", exact: true })).toBeVisible();
  const drawer = await openRunManagement(page);
  await drawer.getByRole("button", { name: "Add comparison run", exact: true }).click();
  const editor = drawer.getByRole("region", { name: "Edit New comparison run", exact: true });
  await editor.getByRole("button", { name: "Agent", exact: true }).click();
  await page.getByRole("option", { name: "Support agent", exact: true }).click();
  await editor.getByRole("button", { name: "Add run", exact: true }).click();
  await expect(drawer.getByRole("list", { name: "Comparison runs" }).getByText("Run 2 · Support agent", { exact: true })).toBeVisible();
  expect(calls.find(call => call.path.endsWith("/created/candidates") && call.method === "POST")?.body)
    .toEqual({ candidate_id: "beta" });
  await drawer.getByRole("button", { name: "Edit Run 2 · Support agent", exact: true }).click();
  const replacement = drawer.getByRole("region", { name: "Edit Run 2 · Support agent", exact: true });
  await replacement.getByRole("button", { name: "Agent", exact: true }).click();
  await page.getByRole("option", { name: "Intake agent", exact: true }).click();
  await replacement.getByRole("button", { name: "Replace run", exact: true }).click();
  await expect(drawer.getByRole("list", { name: "Comparison runs" }).getByText("Run 2 · Intake agent", { exact: true })).toBeVisible();
  await expect.poll(() => calls.find(call => call.path.endsWith("/candidates/slot-2") && call.method === "PATCH")?.body)
    .toEqual({ candidate_id: "alpha" });
  await drawer.getByRole("button", { name: "Remove Run 2 · Intake agent", exact: true }).click();
  await expect(drawer.getByRole("list", { name: "Comparison runs" }).getByText("Run 2 · Intake agent", { exact: true })).toHaveCount(0);
  expect(calls.some(call => call.path.endsWith("/candidates/slot-2") && call.method === "DELETE")).toBe(true);
});

async function expectRecordedProductScope(page: Page) {
  await expect(page.getByText("Recorded product", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Open run for Intake agent", exact: true }).click();
  const drawer = page.getByRole("dialog", { name: "Intake agent", exact: true });
  await expect(drawer.getByText("Scope", { exact: true })).toBeVisible();
  await expect(drawer.getByText("Recorded product", { exact: true })).toBeVisible();
}

async function chooseRunModel(page: Page, picker: Locator, name: string) {
  await picker.click();
  await page.getByRole("menuitem", { name: /^Model:/ }).click();
  await page.getByRole("menuitemradio", { name, exact: true }).click();
}

async function chooseRunEffort(page: Page, picker: Locator, effort: string) {
  await picker.click();
  await page.getByRole("menuitem", { name: /^Effort:/ }).click();
  await page.getByRole("menuitemradio", { name: effort, exact: true }).click();
}

test("sdk/lab.experiments.setup.add-model-and-recover-settings", async ({ context, page }) => {
  const { calls, failNextOverride } = await fixture(context, page);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await page.getByRole("button", { name: "Add comparison agent", exact: true }).click();
  const editor = page.getByRole("region", { name: "Edit New comparison run", exact: true });
  await editor.getByRole("button", { name: "Comparison agent", exact: true }).click();
  await page.getByRole("option", { name: "Support agent", exact: true }).click();
  const apply = editor.getByRole("button", { name: "Apply agent", exact: true });
  await expect(editor.getByRole("button", { name: "Cancel", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Remove New comparison run", exact: true })).toHaveCount(0);
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 });
    const offset = await apply.evaluate(button => {
      const item = button.closest("acorn-item")!;
      const { borderRightWidth, paddingRight } = getComputedStyle(item);
      return item.getBoundingClientRect().right - parseFloat(borderRightWidth) - parseFloat(paddingRight) - button.getBoundingClientRect().right;
    });
    expect(Math.abs(offset)).toBeLessThanOrEqual(1);
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  const picker = editor.getByRole("button", { name: /^Model and reasoning/ });
  await chooseRunModel(page, picker, "GPT-5.4 Mini");
  await picker.click();
  await page.getByRole("menuitem", { name: /^Effort:/ }).click();
  await expect(page.getByRole("menuitemradio", { name: "Medium", exact: true })).toHaveCount(0);
  await page.getByRole("menuitemradio", { name: "High", exact: true }).click();
  await expect(picker).toHaveAccessibleName(/GPT-5.4 Mini.*High/i);
  await chooseRunModel(page, picker, "GPT-4.1 Mini");
  await picker.click();
  await expect(page.getByRole("menuitem", { name: /^Effort:/ })).toHaveCount(0);
  await picker.press("Escape");
  await chooseRunModel(page, picker, "GPT-5.4 Mini");
  await expect(picker).toHaveAccessibleName(/GPT-5.4 Mini.*Default/i);
  await chooseRunEffort(page, picker, "Low");
  await apply.click();
  await expect(page.getByText("GPT-5.4 Mini · Low reasoning", { exact: true })).toBeVisible();
  await page.getByText("Compare configurations", { exact: true }).click();
  await page.getByText("Compare agents", { exact: true }).click();
  const gear = page.getByRole("button", { name: "Configure Run 2", exact: true });
  await gear.click();
  const settings = page.getByRole("dialog", { name: "Run settings for Support agent", exact: true });
  const savedPicker = settings.getByRole("button", { name: /^Model and reasoning/ });
  await expect(savedPicker).toHaveAccessibleName(/GPT-5.4 Mini.*Low/i);
  await chooseRunEffort(page, savedPicker, "High");
  await settings.getByRole("textbox", { name: "Temperature", exact: true }).fill("0.45");
  await settings.getByRole("button", { name: "Save run settings", exact: true }).click();
  await expect(gear).toBeFocused();

  failNextOverride();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await page.getByRole("button", { name: "Retry setup", exact: true }).click();
  await expect(page).toHaveURL(/\/lab\/experiments\/created/);
  expect(calls.filter(call => call.path === "/agent-lab/sessions" && call.method === "POST").map(call => call.body))
    .toEqual([{ candidate_ids: ["alpha", "beta"] }]);
  expect(calls.filter(call => call.path.endsWith("/slot-2/overrides")).map(call => call.body))
    .toEqual(Array(2).fill({ runtime_overrides: { model: "openai/gpt-5.4-mini", temperature: 0.45, reasoning: { mode: "effort", effort: "high" } } }));

  await page.reload();
  await openRunManagement(page);
  await gear.click();
  await expect(savedPicker).toHaveAccessibleName(/GPT-5.4 Mini.*High/i);
  await expect(settings.getByRole("textbox", { name: "Temperature", exact: true })).toHaveValue("0.45");
});

test("sdk/lab.experiments.setup.add-configuration-for-same-agent", async ({ context, page }) => {
  const { calls } = await fixture(context, page);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await page.getByText("Compare configurations", { exact: true }).click();
  const baseline = page.getByRole("region", { name: "Agent configuration", exact: true });
  const comparisons = page.getByRole("region", { name: "Comparison configurations", exact: true });
  const rows = comparisons.getByRole("list", { name: "Comparison configurations", exact: true });
  const add = comparisons.getByRole("button", { name: "Add configuration", exact: true });
  const agentPicker = baseline.getByRole("button", { name: "Agent", exact: true });
  await expect(agentPicker).toHaveText("Intake agent");
  await expect(baseline.getByRole("listitem")).toHaveCount(0);
  const configureBaseline = baseline.getByRole("button", { name: "Configure Intake agent", exact: true });
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 });
    await expect.poll(async () => {
      const [picker, settings, nameLines] = await Promise.all([
        agentPicker.boundingBox(),
        configureBaseline.boundingBox(),
        agentPicker.getByText("Intake agent", { exact: true }).evaluate(label => {
          const range = document.createRange();
          range.selectNodeContents(label);
          return range.getClientRects().length;
        }),
      ]);
      return {
        gap: Math.round(settings!.x - picker!.x - picker!.width),
        centerOffset: Math.round(settings!.y + settings!.height / 2 - picker!.y - picker!.height / 2),
        nameLines,
      };
    }).toEqual({ gap: 8, centerOffset: 0, nameLines: 1 });
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  await configureBaseline.click();
  const baselineSettings = page.getByRole("dialog", { name: "Run settings for Intake agent" });
  await baselineSettings.getByRole("button", { name: "Close run settings", exact: true }).click();
  await expect(configureBaseline).toBeFocused();
  await expect(rows.getByRole("listitem")).toHaveCount(1);
  expect((await baseline.boundingBox())!.y).toBeLessThan((await comparisons.boundingBox())!.y);
  expect((await add.boundingBox())!.y).toBeGreaterThan((await rows.boundingBox())!.y);
  await add.click();
  await page.getByRole("region", { name: /Edit Run 3/ }).getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("button", { name: "Configure Run 3", exact: true })).toHaveCount(0);
  await add.click();
  const editor = page.getByRole("region", { name: /Edit Run 3/ });
  await chooseRunModel(page, editor.getByRole("button", { name: /^Model and reasoning/ }), "GPT-4.1 Mini");
  await editor.getByRole("button", { name: "Save configuration", exact: true }).click();
  await expect(rows.getByRole("listitem")).toHaveCount(2);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page).toHaveURL(/\/lab\/experiments\/created/);
  expect(calls.find(call => call.path === "/agent-lab/sessions" && call.method === "POST")?.body)
    .toEqual({ candidate_ids: ["alpha", "alpha", "alpha"] });
  expect(calls.find(call => call.path.endsWith("/slot-3/overrides"))?.body)
    .toEqual({ runtime_overrides: { model: "openai/gpt-4.1-mini" } });
});

test("sdk/lab.experiments.setup.keeps-picker-width-when-settings-wraps", async ({ context, page }) => {
  const name = "Enterprise Support and Escalation Agent";
  await fixture(context, page);
  await page.route("**/agent-lab/candidates*", route =>
    labFulfill(route, { json: sdk3LabWire({ candidates: [candidate("alpha", name), beta] }) }));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  const baseline = page.getByRole("region", { name: "Agent configuration", exact: true });
  const picker = baseline.getByRole("button", { name: "Baseline agent", exact: true });
  const settings = baseline.getByRole("button", { name: `Configure ${name}`, exact: true });
  await expect(picker).toHaveText(name);
  await expect.poll(async () => {
    const [agent, gear] = await Promise.all([picker.boundingBox(), settings.boundingBox()]);
    return Math.round(gear!.x - agent!.x - agent!.width);
  }).toBe(8);
  const desktop = (await picker.boundingBox())!;

  await page.setViewportSize({ width: Math.ceil(desktop.width) + 52, height: 900 });
  await expect.poll(async () => {
    const [agent, gear] = await Promise.all([picker.boundingBox(), settings.boundingBox()]);
    return {
      width: Math.round(agent!.width),
      settingsBelow: gear!.y >= agent!.y + agent!.height,
    };
  }).toEqual({ width: Math.round(desktop.width), settingsBelow: true });
  await settings.click();
  await expect(page.getByRole("dialog", { name: `Run settings for ${name}`, exact: true })).toBeVisible();
});

test("sdk/lab.experiments.compare.provenance", async ({ context, page }) => {
  await fixture(context, page, "saved");
  await expectRecordedProductScope(page);
});

test("sdk/lab.experiments.evaluation.open", async ({ context, page }) => {
  await fixture(context, page, "saved");
  const link = page.getByRole("link", { name: "View source evaluation", exact: true });
  await expect(link).toHaveAttribute("href", "/lab/evals?run=eval-run-17&answer=try-41");
});

test("sdk/lab.experiments.compare.recover", async ({ context, page }) => {
  const { failList } = await fixture(context, page);
  await expect(page.getByRole("link", { name: "Intake experiment", exact: true })).toBeVisible();
  failList(true);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Couldn’t load experiments", exact: true })).toBeVisible();
  await expect(page.getByText("A clearer onboarding answer", { exact: true })).toHaveCount(0);
  failList(false);
  await page.getByRole("button", { name: "Reload experiments", exact: true }).click();
  await expect(page.getByRole("link", { name: "Intake experiment", exact: true })).toBeVisible();
});

test("local/lab.experiments.compare.send", async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await labFulfill(route,{ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
  await page.goto(path);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page).toHaveURL(/\/lab\/experiments\/demo-/);
  await page.getByRole("textbox", { name: "Shared prompt", exact: true }).fill("Show the intake procedure");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByText("Show the intake procedure", { exact: true })).toBeVisible();
  await expect(page.getByText(/Simulated response/)).toBeVisible();
  await experimentsBreadcrumb(page).click();
  await page.getByRole("link", { name: "New experiment", exact: true }).click();
  await expect(page.getByText("Show the intake procedure", { exact: true })).toBeVisible();
});


async function createExperiment(page: Page) {
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page).toHaveURL(/\/lab\/experiments\/created/);
}

test("SDK settings compare authorized assignments, resolved model defaults and saved instructions", async ({ context, page }) => {
  grantScope(context, "openid");
  const { calls } = await fixture(context, page, "saved");
  await page.route(/\/api\/v1\/agents\/alpha(?:\/(tools|knowledge-bases|skills|artifact-types|guardrails|prompt-blocks))?(?:\?|$)/, async route => {
    const url = new URL(route.request().url());
    const endpoint = url.pathname.split("/alpha")[1];
    switch (endpoint) {
      case "":
        return route.fulfill({ json: agentWire({ id: "alpha", name: "Intake agent", llm_config: { model: "gpt-5.4-mini" } }, {}, [], true) });
      case "/tools":
        expect(url.searchParams.get("include_unavailable")).toBe("true");
        return route.fulfill({ json: [toolWire({ id: "lookup", name: "lookup_account", display_name: "Account lookup", description: "Find the account." }, true)] });
      case "/prompt-blocks":
        return route.fulfill({ json: {
          blocks: [promptBlockWire(instructionsBlock("## Role\nAsk about the intake request."))],
          catalog_revision: "test-catalog", available_inputs: [], available_categories: [],
          prompt_block_ids: ["instructions"], effective_prompt_block_ids: ["instructions"],
          configuration_source: "user", revision: 1, last_updated: stamp,
        } });
      default:
        return route.fulfill({ json: [] });
    }
  });
  await experimentConfiguration(page).click();
  const drawer = page.getByRole("dialog", { name: "Compare settings" });
  await expect(drawer.getByRole("row").filter({ hasText: /^Model/ })).toContainText(/gpt-5\.4[- ]mini/i);
  await drawer.getByRole("tab", { name: "Tools", exact: true }).click();
  await drawer.getByRole("button", { name: "Account lookup", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "Account lookup", exact: true })).toContainText("Find the account.");
  await clickSettledClose(page.getByRole("button", { name: "Close resource details" }));
  await drawer.getByRole("tab", { name: "Instructions", exact: true }).click();
  await expect(drawer.getByRole("table", { name: "Run instructions" })).toContainText("Ask about the intake request.");
  expect(calls.filter(call => call.path === "/agent-lab/sessions/saved").length).toBeGreaterThan(1);
});

test("agent headers stay visible in long settings comparisons after reload", async ({ context, page }, testInfo) => {
  await fixture(context, page);
  const names = ["Intake", "Support", "Review"];
  const resources = new Map(agents.map((agent, index) => [agent.id, Array.from({ length: 18 }, (_, item) => ({
    id: `${agent.id}-${item + 1}`, name: `${names[index]} workflow ${item + 1}`,
  }))]));
  await page.route(/\/api\/v1\/agents\/(alpha|beta|gamma)\/(tools|knowledge-bases)(?:\?|$)/, route => {
    const [id, type] = new URL(route.request().url()).pathname.split("/").slice(-2);
    const rows = resources.get(id)!;
    return route.fulfill({ json: type === "tools" ? rows.map(row => toolWire(row, true)) : rows.map(knowledgeBaseWire) });
  });
  const create = page.getByRole("button", { name: "Create experiment", exact: true });
  await create.click();
  await addExperimentAgent(page, "Support agent");
  await addExperimentAgent(page, "Review agent");
  await create.click();
  await expect(page).toHaveURL(/\/lab\/experiments\/created/);

  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 568 }]) {
    await page.setViewportSize(viewport);
    await page.reload();
    await experimentConfiguration(page).click();
    const drawer = page.getByRole("dialog", { name: "Compare settings", exact: true });
    for (const tab of ["Tools", "Knowledge bases"]) {
      await drawer.getByRole("tab", { name: tab, exact: true }).click();
      const scroller = drawer.getByRole("region", { name: `${tab} comparison`, exact: true });
      const headers = scroller.getByRole("columnheader");
      const reveal = drawer.getByRole("button", { name: `Show all columns for ${tab} assignments`, exact: true });
      await expect(headers.first()).toBeVisible();
      await expect(scroller.getByRole("rowheader")).toHaveCount(54);
      if (await reveal.isVisible()) await reveal.press("Enter");
      await expect(headers).toHaveText([tab, "Intake agent", "Support agent", "Review agent"]);
      const firstRow = scroller.getByRole("rowheader").first();
      await expect(firstRow).toBeInViewport();
      const headerTop = (await headers.first().boundingBox())!.y;
      await scroller.hover();
      await page.mouse.wheel(0, 500);
      await expect.poll(() => scroller.evaluate(element => element.scrollTop)).toBeGreaterThan(0);
      await expect(firstRow).not.toBeInViewport();
      await expect.poll(async () => Math.abs((await headers.first().boundingBox())!.y - headerTop))
        .toBeLessThanOrEqual(1);
      if (viewport.width === 390) {
        await page.mouse.wheel(500, 0);
        await expect.poll(() => scroller.evaluate(element => element.scrollLeft)).toBeGreaterThan(0);
      }
      await expect(headers.last()).toBeInViewport({ ratio: 0.8 });
      await expect(drawer.getByRole("searchbox", { name: `Search ${tab.toLowerCase()}` })).toBeInViewport();
      await page.screenshot({ path: testInfo.outputPath(`${tab}-${viewport.width}.png`), animations: "disabled" });
    }
  }
});

test("sdk/lab.experiment.prompt.submit", async ({ context, page }) => {
  const { calls, failRun } = await fixture(context, page);
  await createExperiment(page);
  const drawer = await openRunManagement(page);
  await drawer.getByRole("button", { name: "Add comparison run", exact: true }).click();
  await drawer.getByRole("button", { name: "Agent", exact: true }).click();
  await page.getByRole("option", { name: "Support agent", exact: true }).click();
  await page.getByRole("button", { name: "Add run", exact: true }).click();
  await expect(drawer.getByRole("button", { name: "Configure Run 2", exact: true })).toBeVisible();
  await clickSettledClose(drawer.getByRole("button", { name: "Close Compare settings", exact: true }));
  await expect(page.getByText("2 runs", { exact: true })).toBeVisible();
  failRun("beta");
  await page.getByRole("textbox", { name: "Shared prompt", exact: true }).fill("Check the new intake.");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
  await expect(page.getByText("Saved response failed", { exact: true })).toBeVisible();
  const sends = calls.filter(call => call.method === "POST" && call.path.endsWith("/chat"));
  expect(sends.map(call => [call.path, (call.body as { conversation_id: string }).conversation_id,
    (call.body as { message_id: string }).message_id]).sort()).toEqual([
      ["/agents/alpha/chat", "new-lane-1", "request-slot-1"],
      ["/agents/beta/chat", "new-lane-2", "request-slot-2"],
    ]);
  await page.reload();
  await expect(page.getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
  expect(calls.some(call => call.path === "/conversations/new-lane-1/timeline")).toBe(true);
  failRun(null);
  await page.getByRole("button", { name: "Retry run", exact: true }).click();
  await expect(page.getByText("Authoritative answer from beta.", { exact: true })).toBeVisible();
  await expect(page.getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
  const retry = calls.find(call => call.method === "PATCH" && call.path.endsWith("/new-prompt/responses/slot-2"));
  expect((retry?.body as { message_id: string }).message_id).toMatch(/^labretry_/);
  expect(calls.filter(call => call.path === "/agents/alpha/chat")).toHaveLength(1);
});

test("three agents run the same prompt concurrently and reopen with their activity after reload", async ({ context, page }, testInfo) => {
  const { calls, releaseReview } = await fixture(context, page, undefined, undefined, true);
  await page.setViewportSize({ width: 1440, height: 900 });
  const create = page.getByRole("button", { name: "Create experiment", exact: true });
  await create.click();
  await addExperimentAgent(page, "Support agent");
  await addExperimentAgent(page, "Review agent");
  await create.click();

  const prompt = "What should a teammate check before handing off an intake request?";
  const shared = page.getByRole("textbox", { name: "Shared prompt", exact: true });
  const turn = page.getByRole("article", { name: "Saved turn 1", exact: true });
  const intake = turn.getByRole("region", { name: /Intake agent$/ });
  const review = turn.getByRole("region", { name: /Review agent$/ });
  const send = page.getByRole("button", { name: "Send", exact: true });
  const activity = intake.getByRole("group", { name: "Check workspace access", exact: true })
    .or(intake.getByRole("group", { name: "Ran 1 step", exact: true }))
    .or(intake.getByRole("group", { name: "Check the escalation path", exact: true }));
  await shared.fill(prompt);
  await send.click();
  try {
    await expect.poll(() => calls.filter(call => call.method === "POST" && call.path.endsWith("/chat")).map(call => call.path).sort())
      .toEqual(["/agents/alpha/chat", "/agents/beta/chat", "/agents/gamma/chat"]);
    await expect(turn.getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
    await expect(turn.getByText("Authoritative answer from beta.", { exact: true })).toBeVisible();
    await expect(turn.getByText("Authoritative answer from gamma.", { exact: true })).toHaveCount(0);
    await expect(send).toBeDisabled();
    await expect(send).toHaveAttribute("aria-busy", "true");
    await expect(page.getByText("Working…", { exact: true })).toBeHidden();
    await expect(review.locator("acorn-loading-indicator")).toBeVisible();
    await expect(review.getByText("No response content.", { exact: true })).toBeHidden();
    await expect(activity).toHaveText([/Check workspace access/, /Ran 1 step/, /Check the escalation path/]);
  } finally {
    releaseReview();
  }
  await expect(turn.getByText("Authoritative answer from gamma.", { exact: true })).toBeVisible();
  await expect(shared).toHaveText("");
  await page.reload();

  await expect(experimentsBreadcrumb(page)).toBeVisible();
  await expect(page.getByRole("group", { name: "Shared experiment prompt" })).toHaveCount(1);
  await expect(turn.getByText(prompt, { exact: true })).toHaveCount(1);
  await expect(turn.getByRole("heading", { level: 3 })).toHaveText(["Intake agent", "Support agent", "Review agent"]);
  await expect(turn.getByText("Scope", { exact: true })).toHaveCount(0);
  for (const [name, agent] of [["Intake", "alpha"], ["Support", "beta"], ["Review", "gamma"]]) {
    const lane = turn.getByRole("region", { name: new RegExp(`${name} agent$`) });
    await expect(lane.getByText(`Authoritative answer from ${agent}.`, { exact: true })).toBeVisible();
  }
  const timelineReads = calls.filter(call => call.path.endsWith("/timeline"));
  expect(timelineReads.length).toBeGreaterThanOrEqual(3);
  expect(timelineReads.every(call => call.query.get("scope") === "visible")).toBe(true);
  const support = turn.getByRole("region", { name: /Support agent$/ });
  await expect(activity).toHaveText([/Check workspace access/, /Ran 1 step/, /Check the escalation path/]);
  await expect(intake.locator("acorn-reasoning-item")).toHaveCount(2);
  const openReport = support.getByRole("button", { name: "Open Handoff report", exact: true });
  await expect(openReport).toBeVisible();
  const answers = await turn.getByText(/^Authoritative answer from (alpha|beta|gamma)\.$/).evaluateAll(nodes =>
    nodes.map(node => node.getBoundingClientRect().top));
  expect(answers).toHaveLength(3);
  expect(Math.max(...answers) - Math.min(...answers)).toBeLessThan(1);
  const actions = await turn.getByRole("button", { name: "Create agent from this run", exact: true }).evaluateAll(nodes =>
    nodes.map(node => node.getBoundingClientRect().top));
  expect(actions).toHaveLength(3);
  expect(Math.max(...actions) - Math.min(...actions)).toBeLessThan(1);
  for (const name of ["Activity", "Artifacts"]) {
    const headings = turn.getByRole("heading", { name, exact: true });
    await expect(headings).toHaveCount(3);
    await expect.poll(async () => {
      const positions = await headings.evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().top));
      return Math.max(...positions) - Math.min(...positions);
    }).toBeLessThan(1);
  }
  await page.screenshot({ path: testInfo.outputPath("three-agent-experiment-after-reload.png"), animations: "disabled" });
  await openReport.click();
  const report = page.getByRole("dialog", { name: "Handoff report", exact: true });
  await expect(report.getByText("Confirm the customer’s workspace before handoff.", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(openReport).toBeFocused();

  const run = support.getByRole("button", { name: "Open run for Support agent" });
  await run.press("Enter");
  const transcript = page.getByRole("dialog", { name: "Support agent · Run 2" });
  await expect(transcript.getByText("Scope", { exact: true })).toHaveCount(0);
  await expect(transcript.getByRole("button", { name: "Open Handoff report", exact: true })).toBeVisible();
  const openNotes = transcript.getByRole("button", { name: "Open Handoff notes", exact: true });
  await openNotes.press("Enter");
  await expect(transcript.getByText("Confirm workspace membership before the handoff.", { exact: true })).toBeVisible();
  await transcript.getByRole("button", { name: "Close artifact", exact: true }).click();
  await expect(openNotes).toBeFocused();
  await clickSettledClose(transcript.getByRole("button", { name: "Close run", exact: true }));
  await expect(run).toBeFocused();
  await experimentConfiguration(page).click();
  await expect(page.getByRole("table", { name: "Run settings overview" }).getByRole("columnheader")).toHaveCount(4);
});

test("sdk/lab.experiments.compare.recover-saved-prompt", async ({ context, page }) => {
  const { calls, losePrompt } = await fixture(context, page);
  await createExperiment(page);
  losePrompt();
  const composer = page.getByRole("textbox", { name: "Shared prompt", exact: true });
  await composer.fill("Persist before dispatch.");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  const check = page.getByRole("button", { name: "Check saved state", exact: true });
  await expect(check).toBeVisible();
  await expect(page.getByRole("button", { name: "Send", exact: true })).toBeDisabled();
  await expect(composer).toHaveText("Persist before dispatch.");
  await check.click();
  await expect(composer).toHaveText("");
  await expect(page.getByText("Persist before dispatch.", { exact: true })).toBeVisible();
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/messages"))).toHaveLength(1);
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/chat"))).toHaveLength(0);
  await page.getByRole("button", { name: "Run candidate", exact: true }).click();
  await expect(page.getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/messages"))).toHaveLength(1);
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/chat"))).toHaveLength(1);
});

test("sdk/lab.experiments.access.hierarchy-coverage", async ({ context, page }) => {
  const { calls } = await fixture(context, page, undefined, `provider=standalone&scopeType=product&scopeId=${productId}`);
  await expect(page.getByRole("link", { name: "Intake experiment", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Create experiment", exact: true })).toBeDisabled();
  await expect(page.getByRole("paragraph").filter({ hasText: "New experiments and runs are available from the tenant workspace." })).toBeVisible();
  await page.getByRole("link", { name: "Intake experiment", exact: true }).click();
  await expectRecordedProductScope(page);
  expect(calls.every(call => !call.scope)).toBe(true);
});


test("sdk/lab.experiment.override.save-and-reset", async ({ context, page }) => {
  const { calls } = await fixture(context, page);
  await page.route("**/api/v1/agents/alpha", route => route.fulfill({
    json: agentWire({ id: "alpha", name: "Intake agent", llm_config: { model: "openai/gpt-5.4-mini" } }, {}, [], true),
  }));
  await createExperiment(page);
  const configure = page.getByRole("button", { name: "Configure Intake agent", exact: true });
  await openRunManagement(page);
  await configure.click();
  const reasoning = page.getByRole("button", { name: /^Model and reasoning/ });
  await expect(reasoning).toHaveAccessibleName(/Agent default/i);
  await chooseRunEffort(page, reasoning, "High");
  await page.getByRole("textbox", { name: "Temperature", exact: true }).fill("0.75");
  await page.getByRole("button", { name: "Save run settings", exact: true }).click();
  await expect(configure).toBeFocused();
  await page.reload();
  await openRunManagement(page);
  await configure.click();
  await expect(reasoning).toHaveAccessibleName(/High/i);
  await expect(page.getByRole("textbox", { name: "Temperature", exact: true })).toHaveValue("0.75");
  await page.getByRole("button", { name: "Reset run settings", exact: true }).click();
  await page.getByRole("button", { name: "Save run settings", exact: true }).click();
  await expect(configure).toBeFocused();
  expect(calls.filter(call => call.path.endsWith("/slot-1/overrides")).map(call => call.body))
    .toEqual([{ runtime_overrides: { temperature: 0.75, reasoning: { mode: "effort", effort: "high" } } }, { runtime_overrides: null }]);
});

test("sdk/lab.experiment.create.consistency", async ({ context, page }) => {
  const { calls } = await fixture(context, page);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await page.getByText("Test consistency", { exact: true }).click();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page.getByRole("group", { name: "Shared experiment prompt" }).getByText("3 runs", { exact: true })).toBeVisible();
  const created = calls.find(call => call.path === "/agent-lab/sessions" && call.method === "POST");
  expect(created?.body).toEqual({ candidate_ids: ["alpha", "alpha", "alpha"] });
});

test("sdk/lab.experiment.seed-from-response", async ({ context, page }) => {
  const { calls } = await fixture(context, page, undefined, sourceQuery);
  await expect(page.getByText("Original support answer", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Create experiment", exact: true })).toBeDisabled();
  await page.getByText("Choose settings myself", { exact: true }).click();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page.getByText("Original support answer", { exact: true })).toBeVisible();
  await expect(page).not.toHaveURL(/source_conversation_id/);
  expect(calls.find(call => call.path === "/agent-lab/sessions" && call.method === "POST")?.body).toEqual({
    candidate_ids: ["alpha", "alpha"], seed: savedSource,
  });
  await expect(page.getByRole("dialog", { name: "Run settings for Intake agent" })).toBeVisible();
  await page.getByRole("textbox", { name: "Temperature", exact: true }).fill("0.75");
  await page.getByRole("button", { name: "Save run settings", exact: true }).click();
  await page.getByRole("button", { name: "Run candidate", exact: true }).click();
  await expect(page.getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
  expect(calls.find(call => call.path === "/agents/alpha/chat")?.body).toMatchObject({
    message: "Original support question", temperature: 0.75,
  });
});


test("sdk/lab.experiments.access.principal-change-fails-closed", async ({ context, page }) => {
  const { calls, changePrincipal } = await fixture(context, page);
  await expect(page.getByRole("link", { name: "Intake experiment", exact: true })).toBeVisible();
  const reads = calls.length;
  changePrincipal();
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.getByRole("heading", { name: "Couldn’t load experiments", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Intake experiment", exact: true })).toHaveCount(0);
  expect(calls).toHaveLength(reads);
});


test("sdk/lab.experiment.mode.change defaults to suggestions and keeps the original answer", async ({ context, page }) => {
  const { calls } = await fixture(context, page, undefined, sourceQuery);
  const mode = page.getByRole("group", { name: "How would you like to improve this response?" });
  const assisted = mode.getByRole("radio", { name: "Have Lab suggest settings" });
  await expect(mode.getByRole("radio").first()).toHaveAccessibleName("Have Lab suggest settings");
  await expect(assisted).toBeChecked();
  const create = page.getByRole("button", { name: "Create experiment", exact: true });
  await page.getByRole("textbox", { name: "Additional context (optional)", exact: true }).fill("The intake team reviews these answers.");
  await expect(create).toBeDisabled();
  await page.getByRole("textbox", { name: "What would you like to be different about this response? (required)", exact: true }).fill("Improve consistency.");
  await create.click();
  await expect(page.getByRole("heading", { name: "Use a consistent checklist", exact: true })).toBeVisible();
  expect(calls.filter(call => call.path.endsWith("/chat"))).toHaveLength(0);
  await page.getByRole("button", { name: "Use this configuration", exact: true }).click();
  await expect(page.getByText("2 runs", { exact: true })).toBeVisible();
  const drawer = await openRunManagement(page);
  await page.getByRole("button", { name: "Configure Run 2", exact: true }).click();
  await page.getByRole("textbox", { name: "Temperature", exact: true }).fill("0.75");
  await page.getByRole("button", { name: "Save run settings", exact: true }).click();
  await clickSettledClose(drawer.getByRole("button", { name: "Close Compare settings", exact: true }));
  await page.getByRole("button", { name: "Run candidate", exact: true }).click();
  await expect(page.getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
  await expect(page.getByText("Original support answer", { exact: true })).toBeVisible();
  expect(calls.find(call => call.path === "/agents/alpha/chat")?.body).toMatchObject({
    temperature: 0.75, selected_tools: ["checklist"],
  });
  expect(calls.filter(call => call.path.endsWith("/created/recommendations")).map(call => call.body)).toEqual([
    { feedback: { text: "Improve consistency.\n\nThe intake team reviews these answers." } },
  ]);
  expect(calls.some(call => call.path.endsWith("/proposal-1/approve") && call.method === "POST")).toBe(true);
});

test("a failed suggestion request can be retried with edited feedback", async ({ context, page }) => {
  const { calls, failSuggestion } = await fixture(context, page, undefined, sourceQuery);
  failSuggestion();
  const goal = page.getByRole("textbox", { name: "What would you like to be different about this response? (required)" });
  const additionalContext = page.getByRole("textbox", { name: "Additional context (optional)" });
  await goal.fill("Improve consistency.");
  await additionalContext.fill("This context should be removed.");
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page.getByText("Suggestion service unavailable", { exact: true })).toBeVisible();
  await expect(additionalContext).toHaveValue("This context should be removed.");
  await additionalContext.clear();
  await goal.fill("Use a checklist.");
  await page.getByRole("button", { name: "Generate suggestions" }).click();
  await expect(page.getByRole("heading", { name: proposal.title })).toBeVisible();
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/created/recommendations")).map(call => call.body)).toEqual([
    { feedback: { text: "Improve consistency.\n\nThis context should be removed." } },
    { feedback: { text: "Use a checklist." } },
  ]);
});

test("returning to the experiment restores the goal without replaying a suggestion request", async ({ context, page }) => {
  const { calls, pauseSuggestion } = await fixture(context, page, undefined, sourceQuery);
  const pending = pauseSuggestion();
  const goal = page.getByRole("textbox", { name: "What would you like to be different about this response? (required)" });
  await goal.fill("Preserve the reasons for each recommendation.");
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  try {
    await pending.started;
    await page.goBack();
    await expect(page).toHaveURL(/source_conversation_id=original/);
  } finally {
    pending.release();
  }
  await page.goForward();
  await expect(goal).toHaveValue("Preserve the reasons for each recommendation.");
  await expect(page.getByRole("button", { name: "Generate suggestions", exact: true })).toBeEnabled();
  expect(calls.filter(call => call.method === "POST" && call.path.endsWith("/created/recommendations"))).toHaveLength(1);
});

test("browser Back restores the source answer and clears the other answer’s draft", async ({ context, page }) => {
  grantAccessToken(context, { scope: "agentflow:admin" });
  const { calls } = await fixture(context, page, undefined, sourceQuery);
  const preview = page.getByRole("region", { name: "Conversation preview" });
  await expect(preview.getByText("Original support answer", { exact: true })).toBeVisible();
  await page.getByText("Choose settings myself", { exact: true }).click();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "Run settings for Intake agent" })).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Run candidate", exact: true }).click();
  await page.getByRole("button", { name: "Start experiment from this answer" }).click();
  await expect(preview.getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
  await page.getByRole("textbox", { name: "What would you like to be different about this response? (required)" }).fill("Only for the second answer.");
  await page.goBack();
  await expect(page).toHaveURL(/source_conversation_id=original/);
  await expect(preview.getByText("Original support answer", { exact: true })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "What would you like to be different about this response? (required)" })).toHaveValue("");
  expect(calls.filter(call => call.path === "/agent-lab/sessions" && call.method === "POST")).toHaveLength(1);
});

test("a completed experiment answer opens the follow-up wizard and closing restores focus", async ({ context, page }) => {
  grantAccessToken(context, { scope: "agentflow:admin" });
  const { calls } = await fixture(context, page);
  await createExperiment(page);
  await page.getByRole("textbox", { name: "Shared prompt", exact: true }).fill("Explain our intake.");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  const launcher = page.getByRole("button", { name: "Start experiment from this answer" });
  await launcher.click();
  await expect(page.getByRole("heading", { name: "Create experiment from this answer" })).toBeVisible();
  await expect(page.getByRole("radio", { name: "Choose settings myself" })).toBeEnabled();
  await expect(page.getByRole("region", { name: "Conversation preview" }).getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
  expect(Object.fromEntries(calls.find(call => call.path === "/agent-lab/seed" && call.method === "GET")!.query)).toEqual({
    source_conversation_id: "new-lane-1", source_assistant_part_id: "answer-request-slot-1",
    source_user_part_id: "request-slot-1", source_agent_id: "alpha",
  });
  await page.getByRole("button", { name: "Close setup", exact: true }).click();
  await expect(launcher).toBeFocused();
  await expect(page.getByText("Authoritative answer from alpha.", { exact: true })).toBeVisible();
  expect(calls.filter(call => call.path === "/agent-lab/sessions" && call.method === "POST")).toHaveLength(1);
});
