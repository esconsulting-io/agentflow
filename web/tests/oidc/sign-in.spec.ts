import { expect, test, type Response } from "@playwright/test";
import { accessTokenClaims, principalId } from "../../src/lib/agents/grant.ts";
import { signInWithKeycloak } from "./sign-in.ts";

const apiPath = "/api/agentflow/api/v1/settings";

test("a Keycloak user signs in, opens the workspace on bare Core, renews the session, and signs out", async ({ page, baseURL }) => {
  const urls: string[] = [], tokens = new Set<string>(), grants: (string | null)[] = [];
  page.on("request", request => {
    urls.push(request.url());
    const bearer = request.headers().authorization?.replace("Bearer ", "");
    if (bearer) tokens.add(bearer);
    if (request.url().endsWith("/protocol/openid-connect/token") && request.method() === "POST") {
      grants.push(new URLSearchParams(request.postData() ?? "").get("grant_type"));
    }
  });
  const fromCore = (response: Response) => new URL(response.url()).pathname.startsWith("/api/agentflow/") && response.ok();
  const readSettings = (token: string) => page.request.get(`${baseURL}${apiPath}`, { headers: { Authorization: `Bearer ${token}` } });

  const accepted = page.waitForResponse(fromCore);
  await signInWithKeycloak(page, "admin");
  const agent = page.getByRole("row").filter({ hasText: "AI Agent" }).first();
  await expect(agent).toBeVisible();
  const bearer = (await accepted).request().headers().authorization!.replace("Bearer ", "");
  const identity = await (await readSettings(bearer)).json();
  expect(identity.tenant_name).toBe("agentflow");
  expect(identity.user_id).toBe(principalId(bearer, "keycloak"));

  await page.evaluate(() => {
    const key = Object.keys(localStorage).find(name => name.startsWith("agentflow.oidc.session:"))!;
    localStorage.setItem(key, JSON.stringify({ ...JSON.parse(localStorage.getItem(key)!), expiresAt: 0 }));
  });
  const renewed = page.waitForResponse(fromCore);
  await page.reload();
  await expect(agent).toBeVisible();
  const renewedBearer = (await renewed).request().headers().authorization!.replace("Bearer ", "");
  expect(renewedBearer).not.toBe(bearer);
  expect(accessTokenClaims(renewedBearer)?.sub).toBe(accessTokenClaims(bearer)?.sub);
  expect(grants).toEqual(["authorization_code", "refresh_token"]);

  const [header, payload, signature] = bearer.split(".");
  const forged = Buffer.from(JSON.stringify({ ...accessTokenClaims(bearer), sub: "someone-else" })).toString("base64url");
  expect(payload).not.toBe(forged);
  const refused = await readSettings([header, forged, signature].join("."));
  expect(refused.status()).toBe(401);

  const signOut = page.getByRole("button", { name: "Sign out", exact: true });
  const expand = page.getByRole("button", { name: "Expand navigation", exact: true });
  await expect(signOut.or(expand).first()).toBeVisible();
  if (!await signOut.isVisible()) await expand.click();
  await signOut.click();
  const keycloakLogout = page.getByRole("button", { name: "Logout", exact: true });
  await keycloakLogout.click();
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeEnabled();
  expect(await page.evaluate(() => Object.keys(localStorage).filter(name => name.startsWith("agentflow.oidc.")))).toEqual([]);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByLabel("Username or email")).toBeVisible();
  for (const token of tokens) expect(urls.filter(url => url.includes(token) || url.includes(token.split(".")[1]!))).toEqual([]);
  expect(urls.filter(url => /[?&#](?:access_token|id_token|id_token_hint|refresh_token)=/.test(url))).toEqual([]);
});

test("a Keycloak user without agentflow:admin gets chat instead of the admin workspace", async ({ page }) => {
  const refused = page.waitForResponse(response => new URL(response.url()).pathname.endsWith("/api/v1/admin/scopes/providers"));
  await signInWithKeycloak(page, "member", "/chat");
  const refusal = await refused;
  expect([refusal.status(), (await refusal.json()).code]).toEqual([403, "tenant_admin_required"]);
  await expect(page.getByRole("textbox", { name: "Message", exact: true })).toBeVisible();
  await page.goto("/configuration/agents");
  await expect(page.getByRole("textbox", { name: "Message", exact: true })).toBeVisible();
  await expect(page).toHaveURL(/\/chat\/conversations$/);
  await expect(page.getByRole("row").filter({ hasText: "AI Agent" })).toHaveCount(0);
});
