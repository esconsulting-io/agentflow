import {labFulfill} from './lab-sdk3-wire';
import {sdk3LabWire} from '../fixtures/sdk3-contract.ts';
import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { hierarchy } from "../fixtures/sdk-scope-directory";
import { grantAccessToken } from "./auth0-fixture";
import { connect } from "./sdk-workspace-fixture";

const tenant = "handoff-tenant";
const principal = "afp:v1:human:YXV0aDA:aXNzdWVy:dmlld2Vy";
const title = "Reviewing a workspace invitation";
const prompt = "How do I invite someone to the workspace?";
const response = "Open workspace settings, choose Members, and select Invite member.";
const stamp = "2026-11-18T16:00:00Z";
const experimentId = "seeded-invite-comparison";
const experimentName = "Compare invitation answers";
const seed = {
  source_conversation_id: "invitation-chat",
  source_assistant_part_id: "invitation-reply",
  source_user_part_id: "invitation-question",
  source_agent_id: "support-guide",
};
const candidate = {
  id: seed.source_agent_id, agent_id: seed.source_agent_id, name: "Support guide", display_name: "Support guide",
  kind: "agent", is_available: true, tool_count: 0,
};
const source = {
  id: seed.source_conversation_id, title, owner_user_id: principal, agent_id: candidate.id, agent_display_name: candidate.name,
  origin_type: "user_chat", created_at: stamp, updated_at: stamp, is_active: true,
  feedback_summary: { positive: true, negative: false }, creation_scope: { status: "unknown" }, metadata: {},
};
const experiment = {
  id: experimentId, title: experimentName, created_at: stamp, updated_at: stamp, read_only: false,
  source_seed: seed, candidates: [{ ...candidate, id: "baseline-slot" }, { ...candidate, id: "variant-slot" }],
  lanes: [{ candidate_id: "baseline-slot", conversation_id: "invitation-lane" }, { candidate_id: "variant-slot", conversation_id: "invitation-variant" }],
  messages: [{
    id: "source-turn", prompt, created_at: stamp,
    lanes: [
      { candidate_id: "baseline-slot", conversation_id: "invitation-lane", message_id: "saved-invitation-reply", content: response, observed: true, status: "completed" },
      { candidate_id: "variant-slot", conversation_id: "invitation-variant", message_id: "variant-reply", content: "", observed: false, status: "idle" },
    ],
  }],
};

async function openExplorer(context: BrowserContext, page: Page, scope: string, sourceResponse = response) {
  const calls: { method: string; path: string; url: URL; headers: Headers; body: unknown }[] = [];
  let saved = false;
  grantAccessToken(context, { scope: "agentflow:admin" });
  await connect(context, page, scope + "&feedback=positive&keep=handoff", api => {
    hierarchy(api);
    const selectedScopeId = new URLSearchParams(scope).get("scopeId");
    const fallback = api.fetcher;
    const json=(value:unknown,init?:ResponseInit)=>Response.json(sdk3LabWire(value),init);
    api.fetcher = async (input, init) => {
      const url = new URL(String(input)), path = url.pathname.split("/api/v1")[1]!;
      const method = init?.method ?? "GET";
      const headers = new Headers(init?.headers);
      const body = init?.body ? JSON.parse(String(init.body)) : null;
      if (path !== "/settings" && !/^\/(conversations|conversation-topics|agent-lab)(?:\/|$)/.test(path)) return fallback(input, init);
      calls.push({ method, path, url, headers, body });
      if (!headers.get("authorization")?.startsWith("Bearer ")) return json({ detail: "Sign in required" }, { status: 401 });
      const expectedScopeId = path === "/conversations" || path.endsWith("/timeline") ? selectedScopeId : null;
      if (headers.get("x-agentflow-scope-id") !== expectedScopeId) {
        return json({ detail: "Incorrect selected scope for this read" }, { status: 400 });
      }
      if (path === "/settings") return json({ tenant_name: tenant, user_id: principal, settings: {} });
      if (path === "/conversation-topics") return json({ topics: [] });
      if (path === "/conversation-topics/assignments") return json({ [source.id]: [] });
      if (path === "/conversations" && url.searchParams.get("scope") === "tenant" && url.searchParams.get("feedback") === "positive") {
        return json({ conversations: [source], total: 1, limit: 50, offset: 0, has_more: false });
      }
      if (path === `/conversations/${source.id}/timeline` && url.searchParams.get("scope") === "tenant") {
        return json({
          conversation: source, markers: [],
          messages: [
            { role: "user", id: seed.source_user_part_id, content: prompt, timestamp: stamp },
            { role: "assistant", id: seed.source_assistant_part_id, content: sourceResponse, request_user_part_id: seed.source_user_part_id, feedback: "thumbs_up", status: "completed", timestamp: stamp },
          ],
        });
      }
      if (path === "/agent-lab/seed") {
        const matching = Object.entries(seed).every(([field, value]) => url.searchParams.get(field) === value);
        return matching ? Response.json({ ...seed, prompt, response: sourceResponse }) : Response.json({ detail: "Seed mismatch" }, { status: 422 });
      }
      if (path === "/agent-lab/candidates") return json({ candidates: [candidate] });
      if (path === "/agent-lab/sessions" && method === "GET") return json({ sessions: saved ? [experiment] : [], total: saved ? 1 : 0, limit: 25, offset: 0 });
      if (path === "/agent-lab/sessions" && method === "POST") {
        if (!Object.entries(seed).every(([field, value]) => body?.seed?.[field] === value) ||
          JSON.stringify(body?.candidate_ids) !== JSON.stringify([candidate.id, candidate.id]) || body?.title !== experimentName) {
          return json({ detail: "Seed write mismatch" }, { status: 422 });
        }
        if (saved) return json({ detail: "Duplicate creation" }, { status: 409 });
        saved = true;
        return json(structuredClone(experiment), { status: 201 });
      }
      if (path === `/agent-lab/sessions/${experimentId}` && saved) return json(structuredClone(experiment));
      if ([`/conversations/${experimentId}`, "/conversations/invitation-lane", "/conversations/invitation-variant"].includes(path) && saved) {
        return json({
          ...source, id: path.split("/").at(-1), origin_type: "agent_lab", access_level: "owner",
        });
      }
      return json({ detail: "No synthetic fixture for this endpoint" }, { status: 404 });
    };
  }, "/lab/explorer");
  await page.getByRole("link", { name: title, exact: true }).click({ timeout: 15_000 });
  await expect(page.getByText(sourceResponse, { exact: true })).toBeVisible();
  return calls;
}

