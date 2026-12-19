import { parse } from "smol-toml";

import { defaultCredentialsPath, defaultFetch, envSecret, readTextFile } from "./runtime.js";
import type { FetchLike, HeadersMap } from "./types.js";
import { asRecord } from "./types.js";

/**
 * Audience of the hosted AgentFlow API.
 *
 * @deprecated No longer applied by default, except with the deprecated
 * `auth0_domain` option. Pass `audience` explicitly when your identity
 * provider requires one.
 */
export const DEFAULT_AUDIENCE = "https://api.useagentflow.co";
/**
 * Auth0 tenant of the hosted AgentFlow service.
 *
 * @deprecated No longer a default. Pass `token_url` or `issuer` for your
 * identity provider, for example `issuer: "https://useagentflow.us.auth0.com/"`.
 */
export const DEFAULT_AUTH0_DOMAIN = "useagentflow.us.auth0.com";
/** Header naming the AgentFlow tenant of a machine request. */
export const TENANT_HEADER = "x-agentflow-tenant";
/** Header naming the user a machine request acts for. */
export const USER_ID_HEADER = "x-agentflow-user-id";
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
 * directly from your identity provider. This provider remains available for compatibility.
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
 * @deprecated Pass the identity provider's access token directly with {@link UserBearer} or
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

/**
 * Where an OAuth2 token endpoint comes from. Pass exactly one option.
 */
export interface TokenEndpointOptions {
  /** OAuth2 token endpoint, for example `https://idp.example.com/oauth/token`. */
  token_url?: string | null;
  /**
   * OpenID Connect issuer. The token endpoint is read from
   * `{issuer}/.well-known/openid-configuration` on first use.
   */
  issuer?: string | null;
  /**
   * Auth0 tenant domain; requests go to `https://{auth0_domain}/oauth/token`.
   *
   * @deprecated Use `token_url` or `issuer`. Removed in the next major version.
   */
  auth0_domain?: string | null;
}

/** Endpoints read from an OpenID Connect discovery document. */
export interface OidcProviderMetadata {
  issuer: string;
  token_endpoint: string;
  device_authorization_endpoint?: string;
}

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

function requireEndpointUrl(value: string, name: string): string {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`${name} must be an absolute URL, got '${value}'`);
  }
  if (
    url.protocol !== "https:" &&
    !(url.protocol === "http:" && LOOPBACK_HOSTS.has(url.hostname))
  ) {
    throw new Error(`${name} must use https (http is allowed only for localhost), got '${value}'`);
  }
  return value;
}

function optionalNonEmpty(value: string | null | undefined, name: string): string | null {
  if (value === undefined || value === null) {
    return null;
  }
  if (value.trim() === "") {
    throw new Error(`${name} must not be empty`);
  }
  return value;
}

function trimTrailingSlashes(value: string): string {
  return value.replace(/\/+$/, "");
}

/**
 * Read an OpenID Connect provider's endpoints from
 * `{issuer}/.well-known/openid-configuration`. The document's `issuer` must
 * match the configured issuer (ignoring a trailing slash).
 */
