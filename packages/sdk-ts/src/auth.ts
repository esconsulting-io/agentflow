import { parse } from "smol-toml";

import { defaultCredentialsPath, defaultFetch, envSecret, readTextFile } from "./runtime.js";
import type { FetchLike, HeadersMap } from "./types.js";
import { asRecord } from "./types.js";

export const DEFAULT_AUDIENCE = "https://api.useagentflow.co";
export const DEFAULT_AUTH0_DOMAIN = "useagentflow.us.auth0.com";
export const DEFAULT_CLI_CLIENT_ID_ENV = "AGENTFLOW_CLI_CLIENT_ID";
export const DEFAULT_CREDENTIALS_PATH = defaultCredentialsPath();

export interface AuthStrategy {
  headers(): Promise<HeadersMap>;
  refresh(): Promise<void>;
}

export interface AccessToken {
  accessToken: string;
  tokenType: "Bearer";
  expiresAt?: number;
  scope?: string;
}

export interface TokenProvider {
  getToken(): Promise<AccessToken>;
  refresh?(): Promise<AccessToken>;
}

/** Scope granting tenant-admin privileges. */
export interface TokenCache {
  get(key: string): Promise<AccessToken | null> | AccessToken | null;
  set(key: string, token: AccessToken): Promise<void> | void;
  delete?(key: string): Promise<void> | void;
}

interface TokenResponse {
  access_token: string;
  refresh_token?: string;
  expires_in?: number;
  token_type?: string;
  scope?: string;
}

async function readTokenResponse(response: Response): Promise<TokenResponse> {
  if (!response.ok) {
    throw new Error(`Token request failed (${response.status}): ${await response.text()}`);
  }
  const data = asRecord(await response.json(), "token response");
  const token = data["access_token"];
  if (typeof token !== "string" || token.length === 0) {
    throw new Error("Token response did not include access_token");
  }
  const refresh = data["refresh_token"];
  const expires = data["expires_in"];
  const tokenType = data["token_type"];
  const scope = data["scope"];
  return {
    access_token: token,
    ...(typeof refresh === "string" ? { refresh_token: refresh } : {}),
    ...(typeof expires === "number" ? { expires_in: expires } : {}),
    ...(typeof tokenType === "string" ? { token_type: tokenType } : {}),
    ...(typeof scope === "string" ? { scope } : {}),
  };
}

function accessTokenFromResponse(data: TokenResponse): AccessToken {
  return {
    accessToken: data.access_token,
    tokenType: "Bearer",
    ...(typeof data.expires_in === "number"
      ? { expiresAt: Date.now() / 1000 + data.expires_in }
      : {}),
    ...(data.scope ? { scope: data.scope } : {}),
  };
}

function isAccessTokenValid(token: AccessToken | null, skewSeconds = 60): token is AccessToken {
  return (
    token !== null &&
    (token.expiresAt === undefined || Date.now() / 1000 + skewSeconds < token.expiresAt)
  );
}

function normalizeBaseUrl(url: string): string {
  const trimmed = url.trim();
  if (!trimmed) {
    throw new Error("auth_service_url is required");
  }
  return trimmed.replace(/\/+$/, "");
}

function tokenCacheKey(parts: Record<string, string | null | undefined>): string {
  return Object.entries(parts)
    .filter(([, value]) => typeof value === "string" && value.length > 0)
    .map(([key, value]) => `${key}=${value}`)
    .join("|");
}

export class MemoryTokenCache implements TokenCache {
  private readonly tokens = new Map<string, AccessToken>();

  get(key: string): AccessToken | null {
    return this.tokens.get(key) ?? null;
  }

  set(key: string, token: AccessToken): void {
    this.tokens.set(key, token);
  }

  delete(key: string): void {
    this.tokens.delete(key);
  }
}

export class StaticBearerTokenProvider implements TokenProvider {
  private readonly token: AccessToken;

  constructor(token: string | AccessToken) {
    this.token =
      typeof token === "string"
        ? {
            accessToken: token,
            tokenType: "Bearer",
          }
        : token;
  }

  async getToken(): Promise<AccessToken> {
    return this.token;
  }
}

