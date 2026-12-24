import { expect, test } from "@playwright/test";

test("author, refine and use a new artifact type across real conversations", async ({ page, request }) => {
  test.skip(process.env.AGENTFLOW_LOCAL_LIVE_ARTIFACT !== "1", "Opt in to real model calls and catalog writes");
  test.setTimeout(240_000);
  const api = "/api/agentflow/api/v1";
  const label = `Handoff Brief ${Date.now()}`;
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const message = page.getByRole("textbox", { name: "Message", exact: true });
  const draft = page.locator('acorn-panel[label="Artifact draft"]');
  const chat = () => page.waitForResponse(r => r.request().method() === "POST" && r.url().endsWith("/chat"));
  await page.goto("/configuration/artifacts");
  await button("New artifact").click();
  await page.getByRole("textbox", {name:"Name (required)", exact:true}).fill(label);
  await page.getByRole("textbox", {name:"Description (required)", exact:true}).fill(
    "Read-only handoff card with a project name and owner as labeled text. Use Cedar and Ava as examples. No forms."
  );
  const first = chat();
  await button("Open artifact design chat").click();
  const author = (await first).request().postDataJSON().conversation_id;
  await button("Open artifact draft").click({ timeout: 90_000 });
  await expect(draft).toContainText("Cedar");
  const [original] = await (await request.get(`${api}/conversations/${author}/artifacts`)).json();
  await message.fill("Revise this same draft. Keep both fields and add a read-only Next step text value bound to next_step. Example: Verify release. No forms.");
  await button("Send").click();
  await expect(draft).toContainText("Verify release", { timeout: 90_000 });

  const created = page.waitForResponse(r => r.url().endsWith("/artifact-types/from-draft"));
  await button("Create").click();
  const type = await (await created).json();
  await expect(page.getByRole("table", { name: "Artifact types" })).toContainText(label);
  const drafts = await (await request.get(`${api}/conversations/${author}/artifacts`)).json();
  expect(drafts).toMatchObject([{ id: original.id, state: { saved_artifact_id: type.id }, content: { mdx: { source: type.mdx_source } } }]);

  await page.goto("/chat/conversations");
  await button("New conversation").and(page.locator('[data-action="create"]')).click();
  const fresh = chat();
  await message.fill(`Show the saved ${label} artifact for project Meridian, owner Morgan, next step: Book review.`);
  await message.press("Enter");
  const run = (await fresh).request();
  const conversation = run.postDataJSON().conversation_id;
  expect(conversation).not.toBe(author);
  const assignments = await (await request.get(run.url().replace(/\/chat$/, "/artifact-types"))).json();
  expect(assignments).toContainEqual(expect.objectContaining({ id: type.id }));
  const instances = async () => (await request.get(`${api}/conversations/${conversation}/artifacts`)).json();
  await expect.poll(instances, { timeout: 60_000 }).toContainEqual(expect.objectContaining({
    artifact_type: type.name, content: expect.objectContaining({ next_step: "Book review" })
  }));
  const [instance] = await instances();
  const card = page.getByText(instance.content.title ?? label, {exact:true}).first();
  await expect(card).toBeVisible();
  await page.reload();
  await card.click();
  await expect(page.getByText("Book review", {exact:true})).toBeVisible();
  await expect(page.getByText("Verify release", {exact:true})).toHaveCount(0);
});
