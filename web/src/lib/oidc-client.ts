import type { Configuration, IDToken } from "openid-client";
import { isLoopbackHttp } from "./runtime-config.ts";
import type { SignInClient, SignInProfile } from "./sign-in-client.ts";

export interface OidcClientOptions {
  issuer: string;
  clientId: string;
  audience: string | null;
  redirectUri: string;
  scope: string;
}

interface StoredSession {
  accessToken: string;
  refreshToken?: string;
  expiresAt: number | null;
  profile: SignInProfile & { sub: string };
}

interface SignInTransaction {
  state: string;
  nonce: string;
  codeVerifier: string;
  appState: unknown;
}

type TokenResponse = { access_token: string; refresh_token?: string; expiresIn(): number | undefined };

const refreshMarginMs = 30_000;
const clockToleranceSeconds = 60;
const protocol = () => import("openid-client");

function storedRecord(storage: Storage, key: string): Record<string, unknown> | null {
  try {
    const value: unknown = JSON.parse(storage.getItem(key) ?? "null");
    return typeof value === "object" && value !== null ? value as Record<string, unknown> : null;
  } catch { return null; }
}

function isSession(value: Record<string, unknown> | null): value is Record<string, unknown> & StoredSession {
  const profile = value?.profile as { sub?: unknown } | null | undefined;
  return value !== null && typeof value.accessToken === "string" && Boolean(value.accessToken) &&
    (value.refreshToken === undefined || typeof value.refreshToken === "string") &&
    (value.expiresAt === null || typeof value.expiresAt === "number") &&
    typeof profile?.sub === "string" && Boolean(profile.sub);
}

function isTransaction(value: Record<string, unknown> | null): value is Record<string, unknown> & SignInTransaction {
  return value !== null && [value.state, value.nonce, value.codeVerifier].every(item => typeof item === "string" && item);
}

function isFresh(session: StoredSession) {
  return session.expiresAt === null || session.expiresAt - refreshMarginMs > Date.now();
}

function storedTokens(tokens: TokenResponse, previousRefreshToken?: string) {
  const expiresIn = tokens.expiresIn();
  return {
    accessToken: tokens.access_token,
    refreshToken: tokens.refresh_token ?? previousRefreshToken,
    expiresAt: expiresIn === undefined ? null : Date.now() + expiresIn * 1000,
  };
}

function profileOf(claims: IDToken): StoredSession["profile"] {
  const text = (value: unknown) => typeof value === "string" ? value : undefined;
  return { sub: claims.sub, name: text(claims.name), nickname: text(claims.nickname) ?? text(claims.preferred_username), email: text(claims.email) };
}

function withoutResponse(action: string, error: unknown) {
  const { error: oauthCode, code } = error as { error?: unknown; code?: unknown };
  const reason = [oauthCode, code].find(value => typeof value === "string");
  return new Error(reason ? `${action} (${reason}).` : `${action}.`);
}

