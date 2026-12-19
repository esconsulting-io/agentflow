import { expect, test, type Page } from "@playwright/test";
import { localOrigin } from "./local-origin.ts";
import { expireAccessToken, issuer, oidcProvider, storedSession } from "./oidc-fixture.ts";

const workspace = "/configuration/agents?provider=standalone&scopeType=tenant";
const signInButton = (page: Page) => page.getByRole("button", { name: "Sign in", exact: true });
const agent = (page: Page) => page.getByRole("link", { name: "SDK Specialist", exact: true });

async function signIn(page: Page) {
  await page.goto(workspace);
  await signInButton(page).click();
  await expect(agent(page)).toBeVisible();
}

test("OIDC sign-in uses PKCE, state and nonce, returns to the requested page and survives a reload", async ({ context, page }) => {
  const provider = await oidcProvider(context);
  await signIn(page);
  expect(page.url()).toBe(`${localOrigin}${workspace}`);
  const authorization = Object.fromEntries(provider.authorizations[0]!.searchParams);
  expect(authorization).toEqual({
    response_type: "code", client_id: "agentflow-web", redirect_uri: `${localOrigin}/auth/callback`, scope: "openid profile email",
    audience: "agentflow-api", code_challenge_method: "S256", code_challenge: expect.stringMatching(/^[\w-]{43}$/),
    state: expect.stringMatching(/^[\w-]{43}$/), nonce: expect.stringMatching(/^[\w-]{43}$/),
  });
  expect(provider.tokenRequests[0]!.has("client_secret")).toBe(false);
  await page.reload();
  await expect(agent(page)).toBeVisible();
  expect([provider.authorizations.length, provider.tokenRequests.length]).toEqual([1, 1]);
});

for (const [name, claims] of Object.entries({
  nonce: { nonce: "another-nonce" }, issuer: { iss: `${issuer}/` }, audience: { aud: "another-client" },
})) {
  test(`an ID token with the wrong ${name} is refused and nothing is stored`, async ({ context, page }) => {
    const provider = await oidcProvider(context);
    provider.idToken = claims;
    await page.goto(workspace);
    await signInButton(page).click();
    await expect(page.getByRole("alert")).toHaveText("Sign-in could not be completed. Please sign in again.");
    expect(provider.tokenRequests).toHaveLength(1);
    expect(await storedSession(page)).toBeNull();
    expect(page.url()).toBe(`${localOrigin}/`);
  });
}

test("a callback with another state never reaches the token endpoint", async ({ context, page }) => {
  const provider = await oidcProvider(context);
  await context.route(`${issuer}/auth?*`, route => {
    const url = new URL(route.request().url());
    return route.fulfill({ status: 302, headers: { location: `${url.searchParams.get("redirect_uri")}?code=foreign-code&state=foreign-state` } });
  });
  await page.goto(workspace);
  await signInButton(page).click();
  await expect(page.getByRole("alert")).toHaveText("Sign-in could not be completed. Please sign in again.");
  expect(provider.tokenRequests).toEqual([]);
});

test("a provider that reports its issuer in any other form never receives the sign-in", async ({ context, page }) => {
  const provider = await oidcProvider(context);
  provider.discoveredIssuer = issuer.replace("sso", "SSO");
  await page.goto(workspace);
  await signInButton(page).click();
  await expect(page.getByRole("alert")).toHaveText("Sign-in could not start. Please try again.");
  expect(provider.authorizations).toEqual([]);
});

test("tabs share one rotating refresh, and a revoked session returns to sign-in", async ({ context, page }) => {
  const provider = await oidcProvider(context);
  await signIn(page);
  const second = await context.newPage();
  await second.goto(workspace);
  await expect(agent(second)).toBeVisible();
  const before = await storedSession(page);
  await expireAccessToken(page);
  let release!: () => void;
  provider.refreshGate = new Promise(resolve => { release = resolve; });
  await Promise.all([page.reload(), second.reload()]);
  await expect.poll(() => page.evaluate(async () => (await navigator.locks.query()).pending?.length)).toBe(1);
  release();
  await Promise.all([expect(agent(page)).toBeVisible(), expect(agent(second)).toBeVisible()]);
  expect(provider.tokenRequests.map(body => body.get("grant_type"))).toEqual(["authorization_code", "refresh_token"]);
  const after = await storedSession(page);
  expect(after!.accessToken).not.toBe(before!.accessToken);
  expect(after!.refreshToken).not.toBe(before!.refreshToken);

  provider.revoked = true;
  await expireAccessToken(page);
  await page.reload();
  await expect(signInButton(page)).toBeEnabled();
  expect(await storedSession(page)).toBeNull();
});

test("a renewed token for another user ends the session", async ({ context, page }) => {
  const provider = await oidcProvider(context);
  await signIn(page);
  provider.idToken = { sub: "user-2" };
  await expireAccessToken(page);
  await page.reload();
  await expect(signInButton(page)).toBeEnabled();
  expect(await storedSession(page)).toBeNull();
});

test("sign-out clears the stored tokens and ends the provider session without a token in the URL", async ({ context, page }) => {
  const provider = await oidcProvider(context);
  await signIn(page);
  await page.getByRole("button", { name: "Expand navigation", exact: true }).click();
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await expect(signInButton(page)).toBeEnabled();
  expect(provider.endSessions.map(url => Object.fromEntries(url.searchParams))).toEqual([
    { client_id: "agentflow-web", post_logout_redirect_uri: localOrigin },
  ]);
  expect(await storedSession(page)).toBeNull();
});
