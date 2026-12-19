import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { approvedCallback, approvedSignIn, matchesApprovedRuntime } from "./e2e/prerequisites.ts";
import type { RuntimeConfig } from "../src/lib/runtime-config.ts";

const settings = {
  AGENTFLOW_E2E_ALLOW_AUTH0: "true", AGENTFLOW_E2E_ENVIRONMENT: "non-production",
  AGENTFLOW_E2E_BASE_URL: "https://app.example.invalid",
  AGENTFLOW_E2E_AUTH0_DOMAIN: "login.example.invalid", AGENTFLOW_E2E_AUTH0_CLIENT_ID: "public-shared-client",
  AGENTFLOW_E2E_AUTH0_AUDIENCE: "https://api.example.invalid",
  AGENTFLOW_E2E_CALLBACK_URL: "https://app.example.invalid/auth/callback",
  AGENTFLOW_E2E_SCOPES: "agentflow:admin", AGENTFLOW_E2E_LOGIN_PATH: "/u/login",
  AGENTFLOW_E2E_LOGIN_SELECTOR: 'input[name="username"]',
};
const config: RuntimeConfig = {
  app: { name: "AgentFlow", slug: "agentflow" }, mode: "live",
  auth: { provider: "auth0", required: true, callbackPath: "/auth/callback", logoutPath: "/auth/logout",
    auth0: { domain: settings.AGENTFLOW_E2E_AUTH0_DOMAIN, clientId: settings.AGENTFLOW_E2E_AUTH0_CLIENT_ID,
      audience: settings.AGENTFLOW_E2E_AUTH0_AUDIENCE } },
  agentflow: { enabled: true, proxyPath: "/api/agentflow", scopes: ["agentflow:admin"] },
};

test("connected runner refuses execution before reading settings when authorization is absent", () => {
  const env = new Proxy({}, { get(_target, name) {
    assert.equal(name, "AGENTFLOW_E2E_ALLOW_AUTH0", "no other setting may be read before authorization");
    return undefined;
  } });
  assert.throws(() => approvedSignIn(env), /explicit Auth0 authorization/);
  assert.throws(() => approvedSignIn({ ...settings, AGENTFLOW_E2E_ENVIRONMENT: "production" }), /non-production/);
});

test("connected prerequisites reject unsafe origins, mismatched callbacks, and incomplete public settings without echoing values", () => {
  const cases = [
    { AGENTFLOW_E2E_BASE_URL: "http://app.example.invalid" },
    { AGENTFLOW_E2E_BASE_URL: "https://user:private-canary@app.example.invalid" },
    { AGENTFLOW_E2E_BASE_URL: "https://app.example.invalid/path?private-canary" },
    { AGENTFLOW_E2E_AUTH0_DOMAIN: "https://private-canary.example.invalid" },
    { AGENTFLOW_E2E_AUTH0_CLIENT_ID: undefined },
    { AGENTFLOW_E2E_AUTH0_AUDIENCE: "private-canary\ninvalid" },
    { AGENTFLOW_E2E_CALLBACK_URL: "https://outside.example.invalid/auth/callback" },
    { AGENTFLOW_E2E_CALLBACK_URL: "https://app.example.invalid/api/callback" },
    { AGENTFLOW_E2E_SCOPES: undefined },
    { AGENTFLOW_E2E_LOGIN_PATH: "/authorize" },
    { AGENTFLOW_E2E_LOGIN_SELECTOR: "" },
  ];
  for (const change of cases) assert.throws(() => approvedSignIn({ ...settings, ...change }), (error: Error) => {
    assert.match(error.message, /^Connected sign-in prerequisite missing or invalid:/);
    assert.equal(error.message.includes("private-canary"), false);
    return true;
  });
  assert.deepEqual(approvedSignIn({ ...settings, AGENTFLOW_E2E_SCOPES: "" }).scopes, []);
});

test("connected runner rejects a live deployment whose client, domain, audience, callback, or scopes differ from approval", () => {
  const approved = approvedSignIn(settings);
  assert.equal(matchesApprovedRuntime(config, approved), true);
  for (const auth0 of [{ domain: "other.example.invalid" }, { clientId: "other-client" }, { audience: "other-api" }]) {
    assert.equal(matchesApprovedRuntime({ ...config, auth: { ...config.auth, auth0: { ...config.auth.auth0, ...auth0 } } }, approved), false);
  }
  assert.equal(matchesApprovedRuntime({ ...config, auth: { ...config.auth, callbackPath: "/other/callback" } }, approved), false);
  assert.equal(matchesApprovedRuntime({ ...config, agentflow: { ...config.agentflow, scopes: ["extra:permission"] } }, approved), false);
  assert.equal(matchesApprovedRuntime({ ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } }, approved), false);
});

test("supported command fails before launching Playwright without authorization and offers a network-free syntax check", () => {
  const script = fileURLToPath(new URL("../scripts/test-connected-signin.ts", import.meta.url));
  const denied = spawnSync(process.execPath, ["--experimental-strip-types", script], { env: {}, encoding: "utf8" });
  assert.equal(denied.status, 2);
  assert.match(denied.stderr, /explicit Auth0 authorization/);
  const checked = spawnSync(process.execPath, ["--experimental-strip-types", script, "--check"], { env: settings, encoding: "utf8" });
  assert.equal(checked.status, 0);
  assert.match(checked.stdout, /No network contacted/);
  assert.equal(checked.stdout.includes(settings.AGENTFLOW_E2E_AUTH0_CLIENT_ID), false);
});

test("hosted-login authorization alone cannot enable callback code exchange", () => {
  const env = new Proxy({}, { get(_target, name) {
    assert.equal(name, "AGENTFLOW_E2E_ALLOW_CALLBACK");
    return undefined;
  } });
  assert.throws(() => approvedCallback(env), /explicit callback\/code-exchange authorization/);
  const script = fileURLToPath(new URL("../scripts/test-connected-signin.ts", import.meta.url));
  const denied = spawnSync(process.execPath, ["--experimental-strip-types", script, "--callback", "--check"], { env: settings, encoding: "utf8" });
  assert.equal(denied.status, 2);
  const checked = spawnSync(process.execPath, ["--experimental-strip-types", script, "--callback", "--check"], {
    env: { ...settings, AGENTFLOW_E2E_ALLOW_CALLBACK: "true" }, encoding: "utf8",
  });
  assert.equal(checked.status, 0);
  assert.match(checked.stdout, /No network contacted/);
});