export async function discoverOidcProvider(
  issuer: string,
  options: { fetch?: FetchLike } = {},
): Promise<OidcProviderMetadata> {
  requireEndpointUrl(issuer, "issuer");
  const fetchImpl = options.fetch ?? defaultFetch();
  const discoveryUrl = `${trimTrailingSlashes(issuer)}/.well-known/openid-configuration`;
  const response = await fetchImpl(discoveryUrl, { headers: { Accept: "application/json" } });
  if (!response.ok) {
    throw new Error(
      `OIDC discovery failed for ${issuer} (${response.status}): ${await response.text()}`,
    );
  }
  const document = asRecord(await response.json(), "OIDC discovery document");
  const advertisedIssuer = document["issuer"];
  if (
    typeof advertisedIssuer !== "string" ||
    trimTrailingSlashes(advertisedIssuer) !== trimTrailingSlashes(issuer)
  ) {
    throw new Error(
      `OIDC discovery for ${issuer} returned issuer '${String(advertisedIssuer)}'; they must match`,
    );
  }
  const tokenEndpoint = document["token_endpoint"];
  if (typeof tokenEndpoint !== "string") {
    throw new Error(`OIDC discovery for ${issuer} did not include token_endpoint`);
  }
  const deviceEndpoint = document["device_authorization_endpoint"];
  if (deviceEndpoint !== undefined && typeof deviceEndpoint !== "string") {
    throw new Error(
      `OIDC discovery for ${issuer} returned a non-string device_authorization_endpoint`,
    );
  }
  return {
    issuer: advertisedIssuer,
    token_endpoint: requireEndpointUrl(tokenEndpoint, "token_endpoint"),
    ...(typeof deviceEndpoint === "string"
      ? {
          device_authorization_endpoint: requireEndpointUrl(
            deviceEndpoint,
            "device_authorization_endpoint",
          ),
        }
      : {}),
  };
}

interface ResolvedTokenEndpoint {
  token_url: string | null;
  issuer: string | null;
  auth0_domain: string | null;
}

function resolveTokenEndpointOptions(options: TokenEndpointOptions): ResolvedTokenEndpoint {
  const tokenUrl = optionalNonEmpty(options.token_url, "token_url");
  const issuer = optionalNonEmpty(options.issuer, "issuer");
  // eslint-disable-next-line @typescript-eslint/no-deprecated -- reads the deprecated alias
  const auth0Domain = optionalNonEmpty(options.auth0_domain, "auth0_domain");
  if (auth0Domain !== null && (tokenUrl !== null || issuer !== null)) {
    throw new Error(
      "Pass either the deprecated `auth0_domain` or `token_url`/`issuer`, not both. " +
        `Replace \`auth0_domain\` with \`token_url: "https://${auth0Domain}/oauth/token"\`.`,
    );
  }
  if (tokenUrl !== null && issuer !== null) {
    throw new Error("Pass either `token_url` or `issuer`, not both.");
  }
  if (auth0Domain !== null) {
    if (!/^[A-Za-z0-9.-]+$/.test(auth0Domain)) {
      throw new Error(
        `auth0_domain must be a bare host name such as tenant.us.auth0.com, got '${auth0Domain}'`,
      );
    }
    console.warn(
      "AgentFlow SDK: `auth0_domain` is deprecated and will be removed in the next major version. " +
        `Configure \`token_url = "https://${auth0Domain}/oauth/token"\` (or \`issuer\`) instead.`,
    );
    return {
      token_url: requireEndpointUrl(`https://${auth0Domain}/oauth/token`, "auth0_domain"),
      issuer: null,
      auth0_domain: auth0Domain,
    };
  }
  return {
    token_url: tokenUrl === null ? null : requireEndpointUrl(tokenUrl, "token_url"),
    issuer: issuer === null ? null : requireEndpointUrl(issuer, "issuer"),
    auth0_domain: null,
  };
}

const MISSING_TOKEN_ENDPOINT =
  "pass `token_url` (your identity provider's OAuth2 token endpoint) or `issuer` (an OpenID Connect issuer)";

/** Resolves the token endpoint once, discovering it from the issuer when needed. */
class TokenEndpoint {
  private discovered: Promise<string> | null = null;

  constructor(
    private readonly configured: ResolvedTokenEndpoint,
    private readonly fetchImpl: FetchLike,
  ) {}

  async url(purpose: string): Promise<string> {
    if (this.configured.token_url !== null) {
      return this.configured.token_url;
    }
    const issuer = this.configured.issuer;
    if (issuer === null) {
      throw new Error(`${purpose} needs a token endpoint: ${MISSING_TOKEN_ENDPOINT}`);
    }
    this.discovered ??= discoverOidcProvider(issuer, { fetch: this.fetchImpl }).then(
      (metadata) => metadata.token_endpoint,
      (error: unknown) => {
        this.discovered = null;
        throw error;
      },
    );
    return this.discovered;
  }
}

