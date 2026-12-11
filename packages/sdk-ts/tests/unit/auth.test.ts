/* eslint-disable @typescript-eslint/no-deprecated -- verifies legacy auth compatibility */
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

import {
  AgentFlowAuthClientCredentialsProvider,
  AgentFlowAuthExchangeProvider,
  M2MClientCredentials,
  MemoryTokenCache,
  TokenProviderAuthStrategy,
  UserBearer,
  loadProfile,
} from "../../src/index.js";

describe("auth profiles", () => {
  it("preserves custom Auth0 domain for user profiles", () => {
    const path = writeCredentials(`
[profiles.custom]
endpoint = "https://api.useagentflow.test"
strategy = "user"
api_key = "token"
refresh_token = "refresh"
client_id = "client"
auth0_domain = "login.useagentflow.test"
`);

    const profile = loadProfile("custom", { path });

    expect(profile.endpoint).toBe("https://api.useagentflow.test");
    expect(profile.strategy).toBeInstanceOf(UserBearer);
    expect((profile.strategy as UserBearer).auth0_domain).toBe("login.useagentflow.test");
  });

  it("accepts canonical access_token user profiles", async () => {
    const path = writeCredentials(`
[profiles.custom]
endpoint = "https://api.useagentflow.test"
strategy = "user"
access_token = "token"
`);

    const profile = loadProfile("custom", { path });

    expect(await profile.strategy.headers()).toEqual({ Authorization: "Bearer token" });
  });

  it("preserves audience and Auth0 domain for m2m profiles", () => {
    const path = writeCredentials(`
[profiles.machine]
endpoint = "https://api.useagentflow.test"
strategy = "m2m"
client_id = "client"
client_secret = "secret"
tenant = "tenant_123"
on_behalf_of = "svc-agent"
audience = "https://api.useagentflow.test"
auth0_domain = "login.useagentflow.test"
scope = "agentflow:run"
`);

    const profile = loadProfile("machine", { path });

    expect(profile.strategy).toBeInstanceOf(M2MClientCredentials);
    const strategy = profile.strategy as M2MClientCredentials;
    expect(strategy.audience).toBe("https://api.useagentflow.test");
    expect(strategy.auth0_domain).toBe("login.useagentflow.test");
    expect(strategy.scope).toBe("agentflow:run");
  });

  it("requests auth-service client credentials without acting-user delegation", async () => {
    const requests: { url: string; body: Record<string, unknown> }[] = [];
    const fetch = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
      requests.push({
        url: String(input),
        body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>,
      });
      return Response.json({
        access_token: "service-token",
        token_type: "Bearer",
        expires_in: 3600,
        scope: "agentflow:conversations agentflow:agent:chat",
      });
    };

    const provider = new AgentFlowAuthClientCredentialsProvider({
      auth_service_url: "https://auth.useagentflow.test/",
      client_id: "repo-client",
      client_secret: "secret",
      tenant: "repo-a",
      account_id: "acc_repo_a",
      audience: "https://api.useagentflow.test",
      scope: "agentflow:conversations agentflow:agent:chat",
      fetch,
    });

    const token = await provider.getToken();

    expect(token.accessToken).toBe("service-token");
    expect(requests).toEqual([
      {
        url: "https://auth.useagentflow.test/oauth/token",
        body: {
          grant_type: "client_credentials",
          client_id: "repo-client",
          client_secret: "secret",
          audience: "https://api.useagentflow.test",
          scope: "agentflow:conversations agentflow:agent:chat",
          tenant: "repo-a",
          account_id: "acc_repo_a",
        },
      },
    ]);
    expect(requests[0]?.body).not.toHaveProperty("on_behalf_of");
    expect(requests[0]?.body).not.toHaveProperty("user_id");
  });

  it("adds delegated AgentFlow headers outside the auth-service token request", async () => {
    const strategy = new TokenProviderAuthStrategy({
      provider: new AgentFlowAuthClientCredentialsProvider({
        auth_service_url: "https://auth.useagentflow.test",
        client_id: "repo-client",
        client_secret: "secret",
        tenant: "repo-a",
        fetch: async () =>
          Response.json({
            access_token: "service-token",
            token_type: "Bearer",
            expires_in: 3600,
          }),
      }),
      tenant: "repo-a",
      delegated_user_id: "codex-server",
    });

    await expect(strategy.headers()).resolves.toEqual({
      Authorization: "Bearer service-token",
      "snc-tenant": "repo-a",
      "snc-userid": "codex-server",
    });
  });

  it("keeps auth-service token caches isolated by repo context", async () => {
    const cache = new MemoryTokenCache();
    const requestedBodies: Record<string, unknown>[] = [];
    const fetch = async (_input: string | URL | Request, init?: RequestInit): Promise<Response> => {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      requestedBodies.push(body);
      return Response.json({
        access_token: `token-${String(body["tenant"])}`,
        token_type: "Bearer",
        expires_in: 3600,
      });
    };
    const repoA = new AgentFlowAuthClientCredentialsProvider({
      auth_service_url: "https://auth.useagentflow.test",
      client_id: "repo-a-client",
      client_secret: "secret-a",
      tenant: "repo-a",
      audience: "https://api.useagentflow.test",
      cache,
      fetch,
    });
    const repoB = new AgentFlowAuthClientCredentialsProvider({
      auth_service_url: "https://auth.useagentflow.test",
      client_id: "repo-b-client",
      client_secret: "secret-b",
      tenant: "repo-b",
      audience: "https://api.useagentflow.test",
      cache,
      fetch,
    });

    await expect(repoA.getToken()).resolves.toMatchObject({ accessToken: "token-repo-a" });
    await expect(repoB.getToken()).resolves.toMatchObject({ accessToken: "token-repo-b" });
    await expect(repoA.getToken()).resolves.toMatchObject({ accessToken: "token-repo-a" });

    expect(requestedBodies).toHaveLength(2);
    expect(requestedBodies.map((body) => body["tenant"])).toEqual(["repo-a", "repo-b"]);
  });

  it("exchanges upstream Auth0 access tokens through agentflow-auth", async () => {
    const requests: { authorization: string | null; body: Record<string, unknown> }[] = [];
    const provider = new AgentFlowAuthExchangeProvider({
      auth_service_url: "https://auth.useagentflow.test",
      auth0_access_token: async () => "auth0-user-token",
      audience: "https://api.useagentflow.test",
      tenant: "repo-a",
      fetch: async (_input, init) => {
        const headers = new Headers(init?.headers);
        requests.push({
          authorization: headers.get("authorization"),
          body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>,
        });
        return Response.json({
          access_token: "exchanged-token",
          token_type: "Bearer",
          expires_in: 3600,
        });
      },
    });

    await expect(provider.getToken()).resolves.toMatchObject({ accessToken: "exchanged-token" });
    expect(requests).toEqual([
      {
        authorization: "Bearer auth0-user-token",
        body: {
          audience: "https://api.useagentflow.test",
          tenant: "repo-a",
        },
      },
    ]);
  });
});

