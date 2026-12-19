import type { BrowserContext, Page } from "@playwright/test";
import { createHash, randomUUID } from "node:crypto";
import worker from "../../src/worker.ts";
import { sdkApiFixture } from "../fixtures/sdk-agents-api";
import { localOrigin } from "./local-origin.ts";

export const issuer = "https://sso.example.invalid/realms/acme";
const clientId = "agentflow-web";

interface Grant { nonce: string; challenge: string }

export async function oidcProvider(context: BrowserContext) {
  const provider = {
    authorizations: [] as URL[],
    tokenRequests: [] as URLSearchParams[],
    endSessions: [] as URL[],
    discoveredIssuer: issuer,
    idToken: {} as Record<string, unknown>,
    expiresIn: 300,
    revoked: false,
    refreshGate: Promise.resolve(),
  };
  const grants = new Map<string, Grant>();
  let refreshToken = "";

  function tokens(nonce?: string) {
    const now = Math.floor(Date.now() / 1000);
    const encode = (value: unknown) => Buffer.from(JSON.stringify(value)).toString("base64url");
    const jwt = (claims: object) => [encode({ alg: "RS256", typ: "JWT" }), encode({ iss: issuer, sub: "user-1", iat: now, exp: now + 300, ...claims }), "c2ln"].join(".");
    refreshToken = `refresh-${randomUUID()}`;
    return {
      access_token: jwt({ aud: "agentflow-api", jti: randomUUID(), scope: "openid agentflow:admin" }),
      id_token: jwt({ aud: clientId, ...(nonce ? { nonce } : {}), preferred_username: "ada", ...provider.idToken }),
      refresh_token: refreshToken, token_type: "Bearer", expires_in: provider.expiresIn,
    };
  }

  await context.route("**/api/runtime-config", async route => {
    const response = await worker.fetch(new Request(`${localOrigin}/api/runtime-config`), {
      APP_PREVIEW_MODE: "false", AUTH_PROVIDER: "oidc", OIDC_ISSUER: issuer, OIDC_CLIENT_ID: clientId,
      OIDC_AUDIENCE: "agentflow-api", OIDC_PROVIDER: "keycloak", AGENTFLOW_API_URL: "https://api.example.invalid",
    });
    await route.fulfill({ status: response.status, contentType: "application/json", body: await response.text() });
  });
  const api = sdkApiFixture();
  await context.route("**/api/agentflow/api/v1/**", async route => {
    const request = route.request();
    const response = await api.fetcher(request.url(), { method: request.method(), headers: request.headers(), body: request.postDataBuffer() as BodyInit | null });
    await route.fulfill({ status: response.status, contentType: response.headers.get("content-type") ?? "application/json", body: await response.text() }).catch(() => {});
  });
  await context.route("https://sso.example.invalid/**", async route => {
    const request = route.request(), url = new URL(request.url()), headers = { "access-control-allow-origin": localOrigin };
    const path = url.pathname.slice(new URL(issuer).pathname.length);
    if (path === "/.well-known/openid-configuration") {
      await route.fulfill({ headers, json: { issuer: provider.discoveredIssuer, authorization_endpoint: `${issuer}/auth`,
        token_endpoint: `${issuer}/token`, end_session_endpoint: `${issuer}/logout`, jwks_uri: `${issuer}/certs` } });
    } else if (path === "/auth") {
      provider.authorizations.push(url);
      const code = randomUUID(), callback = new URL(url.searchParams.get("redirect_uri")!);
      grants.set(code, { nonce: url.searchParams.get("nonce")!, challenge: url.searchParams.get("code_challenge")! });
      callback.search = new URLSearchParams({ code, state: url.searchParams.get("state")! }).toString();
      await route.fulfill({ status: 302, headers: { location: callback.href } });
    } else if (path === "/token") {
      const body = new URLSearchParams(request.postData() ?? "");
      provider.tokenRequests.push(body);
      if (body.get("grant_type") === "refresh_token") await provider.refreshGate;
      const grant = grants.get(body.get("code") ?? "");
      const accepted = body.get("grant_type") === "authorization_code"
        ? grant?.challenge === createHash("sha256").update(body.get("code_verifier") ?? "").digest("base64url")
        : !provider.revoked && body.get("refresh_token") === refreshToken;
      grants.delete(body.get("code") ?? "");
      await route.fulfill(accepted ? { headers, json: tokens(grant?.nonce) } : { status: 400, headers, json: { error: "invalid_grant" } });
    } else if (path === "/logout") {
      provider.endSessions.push(url);
      await route.fulfill({ status: 302, headers: { location: url.searchParams.get("post_logout_redirect_uri")! } });
    } else await route.abort();
  });
  return provider;
}

export function storedSession(page: Page) {
  return page.evaluate(() => {
    const key = Object.keys(localStorage).find(name => name.startsWith("agentflow.oidc.session:"));
    return key ? JSON.parse(localStorage.getItem(key)!) as { accessToken: string; refreshToken: string } : null;
  });
}

export function expireAccessToken(page: Page) {
  return page.evaluate(() => {
    const key = Object.keys(localStorage).find(name => name.startsWith("agentflow.oidc.session:"))!;
    localStorage.setItem(key, JSON.stringify({ ...JSON.parse(localStorage.getItem(key)!), expiresAt: 0 }));
  });
}