test("Explorer response seeds and saves an Experiment through the integrated UI", async ({ context, page }) => {
  const calls = await openExplorer(context, page, "provider=standalone&scopeType=tenant");
  const outgoing = page.getByRole("link", { name: "Test in Agent Lab", exact: true });
  await outgoing.press("Enter");
  const checks = (url: URL) => url.pathname === "/lab/experiments" &&
    url.searchParams.get("source_chat_surface") === "explorer" && url.searchParams.get("keep") === "handoff" &&
    Object.entries(seed).every(([field, value]) => url.searchParams.get(field) === value);
  await expect(page).toHaveURL(checks);
  await expect(page.getByRole("heading", { name: "Create experiment from this answer", exact: true })).toBeVisible();
  const preview = page.getByRole("region", { name: "Conversation preview" });
  await expect(preview.getByText(prompt, { exact: true })).toBeVisible();
  await expect(preview.getByText(response, { exact: true })).toBeVisible();
  await expect(preview.getByText("Read full answer", { exact: true })).toHaveCount(0);
  await expect(preview.getByText(candidate.name, { exact: true })).toBeVisible();
  expect(calls.find(call => call.path === "/agent-lab/seed")?.url.searchParams.get("source_assistant_part_id"))
    .toBe(seed.source_assistant_part_id);
  expect(calls.filter(call => call.path === "/agent-lab/sessions" && call.method === "POST")).toHaveLength(0);

  await page.goBack();
  await expect(page.getByRole("heading", { name: title, exact: true })).toBeVisible();
  await expect(page).toHaveURL(url => url.searchParams.get("feedback") === "positive" && url.searchParams.get("keep") === "handoff");
  await page.goForward();
  await expect(page.getByRole("heading", { name: "Create experiment from this answer", exact: true })).toBeVisible();
  await page.getByText("Choose settings myself", { exact: true }).click();
  await page.getByLabel("Name (optional)").fill(experimentName);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await expect(page).toHaveURL(url => url.pathname === "/lab/experiments/" + experimentId && !url.searchParams.has("source_conversation_id"));
  const settings = page.getByRole("dialog", { name: "Run settings for Support guide" });
  await expect(settings).toBeVisible();
  await settings.getByRole("button", { name: "Close run settings" }).click();
  await expect(page.getByRole("heading", { name: experimentName, exact: true })).toBeVisible();
  await expect(page.getByText(response, { exact: true })).toBeVisible();
  expect(calls.filter(call => call.path === "/agent-lab/sessions" && call.method === "POST").map(call => call.body))
    .toEqual([{ candidate_ids: [candidate.id, candidate.id], title: experimentName, seed }]);
  expect(calls.some(call => call.path === `/agent-lab/sessions/${experimentId}` && call.method === "GET")).toBe(true);
  await page.reload();
  await expect(page.getByRole("heading", { name: experimentName, exact: true })).toBeVisible();
  await expect(page.getByText(response, { exact: true })).toBeVisible();
});

