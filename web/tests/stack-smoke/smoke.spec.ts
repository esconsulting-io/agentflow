import { expect, test } from "@playwright/test";
import { signInWithKeycloak } from "../oidc/sign-in.ts";

const { E2E_CORE_URL: core, E2E_PROVIDER_URL: provider, OIDC_ISSUER: issuer } = process.env;

test("the web container signs in, lists Core's agents and streams a saved chat turn on bare Core", async ({ page, context, request }) => {
  const standaloneRequests: string[] = [], browserErrors: string[] = [];
  context.on("request", sent => { if (/\/api\/v1\/standalone(\/|$)/.test(new URL(sent.url()).pathname)) standaloneRequests.push(`${sent.method()} ${sent.url()}`); });
  context.on("console", message => { if (message.type() === "error") browserErrors.push(`console: ${message.text()} (${message.location().url})`); });
  context.on("weberror", uncaught => browserErrors.push(`uncaught: ${uncaught.error()}`));

  try {
    const health = await request.get("/healthz");
    expect(health.status()).toBe(200);
    const config = await request.get("/api/runtime-config");
    expect(config.status()).toBe(200);
    expect(await config.json()).toMatchObject({
      mode: "live",
      auth: { provider: "oidc", required: true, oidc: { issuer, clientId: "agentflow-web", provider: "keycloak" } },
      agentflow: { enabled: true, proxyPath: "/api/agentflow" },
    });

    const listed = page.waitForRequest(sent => new URL(sent.url()).pathname === "/api/agentflow/api/v1/agents");
    await signInWithKeycloak(page, "admin");
    const authorization = (await (await listed).allHeaders()).authorization!;
    const stored = await request.get(`${core}/api/v1/agents`, { headers: { authorization } });
    expect(stored.status(), await stored.text()).toBe(200);
    const agents: { display_name: string }[] = await stored.json();
    expect(agents.map(agent => agent.display_name)).toContain("AI Agent");
    const table = page.getByRole("table", { name: "Agents", exact: true });
    for (const { display_name } of agents) await expect(table.getByRole("link", { name: display_name, exact: true })).toBeVisible();
    await expect(table.getByRole("row")).toHaveCount(agents.length + 1);

    const token = crypto.randomUUID();
    const answer = `First half ${token}, second half ${token}`;
    const firstHalf = answer.slice(0, Math.ceil(answer.length / 2));
    const scripted = await request.post(`${provider}/__e2e/scripts`, {
      data: { token, steps: [{ text: answer, chunks: 2, hold_after_chunks: 1 }] },
    });
    expect(scripted.status()).toBe(200);

    await page.goto("/chat");
    await page.getByRole("textbox", { name: "Message", exact: true }).fill(`STACK_E2E_SCRIPT ${token}`);
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page.getByText(firstHalf, { exact: true })).toBeVisible();
    expect((await request.post(`${provider}/__e2e/release/${token}`)).status()).toBe(200);
    await expect(page.getByText(answer, { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Stop response", exact: true })).toBeHidden();

    await page.reload();
    await expect(page.getByText(answer, { exact: true })).toBeVisible();
  } finally {
    expect.soft(standaloneRequests, "requests to the old host's /api/v1/standalone/* API").toEqual([]);
    expect.soft(browserErrors, "console errors and uncaught page errors").toEqual([]);
  }
});

test("a user without agentflow:admin chats on bare Core and sees only their own conversations", async ({ page, request }) => {
  const refused: string[] = [];
  page.on("response", response => { if ([401, 403].includes(response.status())) refused.push(new URL(response.url()).pathname); });
  const token = crypto.randomUUID(), answer = `Member answer ${token}`;
  expect((await request.post(`${provider}/__e2e/scripts`, { data: { token, steps: [{ text: answer }] } })).status()).toBe(200);

  const listed = page.waitForRequest(sent => new URL(sent.url()).pathname === "/api/agentflow/api/v1/conversations");
  await signInWithKeycloak(page, "member", "/chat");
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await expect(editor).toBeVisible();
  const authorization = (await (await listed).allHeaders()).authorization!;
  const admin = await request.get(`${core}/api/v1/admin/scopes/providers`, { headers: { authorization } });
  expect([admin.status(), (await admin.json()).code]).toEqual([403, "tenant_admin_required"]);

  await editor.fill(`STACK_E2E_SCRIPT ${token}`);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByText(answer, { exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByText(answer, { exact: true })).toBeVisible();

  const own = await request.get(`${core}/api/v1/conversations`, { headers: { authorization } });
  expect(own.status(), await own.text()).toBe(200);
  expect((await own.json()).conversations).toHaveLength(1);
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect([...new Set(refused)]).toEqual(["/api/agentflow/api/v1/admin/scopes/providers"]);
});