export function createOidcClient(options: OidcClientOptions): SignInClient {
  const { issuer, clientId, audience, redirectUri, scope } = options;
  const sessionKey = `agentflow.oidc.session:${JSON.stringify([issuer, clientId, audience, scope])}`;
  const transactionKey = `agentflow.oidc.sign-in:${JSON.stringify([issuer, clientId])}`;
  let discovered: Promise<Configuration> | null = null;

  async function discover() {
    const { allowInsecureRequests, clockTolerance, discovery, None } = await protocol();
    const configuration = await discovery(new URL(issuer), clientId, { [clockTolerance]: clockToleranceSeconds }, None(),
      { execute: isLoopbackHttp(issuer) ? [allowInsecureRequests] : [] });
    if (configuration.serverMetadata().issuer !== issuer) throw new Error("The discovered issuer is not the configured issuer.");
    return configuration;
  }

  function provider() {
    discovered ??= discover().catch((error: unknown) => {
      discovered = null;
      throw withoutResponse("The identity provider configuration could not be used", error);
    });
    return discovered;
  }

  function readSession(): StoredSession | null {
    const value = storedRecord(localStorage, sessionKey);
    return isSession(value) ? value : null;
  }

  function writeSession(session: StoredSession) { localStorage.setItem(sessionKey, JSON.stringify(session)); }

  function exclusively<Result>(work: () => Promise<Result>): Promise<Result> {
    return navigator.locks.request(sessionKey, work) as Promise<Result>;
  }

  async function refreshed(held: StoredSession | null): Promise<StoredSession | null> {
    const configuration = await provider();
    const { refreshTokenGrant, ResponseBodyError } = await protocol();
    return exclusively(async () => {
      const current = readSession();
      if (!current || current.accessToken !== held?.accessToken && isFresh(current)) return current;
      if (!current.refreshToken) { localStorage.removeItem(sessionKey); return null; }
      let tokens: Awaited<ReturnType<typeof refreshTokenGrant>>;
      try {
        tokens = await refreshTokenGrant(configuration, current.refreshToken);
      } catch (error) {
        if (error instanceof ResponseBodyError && error.error === "invalid_grant") { localStorage.removeItem(sessionKey); return null; }
        throw withoutResponse("The session could not be renewed", error);
      }
      const subject = tokens.claims()?.sub;
      if (subject !== undefined && subject !== current.profile.sub) { localStorage.removeItem(sessionKey); return null; }
      const next = { ...storedTokens(tokens, current.refreshToken), profile: current.profile };
      writeSession(next);
      return next;
    });
  }

  return {
    async loginWithRedirect({ appState, authorizationParams }) {
      if (authorizationParams?.organization) throw new Error("Organization sign-in links need the Auth0 provider.");
      const configuration = await provider();
      const { buildAuthorizationUrl, calculatePKCECodeChallenge, randomNonce, randomPKCECodeVerifier, randomState } = await protocol();
      const transaction: SignInTransaction = { state: randomState(), nonce: randomNonce(), codeVerifier: randomPKCECodeVerifier(), appState };
      const url = buildAuthorizationUrl(configuration, {
        redirect_uri: redirectUri, scope, state: transaction.state, nonce: transaction.nonce,
        code_challenge: await calculatePKCECodeChallenge(transaction.codeVerifier), code_challenge_method: "S256",
        ...(audience ? { audience } : {}),
      });
      sessionStorage.setItem(transactionKey, JSON.stringify(transaction));
      window.location.assign(url);
    },

    async handleRedirectCallback(url) {
      const transaction = storedRecord(sessionStorage, transactionKey);
      sessionStorage.removeItem(transactionKey);
      if (!isTransaction(transaction)) throw new Error("This sign-in was not started in this tab.");
      const configuration = await provider();
      const { authorizationCodeGrant } = await protocol();
      try {
        const tokens = await authorizationCodeGrant(configuration, new URL(url), {
          pkceCodeVerifier: transaction.codeVerifier, expectedState: transaction.state,
          expectedNonce: transaction.nonce, idTokenExpected: true,
        });
        const session = { ...storedTokens(tokens), profile: profileOf(tokens.claims()!) };
        await exclusively(async () => writeSession(session));
      } catch (error) {
        throw withoutResponse("Sign-in could not be completed", error);
      }
      return { appState: transaction.appState };
    },

    async checkSession() {
      const session = readSession();
      if (session && !isFresh(session)) await refreshed(session);
    },

    async isAuthenticated() {
      const session = readSession();
      return session !== null && isFresh(session);
    },

    async getTokenSilently({ cacheMode = "on" } = {}) {
      const held = readSession();
      const session = held && cacheMode === "on" && isFresh(held) ? held : await refreshed(held);
      if (!session) throw new Error("The session has ended. Sign in again.");
      return session.accessToken;
    },

    async getUser() { return readSession()?.profile; },

    async logout({ logoutParams: { returnTo } }) {
      await exclusively(async () => localStorage.removeItem(sessionKey));
      const configuration = await provider();
      const { buildEndSessionUrl } = await protocol();
      window.location.assign(configuration.serverMetadata().end_session_endpoint
        ? buildEndSessionUrl(configuration, { post_logout_redirect_uri: returnTo }) : returnTo);
    },
  };
}