/* eslint-disable @typescript-eslint/no-deprecated -- legacy provider implementation */
/**
 * Legacy token provider for deployments that still broker machine credentials
 * through agentflow-auth.
 *
 * @deprecated Prefer {@link M2MClientCredentials}, which obtains machine tokens
 * directly from Auth0. This provider remains available for compatibility.
 */
export class AgentFlowAuthClientCredentialsProvider implements TokenProvider {
  /** @deprecated Legacy agentflow-auth broker URL. */
  readonly auth_service_url: string;
  readonly client_id: string;
  readonly client_secret: string;
  readonly audience: string;
  readonly scope: string | null;
  readonly tenant: string | null;
  readonly account_id: string | null;
  private readonly cacheKey: string;
  private readonly cache: TokenCache | null;
  private readonly fetchImpl: FetchLike;
  private inflightRefresh: Promise<AccessToken> | null = null;

  constructor(options: {
    /** @deprecated Legacy agentflow-auth broker URL. */
    auth_service_url: string;
    client_id: string;
    client_secret: string;
    audience?: string | null;
    scope?: string | null;
    tenant?: string | null;
    account_id?: string | null;
    cache?: TokenCache | null;
    cache_key?: string | null;
    fetch?: FetchLike;
  }) {
    if (!options.client_id || !options.client_secret) {
      throw new Error(
        "Auth-service client credentials require both `client_id` and `client_secret`",
      );
    }
    this.auth_service_url = normalizeBaseUrl(options.auth_service_url);
    this.client_id = options.client_id;
    this.client_secret = options.client_secret;
    this.audience = options.audience ?? DEFAULT_AUDIENCE;
    this.scope = options.scope ?? null;
    this.tenant = options.tenant ?? null;
    this.account_id = options.account_id ?? null;
    this.cache = options.cache ?? null;
    this.cacheKey =
      options.cache_key ??
      tokenCacheKey({
        kind: "client_credentials",
        auth_service_url: this.auth_service_url,
        client_id: this.client_id,
        audience: this.audience,
        scope: this.scope,
        tenant: this.tenant,
        account_id: this.account_id,
      });
    this.fetchImpl = options.fetch ?? defaultFetch();
  }

  async getToken(): Promise<AccessToken> {
    const cached = this.cache ? await this.cache.get(this.cacheKey) : null;
    if (isAccessTokenValid(cached)) {
      return cached;
    }
    return this.refresh();
  }

  async refresh(): Promise<AccessToken> {
    // Coalesce concurrent refreshes into a single token fetch; clear on settle.
    const existing = this.inflightRefresh;
    if (existing) {
      return existing;
    }
    const pending = this.fetchToken().finally(() => {
      this.inflightRefresh = null;
    });
    this.inflightRefresh = pending;
    return pending;
  }

  private async fetchToken(): Promise<AccessToken> {
    const response = await this.fetchImpl(`${this.auth_service_url}/oauth/token`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({
        grant_type: "client_credentials",
        client_id: this.client_id,
        client_secret: this.client_secret,
        audience: this.audience,
        ...(this.scope ? { scope: this.scope } : {}),
        ...(this.tenant ? { tenant: this.tenant } : {}),
        ...(this.account_id ? { account_id: this.account_id } : {}),
      }),
    });
    const token = accessTokenFromResponse(await readTokenResponse(response));
    await this.cache?.set(this.cacheKey, token);
    return token;
  }
}

/**
 * Legacy token provider for hosts that exchange an Auth0 user token through
 * agentflow-auth.
 *
 * @deprecated Pass the Auth0 access token directly with {@link UserBearer} or
 * the `access_token` client option. This provider remains available for
 * compatibility.
 */
export class AgentFlowAuthExchangeProvider implements TokenProvider {
  /** @deprecated Legacy agentflow-auth broker URL. */
  readonly auth_service_url: string;
  readonly audience: string | null;
  readonly tenant: string | null;
  readonly account_id: string | null;
  readonly account_slug: string | null;
  private readonly auth0AccessToken: string | (() => Promise<string>);
  private readonly cacheKey: string;
  private readonly cache: TokenCache | null;
  private readonly fetchImpl: FetchLike;
  private inflightRefresh: Promise<AccessToken> | null = null;