function formBody(fields: Record<string, string | null>): URLSearchParams {
  const body = new URLSearchParams();
  for (const [key, value] of Object.entries(fields)) {
    if (value !== null) {
      body.set(key, value);
    }
  }
  return body;
}

async function postTokenForm(
  fetchImpl: FetchLike,
  url: string,
  fields: Record<string, string | null>,
): Promise<TokenResponse> {
  // RFC 6749 section 4: token requests are application/x-www-form-urlencoded.
  const response = await fetchImpl(url, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded", Accept: "application/json" },
    body: formBody(fields),
  });
  return readTokenResponse(response);
}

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
      ...(this.tenant ? { [TENANT_HEADER]: this.tenant } : {}),
      ...(this.delegated_user_id ? { [USER_ID_HEADER]: this.delegated_user_id } : {}),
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
  client_id: string | null;
  readonly token_url: string | null;
  readonly issuer: string | null;
  /** @deprecated Use `token_url` or `issuer`. */
  readonly auth0_domain: string | null;
  private readonly endpoint: TokenEndpoint;
  private readonly fetchImpl: FetchLike;

  constructor(
    options: {
      token: string;
      refresh_token?: string | null;
      client_id?: string | null;
      fetch?: FetchLike;
    } & TokenEndpointOptions,
  ) {
    const endpoint = resolveTokenEndpointOptions(options);
    this.token = options.token;
    this.refresh_token = options.refresh_token ?? null;
    this.client_id = options.client_id ?? null;
    this.token_url = endpoint.token_url;
    this.issuer = endpoint.issuer;
    // eslint-disable-next-line @typescript-eslint/no-deprecated -- keeps the deprecated alias readable
    this.auth0_domain = endpoint.auth0_domain;
    this.fetchImpl = options.fetch ?? defaultFetch();
    this.endpoint = new TokenEndpoint(endpoint, this.fetchImpl);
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
    const url = await this.endpoint.url("Refreshing a user bearer token");
    const data = await postTokenForm(this.fetchImpl, url, {
      grant_type: "refresh_token",
      refresh_token: this.refresh_token,
      client_id: this.client_id,
    });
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

/**
 * OAuth2 client-credentials auth for machine callers. Sends the tenant and
 * acting user as `x-agentflow-tenant` and `x-agentflow-user-id`.
 */
export class M2MClientCredentials implements AuthStrategy {
  readonly client_id: string;
  readonly client_secret: string;
  readonly tenant: string;
  readonly on_behalf_of: string;
  readonly scope: string | null;
  readonly audience: string | null;
  readonly token_url: string | null;
  readonly issuer: string | null;
  /** @deprecated Use `token_url` or `issuer`. */
  readonly auth0_domain: string | null;
  private readonly endpoint: TokenEndpoint;
  private readonly tokenCache = new CachedToken();
  private readonly fetchImpl: FetchLike;
  private inflightRefresh: Promise<void> | null = null;

  constructor(
    options: {
      client_id: string;
      client_secret: string;
      tenant: string;
      on_behalf_of: string;
      scope?: string | null;
      /** Sent only when set. Defaults to {@link DEFAULT_AUDIENCE} only with the deprecated `auth0_domain`. */
      audience?: string | null;
      fetch?: FetchLike;
    } & TokenEndpointOptions,
  ) {
    if (!options.client_id || !options.client_secret) {
      throw new Error("M2M auth requires both `client_id` and `client_secret`");
    }
    if (!options.tenant) {
      throw new Error(`M2M auth requires \`tenant\` (sent as the ${TENANT_HEADER} header)`);
    }
    if (!options.on_behalf_of) {
      throw new Error(`M2M auth requires \`on_behalf_of\` (sent as the ${USER_ID_HEADER} header)`);
    }
    const endpoint = resolveTokenEndpointOptions(options);
    if (endpoint.token_url === null && endpoint.issuer === null) {
      throw new Error(`M2M auth requires a token endpoint: ${MISSING_TOKEN_ENDPOINT}`);
    }
    this.client_id = options.client_id;
    this.client_secret = options.client_secret;
    this.tenant = options.tenant;
    this.on_behalf_of = options.on_behalf_of;
    this.scope = options.scope ?? null;
    this.audience =
      // eslint-disable-next-line @typescript-eslint/no-deprecated -- legacy alias keeps its old default
      options.audience ?? (endpoint.auth0_domain !== null ? DEFAULT_AUDIENCE : null);
    this.token_url = endpoint.token_url;
    this.issuer = endpoint.issuer;
    // eslint-disable-next-line @typescript-eslint/no-deprecated -- keeps the deprecated alias readable
    this.auth0_domain = endpoint.auth0_domain;
    this.fetchImpl = options.fetch ?? defaultFetch();
    this.endpoint = new TokenEndpoint(endpoint, this.fetchImpl);
  }

  async headers(): Promise<HeadersMap> {
    if (!this.tokenCache.isValid()) {
      await this.refresh();
    }
    return {
      Authorization: `Bearer ${this.tokenCache.token}`,
      [TENANT_HEADER]: this.tenant,
      [USER_ID_HEADER]: this.on_behalf_of,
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
    const url = await this.endpoint.url("M2M auth");
    const data = await postTokenForm(this.fetchImpl, url, {
      grant_type: "client_credentials",
      client_id: this.client_id,
      client_secret: this.client_secret,
      audience: this.audience,
      scope: this.scope,
    });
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

/**
 * Load a saved profile. Supported `strategy` values:
 *
 * - `user` (default): `access_token`, optional `refresh_token` and `client_id`, and
 *   `token_url` or `issuer` for refreshes.
 * - `m2m`: client credentials with `token_url` or `issuer`, `tenant` and `on_behalf_of`.
 * - `bearer`: a static token from `access_token` or the variable named by
 *   `access_token_env`, with optional `tenant` and `on_behalf_of` headers.
 * - `dev`: no credentials, for a local server running with `DEV_AUTH_BYPASS=true`.
 *
 * Profiles saved with the deprecated `auth0_domain` still load and print a
 * deprecation warning.
 */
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
        refresh_token: optionalProfileString(cfg, "refresh_token", name),
        client_id: optionalProfileString(cfg, "client_id", name),
        ...profileTokenEndpoint(cfg, name),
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
        scope: optionalProfileString(cfg, "scope", name),
        audience: optionalProfileString(cfg, "audience", name),
        ...profileTokenEndpoint(cfg, name),
      }),
    };
  }
  if (kind === "bearer") {
    const inline = optionalProfileString(cfg, "access_token", name);
    const tokenEnv = optionalProfileString(cfg, "access_token_env", name);
    if ((inline === null) === (tokenEnv === null)) {
      throw new Error(
        `Profile '${name}' is bearer and needs exactly one of access_token or access_token_env`,
      );
    }
    const token = inline ?? envSecret(tokenEnv ?? "");
    if (!token) {
      throw new Error(`Profile '${name}' is bearer but ${String(tokenEnv)} is not set`);
    }
    return {
      name,
      endpoint,
      strategy: new TokenProviderAuthStrategy({
        provider: new StaticBearerTokenProvider(token),
        tenant: optionalProfileString(cfg, "tenant", name),
        delegated_user_id: optionalProfileString(cfg, "on_behalf_of", name),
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

function profileTokenEndpoint(
  record: Record<string, unknown>,
  profile: string,
): TokenEndpointOptions {
  return {
    token_url: optionalProfileString(record, "token_url", profile),
    issuer: optionalProfileString(record, "issuer", profile),
    auth0_domain: optionalProfileString(record, "auth0_domain", profile),
  };
}

function optionalProfileString(
  record: Record<string, unknown>,
  key: string,
  profile: string,
): string | null {
  const value = record[key];
  if (value === undefined) {
    return null;
  }
  if (typeof value !== "string") {
    throw new Error(`Profile '${profile}' field ${key} must be a string`);
  }
  return value;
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
