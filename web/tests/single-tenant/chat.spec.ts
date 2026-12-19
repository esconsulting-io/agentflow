import { observeChatStream } from "./chat-stream";
import { expect, test } from "@playwright/test";

test("fresh local entry streams a chat and reopens its persisted history without auth or scopes", async ({ page, request }, testInfo) => {
  const api = "/api/agentflow/api/v1";
  const ready = await request.get("/api/agentflow/ready");
  expect(ready.status(), "Run `make local` in Core and configure a model provider before this connected check").toBe(200);
  expect((await ready.json()).ready).toBe(true);
  const config = await (await request.get("/api/runtime-config")).json();
  expect(config.mode).toBe("local");
  const requests: { path: string; authorization?: string; identityHeaders: string[] }[] = [];
  page.on("request", incoming => {
    if (!incoming.url().includes("/api/agentflow/")) return;
    const headers = incoming.headers();
    requests.push({ path: new URL(incoming.url()).pathname, authorization: headers.authorization,
      identityHeaders: Object.keys(headers).filter(name => name.startsWith("x-agentflow-") || name.startsWith("snc-")) });
  });
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  let conversation: string | undefined;
  const marker = `LOCAL_CHAT_${Date.now()}`;
  const live = process.env.AGENTFLOW_LOCAL_LIVE_PROVIDER === "1";
  const scripted = process.env.AGENTFLOW_LOCAL_SCRIPTED_PROVIDER === "1";
  if (live) expect(scripted, "Live checks require a real model provider").toBe(false);
  const prompt = scripted ? `STACK_E2E_ECHO ${marker}` : `Reply with exactly ${marker} and nothing else. Do not use tools.`;
  const expectedReply = scripted ? `STACK_E2E_REPLY ${marker}` : marker;
  const { captured } = await observeChatStream(page, "end");
  try {
    await page.goto("/");
    await expect(page).toHaveURL(/\/chat$/);
    await expect(page.getByRole("button", { name: /^(Sign in|Sign out|Change tenant|Change workspace)$/ })).toHaveCount(0);
    await page.getByRole("button", { name: "New conversation", exact: true }).and(page.locator('[data-action="create"]')).click();
    const editor = page.getByRole("textbox", { name: "Message", exact: true });
    await expect(editor).toBeVisible();
    await editor.fill(prompt);
    const streaming = page.waitForResponse(response => response.request().method() === "POST" && /\/agents\/[^/]+\/chat$/.test(new URL(response.url()).pathname));
    await page.getByRole("button", { name: "Send", exact: true }).click();
    const stream = await streaming;
    expect(stream.status()).toBe(200);
    const events = (await captured).split(/\r?\n/).filter(line => line.startsWith("data:")).map(line => JSON.parse(line.slice(5)));
    conversation = events.find(event => event.type === "stream_accepted")?.content.conversation_id;
    expect(conversation).toMatch(/^conv_/);
    const completed = events.findLast(event => event.type === "end")?.content;
    const failure = events.find(event => event.type === "error");
    const eventTypes = events.map(event => event.type);
    const failureCode = failure?.content?.code ?? failure?.content?.error_type;
    expect(completed?.success, `Core stream events: ${eventTypes.join(", ")}${failureCode ? ` (${failureCode})` : ""}`).toBe(true);
    expect(completed?.result.trim()).toBe(expectedReply);
    expect(completed?.llm_calls).toBeGreaterThan(0);
    if (live) {
      const text = events.filter(event => event.type === "delta" && !event.parent_call_id &&
        event.metadata?.content_type !== "reasoning" && typeof event.content === "string")
        .map(event => event.content).join("");
      expect(text.trim()).toBe(expectedReply);
    }
    await expect(page.getByText(expectedReply, { exact: true })).toBeVisible();
    const title = `Local setup check ${marker}`;
    const renamed = await request.patch(`${api}/conversations/${conversation}`, { data: { title } });
    expect(renamed.status()).toBe(200);
    await page.reload();
    await page.getByRole("list", { name: "Conversations", exact: true }).getByRole("button", { name: title, exact: true }).click();
    await expect(page.getByText(expectedReply, { exact: true })).toBeVisible();
    if (live) {
      await editor.fill("Repeat only the exact code you replied with in your previous message.");
      const followUp = page.waitForRequest(req => req.method() === "POST" && /\/agents\/[^/]+\/chat$/.test(new URL(req.url()).pathname));
      await page.getByRole("button", { name: "Send", exact: true }).click();
      expect((await followUp).postDataJSON().conversation_id).toBe(conversation);
      await expect(page.getByText(expectedReply, { exact: true })).toHaveCount(2, { timeout: 60_000 });
      await expect(page.getByRole("button", { name: "Stop response", exact: true })).toBeHidden();
    }
    await page.screenshot({ path: testInfo.outputPath("local-chat-restored.png"), fullPage: true });
    await page.goto("/configuration/agents");
    await expect(page.getByRole("table", { name: "Agents", exact: true })).toBeVisible();
    await expect(page.getByRole("columnheader", { name: "Availability scope", exact: true })).toHaveCount(0);
    await expect(page.getByRole("columnheader", { name: "Created in", exact: true })).toHaveCount(0);
    await page.goto("/configuration/skills");
    await expect(page.getByRole("table", { name: "Skills", exact: true })).toBeVisible();
    expect(errors).toEqual([]);
    expect(requests.filter(item => /\/standalone\/|\/scopes\/(?:providers|options|resolve)(?:\/|$)/.test(item.path))).toEqual([]);
    expect(requests.filter(item => item.authorization || item.identityHeaders.length)).toEqual([]);
  } finally {
    if (conversation) expect((await request.delete(`${api}/conversations/${conversation}`)).status()).toBe(204);
  }
});