  constructor(options: {
    /** @deprecated Legacy agentflow-auth broker URL. */
    auth_service_url: string;
    auth0_access_token: string | (() => Promise<string>);
    audience?: string | null;
    tenant?: string | null;
    account_id?: string | null;
    account_slug?: string | null;
    cache?: TokenCache | null;
    cache_key?: string | null;
    fetch?: FetchLike;
  }) {
    this.auth_service_url = normalizeBaseUrl(options.auth_service_url);
    this.auth0AccessToken = options.auth0_access_token;
    this.audience = options.audience ?? null;
    this.tenant = options.tenant ?? null;
    this.account_id = options.account_id ?? null;
    this.account_slug = options.account_slug ?? null;
    this.cache = options.cache ?? null;
    this.cacheKey =
      options.cache_key ??
      tokenCacheKey({
        kind: "user_exchange",
        auth_service_url: this.auth_service_url,
        audience: this.audience,
        tenant: this.tenant,
        account_id: this.account_id,
        account_slug: this.account_slug,
      });
    this.fetchImpl = options.fetch ?? defaultFetch();
  }

  async getToken(): Promise<AccessToken> {
    const cached = this.cache ? await this.cache.get(this.cacheKey) : null;
    if (isAccessTokenValid(cached)) {
      return cached;
    }
    return this.refresh();
  }

  async refresh(): Promise<AccessToken> {
    // Coalesce concurrent refreshes into a single exchange; clear on settle.
    const existing = this.inflightRefresh;
    if (existing) {
      return existing;
    }
    const pending = this.fetchToken().finally(() => {
      this.inflightRefresh = null;
    });
    this.inflightRefresh = pending;
    return pending;
  }

  private async fetchToken(): Promise<AccessToken> {
    const auth0Token =
      typeof this.auth0AccessToken === "function"
        ? await this.auth0AccessToken()
        : this.auth0AccessToken;
    const response = await this.fetchImpl(`${this.auth_service_url}/v1/auth/exchange`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        Authorization: `Bearer ${auth0Token}`,
      },
      body: JSON.stringify({
        ...(this.audience ? { audience: this.audience } : {}),
        ...(this.tenant ? { tenant: this.tenant } : {}),
        ...(this.account_id ? { account_id: this.account_id } : {}),
        ...(this.account_slug ? { account_slug: this.account_slug } : {}),
      }),
    });
    const token = accessTokenFromResponse(await readTokenResponse(response));
    await this.cache?.set(this.cacheKey, token);
    return token;
  }
}
/* eslint-enable @typescript-eslint/no-deprecated */

export class TokenProviderAuthStrategy implements AuthStrategy {
  private readonly provider: TokenProvider;
  private readonly tenant: string | null;
  private readonly delegated_user_id: string | null;
  private readonly extra_headers: HeadersMap;

  constructor(options: {
    provider: TokenProvider;
    tenant?: string | null;
    delegated_user_id?: string | null;
    extra_headers?: HeadersMap | null;
  }) {
    this.provider = options.provider;
    this.tenant = options.tenant ?? null;
    this.delegated_user_id = options.delegated_user_id ?? null;
    this.extra_headers = options.extra_headers ?? {};
  }

  async headers(): Promise<HeadersMap> {
    const token = await this.provider.getToken();
    return {
      Authorization: `${token.tokenType} ${token.accessToken}`,
      ...(this.tenant ? { "snc-tenant": this.tenant } : {}),
      ...(this.delegated_user_id ? { "snc-userid": this.delegated_user_id } : {}),
      ...this.extra_headers,
    };
  }

  async refresh(): Promise<void> {
    await this.provider.refresh?.();
  }
}

export class UserBearer implements AuthStrategy {
  token: string;
  refresh_token: string | null;
  auth0_domain: string;
  client_id: string | null;
  private readonly fetchImpl: FetchLike;

  constructor(options: {
    token: string;
    refresh_token?: string | null;
    auth0_domain?: string;
    client_id?: string | null;
    fetch?: FetchLike;
  }) {
    this.token = options.token;
    this.refresh_token = options.refresh_token ?? null;
    this.auth0_domain = options.auth0_domain ?? DEFAULT_AUTH0_DOMAIN;
    this.client_id = options.client_id ?? null;
    this.fetchImpl = options.fetch ?? defaultFetch();
  }

  async headers(): Promise<HeadersMap> {
    return { Authorization: `Bearer ${this.token}` };
  }