test("a long saved answer scrolls beside setup on wide screens and stacks on phones", async ({ context, page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const tail = "The invitation stays pending until the recipient accepts it.";
  const longAnswer = [
    response,
    ...Array.from({ length: 24 }, (_, index) =>
      `Step ${index + 1}. Assign the minimum role they need. Review the default project access, especially when onboarding a contractor or someone from a partner organization.`),
    tail,
  ].join("\n\n");
  await openExplorer(context, page, "provider=standalone&scopeType=tenant", longAnswer);
  await page.getByRole("link", { name: "Test in Agent Lab", exact: true }).click();
  const wizard = page.getByRole("heading", { name: "Create experiment from this answer" });
  const preview = page.getByRole("region", { name: "Conversation preview" });
  const previewHeading = preview.getByRole("heading", { name: "Conversation preview" });
  const disclosure = preview.locator("summary").filter({ hasText: "Read full answer" });
  const fullAnswer = preview.getByText(tail, { exact: false });
  const create = page.getByRole("button", { name: "Create experiment", exact: true });
  await expect(disclosure).toBeVisible();
  await expect(fullAnswer).toBeHidden();
  const wizardAtStart = (await wizard.boundingBox())!;
  const previewAtStart = (await previewHeading.boundingBox())!;
  expect(wizardAtStart.x + wizardAtStart.width).toBeLessThanOrEqual(previewAtStart.x);
  expect(wizardAtStart.y).toBe(previewAtStart.y);
  await disclosure.press("Enter");
  await expect(fullAnswer).toBeVisible();
  await disclosure.hover();
  await page.mouse.wheel(0, 700);
  await expect.poll(async () => (await previewHeading.boundingBox())!.y).toBeLessThan(previewAtStart.y);
  expect((await wizard.boundingBox())!.y).toBe(wizardAtStart.y);
  await expect(create).toBeInViewport();
  await disclosure.press("Enter");
  await expect(fullAnswer).toBeHidden();

  await expect(page.getByRole("radio", { name: "Have Lab suggest settings" })).toBeChecked();
  await page.setViewportSize({ width: 390, height: 844 });
  const wizardOnPhone = (await wizard.boundingBox())!;
  const previewOnPhone = (await previewHeading.boundingBox())!;
  expect(previewOnPhone.x).toBe(wizardOnPhone.x);
  expect(previewOnPhone.y).toBeGreaterThan(wizardOnPhone.y);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await disclosure.scrollIntoViewIfNeeded();
  await expect(previewHeading).toBeInViewport();
  await expect(disclosure).toBeInViewport();
  await disclosure.press("Enter");
  await expect(fullAnswer).toBeVisible();
  await expect(create).toBeInViewport();
  await disclosure.press("Enter");
  await expect(fullAnswer).toBeHidden();
  await expect(disclosure).toBeFocused();
});

test("Explorer asks before continuing a seeded Experiment in the tenant workspace", async ({ context, page }) => {
  await page.setViewportSize({ width: 360, height: 640 });
  const calls = await openExplorer(context, page, "provider=standalone&scopeType=division&scopeId=division-support");
  const outgoing = page.getByRole("link", { name: "Test in Agent Lab", exact: true });
  await outgoing.click();
  await expect(page.getByRole("heading", { name: "Continue from the tenant workspace", exact: true })).toBeVisible({ timeout: 8_000 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
  expect(calls.some(call => call.path === "/agent-lab/seed")).toBe(false);
  await page.getByRole("link", { name: "Back to conversation", exact: true }).click();
  await expect(page.getByRole("heading", { name: title, exact: true })).toBeVisible();
  await expect(page).toHaveURL(url => url.searchParams.get("scopeId") === "division-support" && url.searchParams.get("feedback") === "positive");

  await outgoing.click();
  await page.getByRole("link", { name: "Open tenant workspace", exact: true }).click();
  await expect(page).toHaveURL(url => url.pathname === "/lab/experiments" && url.searchParams.get("scopeType") === "tenant" && !url.searchParams.has("scopeId"));
  await expect(page.getByRole("region", { name: "Conversation preview" })).toBeVisible();
  expect(calls.some(call => call.path === "/agent-lab/seed")).toBe(true);
  expect(calls.filter(call => call.path === "/agent-lab/sessions" && call.method === "POST")).toHaveLength(0);
});
