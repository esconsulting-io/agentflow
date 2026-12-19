import { expect } from "@playwright/test";
import { test } from "./safety.ts";
import { approvedSignIn, matchesApprovedRuntime } from "./prerequisites.ts";

test("e2e/auth.signin.start", async ({ page }) => {
  const approved = approvedSignIn(process.env);
  let phase = "runtime";
  try {
    const [response] = await Promise.all([
      page.waitForResponse((response) => response.url() === `${approved.baseURL}/api/runtime-config`),
      page.goto(`${approved.baseURL}/?view=all#settings`),
    ]);
    expect(response.ok()).toBe(true);
    const config: unknown = await response.json();
    expect(matchesApprovedRuntime(config, approved)).toBe(true);
    phase = "entry";
    expect(page.url() === `${approved.baseURL}/?view=all#settings`).toBe(true);
    const action = page.getByRole("button", { name: "Sign in", exact: true });
    await action.waitFor({ state: "visible" });

    const isAuthorize = (value: string) => {
      const url = new URL(value);
      return url.origin === `https://${approved.domain}` && url.pathname === "/authorize";
    };
    const isHostedLogin = (value: string) => {
      const url = new URL(value);
      return url.origin === `https://${approved.domain}` &&
        (url.pathname === approved.loginPath || url.pathname.startsWith(`${approved.loginPath}/`));
    };
    let hostedStatus = 0;
    page.on("response", (response) => {
      if (response.request().isNavigationRequest() && response.frame() === page.mainFrame() && isHostedLogin(response.url())) {
        hostedStatus = response.status();
      }
    });
    phase = "authorize";
    const [request, accepted] = await Promise.all([
      page.waitForRequest((request) => request.isNavigationRequest() && isAuthorize(request.url())),
      page.waitForResponse((response) => response.request().isNavigationRequest() && isAuthorize(response.url())),
      action.click(),
    ]);
    const params = new URL(request.url()).searchParams;
    expect(params.get("client_id") === approved.clientId).toBe(true);
    expect(params.get("audience") === approved.audience).toBe(true);
    expect(params.get("redirect_uri") === approved.callbackURL).toBe(true);
    expect(params.get("response_type") === "code" && params.get("code_challenge_method") === "S256").toBe(true);
    expect(/^[A-Za-z0-9_-]{43}$/.test(params.get("code_challenge") ?? "") &&
      Boolean(params.get("state")) && Boolean(params.get("nonce"))).toBe(true);
    const scopes = new Set(params.get("scope")?.split(" "));
    const expectedScopes = new Set(["openid", "profile", "email", "offline_access", ...approved.scopes]);
    expect(scopes.size === expectedScopes.size && [...expectedScopes].every((scope) => scopes.has(scope))).toBe(true);
    expect(params.has("organization") || params.has("tenant")).toBe(false);
    expect(accepted.status() >= 200 && accepted.status() < 400).toBe(true);

    phase = "hosted-login";
    await page.waitForURL((url) => isHostedLogin(url.href), { waitUntil: "domcontentloaded" });
    await page.locator(approved.loginSelector).first().waitFor({ state: "visible" });
    expect(isHostedLogin(page.url()) && hostedStatus >= 200 && hostedStatus < 300).toBe(true);
  } catch {
    throw new Error(`Connected sign-in failed: ${phase}.`);
  }
});
