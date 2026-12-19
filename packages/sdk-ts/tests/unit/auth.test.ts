/* eslint-disable @typescript-eslint/no-deprecated -- verifies legacy auth compatibility */
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";

import {
  AgentFlowAuthClientCredentialsProvider,
  AgentFlowAuthExchangeProvider,
  M2MClientCredentials,
  MemoryTokenCache,
  TokenProviderAuthStrategy,
  UserBearer,
  discoverOidcProvider,
  loadProfile,
} from "../../src/index.js";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

interface RecordedRequest {
  url: string;
  contentType: string | null;
  body: Record<string, string>;
}

/** Records token requests and answers each with a fixed access token. */
function tokenEndpoint(accessToken = "issued-token") {
  const requests: RecordedRequest[] = [];
  const fetch = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    requests.push({
      url: String(input),
      contentType: new Headers(init?.headers).get("content-type"),
      body: Object.fromEntries(new URLSearchParams(String(init?.body ?? ""))),
    });
    return Response.json({ access_token: accessToken, token_type: "Bearer", expires_in: 3600 });
  };
  return { requests, fetch };
}

describe("auth profiles", () => {
  it("loads saved auth0_domain user profiles with a deprecation warning", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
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
    expect((profile.strategy as UserBearer).token_url).toBe(
      "https://login.useagentflow.test/oauth/token",
    );
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).toContain(
      'token_url = "https://login.useagentflow.test/oauth/token"',
    );
  });

  it("refreshes user tokens with a form-encoded grant at token_url", async () => {
    const endpoint = tokenEndpoint("fresh");
    const bearer = new UserBearer({
      token: "expired",
      refresh_token: "refresh",
      client_id: "cli",
      token_url: "https://idp.example.com/oauth2/token",
      fetch: endpoint.fetch,
    });

    await bearer.refresh();

    expect(bearer.token).toBe("fresh");
    expect(endpoint.requests).toEqual([
      {
        url: "https://idp.example.com/oauth2/token",
        contentType: "application/x-www-form-urlencoded",
        body: { grant_type: "refresh_token", refresh_token: "refresh", client_id: "cli" },
      },
    ]);
  });

  it("refuses to refresh a user token without a configured token endpoint", async () => {
    const endpoint = tokenEndpoint();
    const bearer = new UserBearer({
      token: "expired",
      refresh_token: "refresh",
      client_id: "cli",
      fetch: endpoint.fetch,
    });

    await expect(bearer.refresh()).rejects.toThrow(
      "Refreshing a user bearer token needs a token endpoint: pass `token_url`",
    );
    expect(endpoint.requests).toEqual([]);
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

  it("preserves audience and the legacy token endpoint for auth0_domain m2m profiles", () => {
    vi.spyOn(console, "warn").mockImplementation(() => undefined);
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
    expect(strategy.token_url).toBe("https://login.useagentflow.test/oauth/token");
    expect(strategy.scope).toBe("agentflow:run");
  });

  it("loads token_url m2m profiles without a deprecation warning or default audience", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const path = writeCredentials(`
[profiles.machine]
endpoint = "https://api.example.com"
strategy = "m2m"
client_id = "client"
client_secret = "secret"
tenant = "tenant_123"
on_behalf_of = "svc-agent"
token_url = "https://idp.example.com/oauth/token"
`);

    const strategy = loadProfile("machine", { path }).strategy as M2MClientCredentials;

    expect(strategy.token_url).toBe("https://idp.example.com/oauth/token");
    expect(strategy.audience).toBeNull();
    expect(warn).not.toHaveBeenCalled();
  });

  it("loads static bearer profiles from an environment variable with AgentFlow headers", async () => {
    vi.stubEnv("AGENTFLOW_TEST_BEARER", "local-hs256-token");
    const path = writeCredentials(`
[profiles.local]
endpoint = "http://localhost:8000"
strategy = "bearer"
access_token_env = "AGENTFLOW_TEST_BEARER"
tenant = "agentflow"
on_behalf_of = "dev-user"
`);

    const profile = loadProfile("local", { path });

    await expect(profile.strategy.headers()).resolves.toEqual({
      Authorization: "Bearer local-hs256-token",
      "x-agentflow-tenant": "agentflow",
      "x-agentflow-user-id": "dev-user",
    });
  });

  it("rejects bearer profiles that set both an inline token and a token variable", () => {
    const path = writeCredentials(`
[profiles.local]
endpoint = "http://localhost:8000"
strategy = "bearer"
access_token = "inline"
access_token_env = "AGENTFLOW_TEST_BEARER"
`);

    expect(() => loadProfile("local", { path })).toThrow(
      "Profile 'local' is bearer and needs exactly one of access_token or access_token_env",
    );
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
      "x-agentflow-tenant": "repo-a",
      "x-agentflow-user-id": "codex-server",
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

describe("M2M client credentials", () => {
  const credentials = {
    client_id: "client",
    client_secret: "secret",
    tenant: "tenant_123",
    on_behalf_of: "svc-agent",
  };

  it("posts an RFC 6749 form grant and sends only AgentFlow tenant headers", async () => {
    const endpoint = tokenEndpoint("m2m-token");
    const strategy = new M2MClientCredentials({
      ...credentials,
      token_url: "https://idp.example.com/realms/acme/protocol/openid-connect/token",
      scope: "agentflow:run",
      fetch: endpoint.fetch,
    });

    const headers = await strategy.headers();

    expect(headers).toEqual({
      Authorization: "Bearer m2m-token",
      "x-agentflow-tenant": "tenant_123",
      "x-agentflow-user-id": "svc-agent",
    });
    expect(endpoint.requests).toEqual([
      {
        url: "https://idp.example.com/realms/acme/protocol/openid-connect/token",
        contentType: "application/x-www-form-urlencoded",
        body: {
          grant_type: "client_credentials",
          client_id: "client",
          client_secret: "secret",
          scope: "agentflow:run",
        },
      },
    ]);
  });

  it("maps the deprecated auth0_domain to its token endpoint and old default audience", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const endpoint = tokenEndpoint();
    const strategy = new M2MClientCredentials({
      ...credentials,
      auth0_domain: "tenant.example.com",
      fetch: endpoint.fetch,
    });

    await strategy.refresh();

    expect(endpoint.requests[0]?.url).toBe("https://tenant.example.com/oauth/token");
    expect(endpoint.requests[0]?.body["audience"]).toBe("https://api.useagentflow.co");
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it("rejects auth0_domain combined with token_url or issuer", () => {
    for (const generic of [
      { token_url: "https://idp.example.com/oauth/token" },
      { issuer: "https://idp.example.com" },
    ]) {
      expect(
        () =>
          new M2MClientCredentials({ ...credentials, auth0_domain: "t.example.com", ...generic }),
      ).toThrow("Pass either the deprecated `auth0_domain` or `token_url`/`issuer`, not both.");
    }
  });

  it("rejects an auth0_domain that is not a bare host name", () => {
    expect(
      () =>
        new M2MClientCredentials({ ...credentials, auth0_domain: "https://tenant.example.com" }),
    ).toThrow("auth0_domain must be a bare host name such as tenant.us.auth0.com");
  });

  it("requires a token endpoint instead of falling back to a hosted tenant", () => {
    expect(() => new M2MClientCredentials(credentials)).toThrow(
      "M2M auth requires a token endpoint: pass `token_url` (your identity provider's OAuth2 token endpoint) or `issuer`",
    );
  });

  it("rejects plain-http token endpoints outside localhost", () => {
    expect(
      () =>
        new M2MClientCredentials({
          ...credentials,
          token_url: "http://idp.example.com/oauth/token",
        }),
    ).toThrow("token_url must use https (http is allowed only for localhost)");
  });

  it("discovers the token endpoint from the issuer once", async () => {
    const urls: string[] = [];
    const strategy = new M2MClientCredentials({
      ...credentials,
      issuer: "https://idp.example.com/realms/acme/",
      fetch: async (input) => {
        urls.push(String(input));
        if (String(input).endsWith("/.well-known/openid-configuration")) {
          return Response.json({
            issuer: "https://idp.example.com/realms/acme",
            token_endpoint: "https://idp.example.com/realms/acme/protocol/openid-connect/token",
          });
        }
        return Response.json({ access_token: "m2m-token", expires_in: 0 });
      },
    });

    await strategy.refresh();
    await strategy.refresh();

    expect(urls).toEqual([
      "https://idp.example.com/realms/acme/.well-known/openid-configuration",
      "https://idp.example.com/realms/acme/protocol/openid-connect/token",
      "https://idp.example.com/realms/acme/protocol/openid-connect/token",
    ]);
  });

  it("rejects a discovery document for a different issuer", async () => {
    await expect(
      discoverOidcProvider("https://idp.example.com", {
        fetch: async () =>
          Response.json({
            issuer: "https://attacker.example.com",
            token_endpoint: "https://attacker.example.com/token",
          }),
      }),
    ).rejects.toThrow(
      "OIDC discovery for https://idp.example.com returned issuer 'https://attacker.example.com'; they must match",
    );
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
      token_url: "https://idp.example.com/oauth/token",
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
      token_url: "https://idp.example.com/oauth/token",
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