describe("token refresh deduplication", () => {
  it("coalesces concurrent M2M header() calls into one token fetch", async () => {
    let fetches = 0;
    const strategy = new M2MClientCredentials({
      client_id: "client",
      client_secret: "secret",
      tenant: "tenant_123",
      on_behalf_of: "svc-agent",
      fetch: async () => {
        fetches += 1;
        // Delay so all callers observe the same in-flight refresh.
        await new Promise((resolve) => setTimeout(resolve, 5));
        return Response.json({
          access_token: "m2m-token",
          token_type: "Bearer",
          expires_in: 3600,
        });
      },
    });

    const results = await Promise.all([
      strategy.headers(),
      strategy.headers(),
      strategy.headers(),
      strategy.headers(),
    ]);

    expect(fetches).toBe(1);
    for (const headers of results) {
      expect(headers.Authorization).toBe("Bearer m2m-token");
    }
  });

  it("starts a fresh fetch after a coalesced refresh settles", async () => {
    let fetches = 0;
    const strategy = new M2MClientCredentials({
      client_id: "client",
      client_secret: "secret",
      tenant: "tenant_123",
      on_behalf_of: "svc-agent",
      fetch: async () => {
        fetches += 1;
        return Response.json({
          access_token: "m2m-token",
          token_type: "Bearer",
          // expires_in 0 forces the cache to be invalid on the next call.
          expires_in: 0,
        });
      },
    });

    await strategy.refresh();
    await strategy.refresh();

    expect(fetches).toBe(2);
  });

  it("coalesces concurrent auth-service token fetches", async () => {
    let fetches = 0;
    const provider = new AgentFlowAuthClientCredentialsProvider({
      auth_service_url: "https://auth.useagentflow.test",
      client_id: "repo-client",
      client_secret: "secret",
      tenant: "repo-a",
      fetch: async () => {
        fetches += 1;
        await new Promise((resolve) => setTimeout(resolve, 5));
        return Response.json({
          access_token: "service-token",
          token_type: "Bearer",
          expires_in: 3600,
        });
      },
    });

    const tokens = await Promise.all([
      provider.getToken(),
      provider.getToken(),
      provider.getToken(),
    ]);

    expect(fetches).toBe(1);
    for (const token of tokens) {
      expect(token.accessToken).toBe("service-token");
    }
  });

  it("coalesces concurrent auth-service exchange fetches", async () => {
    let fetches = 0;
    const provider = new AgentFlowAuthExchangeProvider({
      auth_service_url: "https://auth.useagentflow.test",
      auth0_access_token: "auth0-user-token",
      tenant: "repo-a",
      fetch: async () => {
        fetches += 1;
        await new Promise((resolve) => setTimeout(resolve, 5));
        return Response.json({
          access_token: "exchanged-token",
          token_type: "Bearer",
          expires_in: 3600,
        });
      },
    });

    const tokens = await Promise.all([
      provider.getToken(),
      provider.getToken(),
      provider.getToken(),
    ]);

    expect(fetches).toBe(1);
    for (const token of tokens) {
      expect(token.accessToken).toBe("exchanged-token");
    }
  });
});

function writeCredentials(contents: string): string {
  const dir = mkdtempSync(join(tmpdir(), "agentflow-ts-sdk-"));
  const path = join(dir, "credentials.toml");
  writeFileSync(path, contents.trimStart());
  return path;
}
