import { observeChatStream } from "./chat-stream";
import { expect, test } from "@playwright/test";

test("Stop cancels the same Core run and the saved conversation becomes inactive", async ({ page, request }) => {
  const origin = process.env.AGENTFLOW_LOCAL_SCRIPTED_PROVIDER_URL;
  const live = process.env.AGENTFLOW_LOCAL_LIVE_PROVIDER === "1";
  test.skip(!origin && !live, "Requires a scripted provider or opt-in live inference.");
  if (live) expect(origin, "Live checks require a real model provider").toBeFalsy();
  const marker = "CANCEL_" + Date.now();
  let prompt = "Immediately begin a numbered list of 200 vegetables and describe each in a sentence. Use no tools.";
  if (origin) {
    const provider = new URL(origin);
    expect(provider.protocol).toBe("http:");
    expect(["127.0.0.1", "localhost", "[::1]"]).toContain(provider.hostname);
    const script = await request.post(new URL("/__e2e/scripts", provider).href, { data: { token: marker, steps: [{ text: "This long response should be cancelled before it finishes. ".repeat(10), chunks: 60, delay: 0.5 }] } });
    expect(script.ok()).toBe(true);
    prompt = "STACK_E2E_SCRIPT " + marker;
  }
  const stream = live ? await observeChatStream(page, "first-text") : undefined;
  await page.goto("/");
  await page.getByRole("button", { name: "New conversation", exact: true }).and(page.locator('[data-action="create"]')).click();
  await page.getByRole("textbox", {name:"Message",exact:true}).fill(prompt);
  const sent = page.waitForRequest(req=>req.method()==="POST" && /\/agents\/[^/]+\/chat$/.test(new URL(req.url()).pathname));
  await page.getByRole("button", {name:"Send",exact:true}).click();
  const turn = (await sent).postDataJSON();
  expect(turn.conversation_id).toMatch(/^conv_/);
  const path = "/api/agentflow/api/v1/conversations/" + encodeURIComponent(turn.conversation_id);
  try {
    await expect.poll(async ()=>(await (await request.get(path)).json()).has_active_generation).toBe(true);
    if (stream) expect(await stream.captured, "The provider must emit text before Stop").not.toBe("");
    const receipt = page.waitForResponse(res=>res.request().method()==="POST" && /\/runs\/[^/]+\/cancel$/.test(new URL(res.url()).pathname));
    await page.getByRole("button",{name:"Stop response",exact:true}).click();
    const response = await receipt;
    expect(response.ok()).toBe(true);
    const acknowledgement = await response.json();
    expect(acknowledgement.success).toBe(true);
    expect(acknowledgement.run_id).toBe(new URL(response.url()).pathname.split("/").at(-2));
    const runs = await (await request.get(path + "/runs")).json();
    expect(runs.runs).toEqual(expect.arrayContaining([expect.objectContaining({ id: acknowledgement.run_id, message_id: turn.message_id })]));
    await expect.poll(async ()=>(await (await request.get(path)).json()).has_active_generation,{timeout:30000}).toBe(false);
    await expect(page.getByRole("button",{name:"Stop response",exact:true})).toBeHidden();
    if (live) {
      const followUp = page.waitForRequest(req => req.method() === "POST" && /\/agents\/[^/]+\/chat$/.test(new URL(req.url()).pathname));
      await page.getByRole("textbox", {name:"Message",exact:true}).fill(`Reply with exactly ${marker}. No tools or other text.`);
      await page.getByRole("button", {name:"Send",exact:true}).click();
      expect((await followUp).postDataJSON().conversation_id).toBe(turn.conversation_id);
      await expect(page.getByText(marker, {exact:true})).toBeVisible({timeout: 60_000});
    }
  } finally {
    expect((await request.delete(path)).ok()).toBe(true);
  }
});