  async refresh(): Promise<void> {
    if (!this.refresh_token) {
      return;
    }
    if (!this.client_id) {
      throw new Error("client_id is required to refresh a user bearer token");
    }
    const response = await this.fetchImpl(`https://${this.auth0_domain}/oauth/token`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({
        grant_type: "refresh_token",
        refresh_token: this.refresh_token,
        client_id: this.client_id,
      }),
    });
    const data = await readTokenResponse(response);
    this.token = data.access_token;
    if (data.refresh_token) {
      this.refresh_token = data.refresh_token;
    }
  }
}

class CachedToken {
  token: string | null = null;
  expires_at = 0;

  isValid(skewSeconds = 60): boolean {
    return this.token !== null && Date.now() / 1000 + skewSeconds < this.expires_at;
  }

  set(token: string, expiresInSeconds: number): void {
    this.token = token;
    this.expires_at = Date.now() / 1000 + expiresInSeconds;
  }
}

export class M2MClientCredentials implements AuthStrategy {
  readonly client_id: string;
  readonly client_secret: string;
  readonly tenant: string;
  readonly on_behalf_of: string;
  readonly scope: string | null;
  readonly audience: string;
  readonly auth0_domain: string;
  private readonly tokenCache = new CachedToken();
  private readonly fetchImpl: FetchLike;
  private inflightRefresh: Promise<void> | null = null;

  constructor(options: {
    client_id: string;
    client_secret: string;
    tenant: string;
    on_behalf_of: string;
    scope?: string | null;
    audience?: string;
    auth0_domain?: string;
    fetch?: FetchLike;
  }) {
    if (!options.client_id || !options.client_secret) {
      throw new Error("M2M auth requires both `client_id` and `client_secret`");
    }
    if (!options.tenant) {
      throw new Error("M2M auth requires `tenant` (matches the snc-tenant header)");
    }
    if (!options.on_behalf_of) {
      throw new Error("M2M auth requires `on_behalf_of` (sets the snc-userid header)");
    }
    this.client_id = options.client_id;
    this.client_secret = options.client_secret;
    this.tenant = options.tenant;
    this.on_behalf_of = options.on_behalf_of;
    this.scope = options.scope ?? null;
    this.audience = options.audience ?? DEFAULT_AUDIENCE;
    this.auth0_domain = options.auth0_domain ?? DEFAULT_AUTH0_DOMAIN;
    this.fetchImpl = options.fetch ?? defaultFetch();
  }

  async headers(): Promise<HeadersMap> {
    if (!this.tokenCache.isValid()) {
      await this.refresh();
    }
    return {
      Authorization: `Bearer ${this.tokenCache.token}`,
      "snc-tenant": this.tenant,
      "snc-userid": this.on_behalf_of,
    };
  }

  async refresh(): Promise<void> {
    // Share a single in-flight refresh so parallel requests hitting an expired
    // token trigger exactly one token fetch. The promise is cleared on settle
    // (success or failure) so a later refresh starts fresh.
    const existing = this.inflightRefresh;
    if (existing) {
      return existing;
    }
    const pending = this.fetchToken().finally(() => {
      this.inflightRefresh = null;
    });
    this.inflightRefresh = pending;
    return pending;
  }

  private async fetchToken(): Promise<void> {
    const response = await this.fetchImpl(`https://${this.auth0_domain}/oauth/token`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({
        grant_type: "client_credentials",
        client_id: this.client_id,
        client_secret: this.client_secret,
        audience: this.audience,
        ...(this.scope ? { scope: this.scope } : {}),
      }),
    });
    const data = await readTokenResponse(response);
    this.tokenCache.set(data.access_token, data.expires_in ?? 3600);
  }
}

export class DevBypass implements AuthStrategy {
  async headers(): Promise<HeadersMap> {
    return {};
  }

  async refresh(): Promise<void> {
    return;
  }
}

export interface Profile {
  name: string;
  endpoint: string;
  strategy: AuthStrategy;
}

