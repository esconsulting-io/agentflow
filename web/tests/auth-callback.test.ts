import assert from "node:assert/strict";
import { test } from "node:test";
import { createCallbackHandler } from "../src/lib/auth-callback.ts";
import { createAuthSession } from "../src/lib/auth-session.ts";
import type { RuntimeConfig } from "../src/lib/runtime-config.ts";

const config: RuntimeConfig = {
  app: { name: "AgentFlow", slug: "agentflow" }, mode: "live",
  auth: { provider: "auth0", required: true, callbackPath: "/auth/callback", logoutPath: "/auth/logout",
    auth0: { domain: "login.example.invalid", clientId: "shared-client", audience: "https://api.example.invalid" } },
  agentflow: { enabled: true, proxyPath: "/api/agentflow", scopes: [] },
};
const origin = "https://app.example.invalid";
const url = `${origin}/auth/callback?code=local-code&state=local-state&redirectTo=https://outside.example.invalid`;

function client() {
  return {
    loginWithRedirect: async () => {},
    handleRedirectCallback: async (_url: string) => ({ appState: { returnTo: "/?view=all#settings" } }),
    isAuthenticated: async () => true,
    getUser: async (): Promise<{ sub?: string } | undefined> => ({ sub: "local|unit-fixture" }),
  };
}

test("host sign-in and callback share the supplied client and keep the registered record URL", async () => {
  const unexpected = (): never => { throw new Error("A second client would lose the host session"); };
  const path = "/records/12?view=full#evidence";
  let returnTo = "";
  const supplied = {
    ...client(),
    async loginWithRedirect(options: { appState: { returnTo: string } }) {
      returnTo = options.appState.returnTo;
    },
    async handleRedirectCallback() { return { appState: { returnTo } }; },
  };
  const session = createAuthSession<typeof supplied>(unexpected, unexpected);
  const matches = (pathname: string) => pathname === "/records/12";
  await session.signIn(config, new URL(path, origin), matches, supplied);
  const result = await createCallbackHandler(unexpected)(config, url, origin, matches, supplied);
  assert.deepEqual(result, { status: "authenticated", returnTo: path });
});

test("callback shares the sign-in client and coalesces initialization without replaying a consumed code", async () => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  let exchanges = 0;
  let constructed = 0;
  const sdk = { ...client(), handleRedirectCallback: async (callbackURL: string) => {
    assert.equal(callbackURL, url);
    exchanges += 1;
    await gate;
    return { appState: { returnTo: "/?view=all#settings" } };
  } };
  const session = createAuthSession(() => { constructed += 1; return sdk; }, () => { throw new Error("Auth0 sign-in must not use the OIDC client"); });
  await session.signIn(config, { origin, pathname: "/", search: "", hash: "" });
  const complete = createCallbackHandler(session.getClient);
  const first = complete(config, url, origin);
  const second = complete(config, url, origin);
  assert.equal(first, second);
  release();
  assert.deepEqual(await first, { status: "authenticated", returnTo: "/?view=all#settings" });
  assert.deepEqual(await complete(config, url, origin), await first);
  assert.equal(exchanges, 1, "the one-use code must not be exchanged again");
  assert.equal(constructed, 1);
  assert.deepEqual(await complete(config, `${url}&other=transaction`, origin), { status: "error" });
});

test("callback success requires authenticated state and a usable SDK profile", async () => {
  for (const sdk of [
    { ...client(), isAuthenticated: async () => false },
    { ...client(), getUser: async () => undefined },
    { ...client(), getUser: async () => ({ sub: "" }) },
  ]) assert.deepEqual(await createCallbackHandler(() => sdk)(config, url, origin), { status: "error" });
});

test("callback rejection and provider errors fail closed without returning raw diagnostics or replaying", async () => {
  let attempts = 0;
  const complete = createCallbackHandler(() => sdk);
  const sdk = { ...client(), handleRedirectCallback: async () => {
    attempts += 1;
    throw new Error("private-provider-detail-and-transaction-material");
  } };
  assert.deepEqual(await complete(config, url, origin), { status: "error" });
  assert.deepEqual(await complete(config, url, origin), { status: "error" });
  assert.equal(attempts, 1);
  assert.deepEqual(await createCallbackHandler(client)(config, `${origin}/auth/callback?error=access_denied&state=local-state`, origin), { status: "error" });
});

test("callback validates stored app state through the supported-route guard", async () => {
  assert.deepEqual(await createCallbackHandler(client)({ ...config, auth: { ...config.auth, callbackPath: "/signin/return" } },
    `${origin}/signin/return?code=local&state=local`, origin), { status: "authenticated", returnTo: "/?view=all#settings" });
  for (const appState of [42, undefined, { returnTo: "/agents" }, { returnTo: "https://outside.example.invalid" }]) {
    const sdk = { ...client(), handleRedirectCallback: async () => ({ appState }) };
    assert.deepEqual(await createCallbackHandler(() => sdk)(config, url, origin), { status: "authenticated", returnTo: "/" });
  }
});

test("non-live, wrong-route, incomplete, ambiguous, and legacy callbacks cannot create a client", async () => {
  let constructed = 0;
  const complete = createCallbackHandler(() => { constructed += 1; return client(); });
  for (const value of [
    `${origin}/?code=local&state=local`, `${origin}/auth/callback`,
    `${origin}/auth/callback?code=local`, `${origin}/auth/callback?code=a&code=b&state=local`,
    `${origin}/auth/callback?code=local&state=local#access_token=legacy`,
    `${origin}/auth/callback?token=legacy`, "https://outside.example.invalid/auth/callback?code=local&state=local",
  ]) assert.deepEqual(await complete(config, value, origin), { status: "error" });
  assert.deepEqual(await complete({ ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } }, url, origin), { status: "error" });
  assert.equal(constructed, 0);
});
