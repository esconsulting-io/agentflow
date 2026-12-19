import type { BrowserContext } from "@playwright/test";
import { randomUUID } from 'node:crypto';
import type { ApprovedSignIn } from "../e2e/prerequisites.ts";
import { localOrigin } from "./local-origin.ts";

export const localAuthApproval: ApprovedSignIn = {
  baseURL: localOrigin, domain: "login.example.invalid", clientId: "local-shared-client",
  audience: "https://api.example.invalid", callbackURL: `${localOrigin}/auth/callback`, scopes: ["agentflow:admin"],
  loginPath: "/u/login", loginSelector: 'input[name="username"]',
};

// P16: what the token endpoint reports as granted. Auth0 returns `scope` when it grants something other
// than what was requested (a user without the `agentflow:admin` permission, for example). Without a
// call the response has no `scope` field, which OAuth defines as "granted as requested".
const granted = new WeakMap<BrowserContext, string>();
export function grantScope(context: BrowserContext, scope: string) { granted.set(context, scope); }
// The access token as a JWT carrying these claims (unsigned: the synthetic Core never verifies it), so a test
// can say what Core would read from it: `scope`, `permissions`, a namespaced permissions claim, a custom
// claim object. Without a call the access token is an opaque string, from which nothing can be read.
const tokenClaims = new WeakMap<BrowserContext, Record<string, unknown>>();
export function grantAccessToken(context: BrowserContext, claims: Record<string, unknown>) { tokenClaims.set(context, claims); }

type AuthorizationOrder = { before?: (url: URL) => Promise<void> | void; after?: (url: URL) => void };
const authorizationOrder = new WeakMap<BrowserContext, AuthorizationOrder>();
export function orderAuthorizations(context: BrowserContext, order: AuthorizationOrder) { authorizationOrder.set(context, order); }
const authorizationGrants = new WeakMap<BrowserContext, Map<string, string>>();

export async function callbackFixture(context: BrowserContext, invalidNonce = false, accessToken = "local-fixture-access-token") {
  const grants = authorizationGrants.get(context) ?? new Map<string, string>();
  authorizationGrants.set(context, grants);
  let release!: () => void;
  let requested!: () => void;
  let tokenRequests = 0;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const tokenRequested = new Promise<void>((resolve) => { requested = resolve; });
  await context.route("https://login.example.invalid/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/authorize") {
      await authorizationOrder.get(context)?.before?.(url);
      const code = `local-fixture-code-${randomUUID()}`;
      grants.set(code, invalidNonce ? 'deliberately-invalid-local-nonce' : url.searchParams.get("nonce")!);
      authorizationOrder.get(context)?.after?.(url);
      const callback = new URL(url.searchParams.get("redirect_uri")!);
      callback.searchParams.set("code", code);
      callback.searchParams.set("state", url.searchParams.get("state")!);
      if (url.searchParams.get("response_mode") === "web_message") {
        await route.fulfill({ contentType: "text/html", body: `<script>window.parent.postMessage(${JSON.stringify({ type: "authorization_response", response: { code, state: url.searchParams.get("state")! } })},${JSON.stringify(callback.origin)});</script>` });
        return;
      }
      await route.fulfill({ status: 302, headers: { location: callback.href } });
    } else if (url.pathname === "/oauth/token") {
      const cors = { "access-control-allow-origin": localOrigin, "access-control-allow-headers": "content-type,auth0-client" };
      if (route.request().method() === "OPTIONS") {
        await route.fulfill({ status: 204, headers: cors });
        return;
      }
      tokenRequests += 1;
      const code = route.request().postDataJSON()?.code;
      const nonce = grants.get(code);
      if (!nonce) throw new Error('Synthetic Auth0 received an unknown authorization code.');
      grants.delete(code);
      requested();
      await gate;
      const now = Math.floor(Date.now() / 1000);
      const encode = (value: unknown) => Buffer.from(JSON.stringify(value)).toString("base64url");
      const idToken = [encode({ alg: "RS256", typ: "JWT" }), encode({
        iss: "https://login.example.invalid/", aud: "local-shared-client", sub: "local|callback-fixture",
        iat: now, exp: now + 300, nonce,
      }), "local-fixture-signature"].join(".");
      await route.fulfill({ headers: cors, json: {
        access_token: tokenClaims.has(context) ? [encode({ alg: "RS256", typ: "JWT" }), encode({ iss: "https://login.example.invalid/", aud: "https://api.example.invalid", sub: "local|callback-fixture", iat: now, exp: now + 300, ...tokenClaims.get(context) }), "local-fixture-signature"].join(".") : accessToken, id_token: idToken,
        token_type: "Bearer", expires_in: 300, ...(granted.has(context) ? { scope: granted.get(context) } : {}),
      } });
    } else await route.abort();
  });
  return { release, tokenRequested, tokenRequests: () => tokenRequests };
}