export function loadProfile(name: string, options: { path?: string } = {}): Profile {
  const path = options.path ?? DEFAULT_CREDENTIALS_PATH;
  const raw = parse(readTextFile(path));
  const profiles = asRecord(asRecord(raw, "credentials")["profiles"], "profiles");
  const cfg = asRecord(profiles[name], `profile ${name}`);
  const endpoint = cfg["endpoint"];
  if (typeof endpoint !== "string") {
    throw new Error(`Profile '${name}' is missing endpoint`);
  }
  const kind = typeof cfg["strategy"] === "string" ? cfg["strategy"] : "user";
  if (kind === "user") {
    const accessToken = cfg["access_token"] ?? cfg["api_key"];
    if (typeof accessToken !== "string") {
      throw new Error(`Profile '${name}' is missing access_token`);
    }
    return {
      name,
      endpoint,
      strategy: new UserBearer({
        token: accessToken,
        refresh_token: typeof cfg["refresh_token"] === "string" ? cfg["refresh_token"] : null,
        client_id: typeof cfg["client_id"] === "string" ? cfg["client_id"] : null,
        auth0_domain:
          typeof cfg["auth0_domain"] === "string" ? cfg["auth0_domain"] : DEFAULT_AUTH0_DOMAIN,
      }),
    };
  }
  if (kind === "m2m") {
    const secretEnv =
      typeof cfg["client_secret_env"] === "string" ? cfg["client_secret_env"] : null;
    const secret =
      typeof cfg["client_secret"] === "string"
        ? cfg["client_secret"]
        : secretEnv
          ? envSecret(secretEnv)
          : undefined;
    if (!secret) {
      throw new Error(
        `Profile '${name}' is m2m but the client secret is missing` +
          (secretEnv ? ` (set ${secretEnv} or client_secret in the profile)` : ""),
      );
    }
    return {
      name,
      endpoint,
      strategy: new M2MClientCredentials({
        client_id: requireProfileString(cfg, "client_id", name),
        client_secret: secret,
        tenant: requireProfileString(cfg, "tenant", name),
        on_behalf_of: requireProfileString(cfg, "on_behalf_of", name),
        scope: typeof cfg["scope"] === "string" ? cfg["scope"] : null,
        audience: typeof cfg["audience"] === "string" ? cfg["audience"] : DEFAULT_AUDIENCE,
        auth0_domain:
          typeof cfg["auth0_domain"] === "string" ? cfg["auth0_domain"] : DEFAULT_AUTH0_DOMAIN,
      }),
    };
  }
  /* eslint-disable @typescript-eslint/no-deprecated -- legacy profile compatibility */
  if (kind === "agentflow_auth" || kind === "auth-service") {
    const secretEnv =
      typeof cfg["client_secret_env"] === "string" ? cfg["client_secret_env"] : null;
    const secret =
      typeof cfg["client_secret"] === "string"
        ? cfg["client_secret"]
        : secretEnv
          ? envSecret(secretEnv)
          : undefined;
    if (!secret) {
      throw new Error(
        `Profile '${name}' is ${kind} but the client secret is missing` +
          (secretEnv ? ` (set ${secretEnv} or client_secret in the profile)` : ""),
      );
    }
    const tenant = typeof cfg["tenant"] === "string" ? cfg["tenant"] : null;
    return {
      name,
      endpoint,
      strategy: new TokenProviderAuthStrategy({
        provider: new AgentFlowAuthClientCredentialsProvider({
          auth_service_url: requireProfileString(cfg, "auth_service_url", name),
          client_id: requireProfileString(cfg, "client_id", name),
          client_secret: secret,
          tenant,
          account_id: typeof cfg["account_id"] === "string" ? cfg["account_id"] : null,
          scope: typeof cfg["scope"] === "string" ? cfg["scope"] : null,
          audience: typeof cfg["audience"] === "string" ? cfg["audience"] : DEFAULT_AUDIENCE,
        }),
        tenant,
        delegated_user_id:
          typeof cfg["delegated_user_id"] === "string" ? cfg["delegated_user_id"] : null,
      }),
    };
  }
  /* eslint-enable @typescript-eslint/no-deprecated */
  if (kind === "dev") {
    return { name, endpoint, strategy: new DevBypass() };
  }
  throw new Error(`Unknown strategy '${kind}' in profile '${name}'`);
}

function requireProfileString(
  record: Record<string, unknown>,
  key: string,
  profile: string,
): string {
  const value = record[key];
  if (typeof value !== "string" || value.length === 0) {
    throw new Error(`Profile '${profile}' is missing ${key}`);
  }
  return value;
}
