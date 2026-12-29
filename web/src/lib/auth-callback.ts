import { safeReturnTo } from "./auth-session.ts";
import type { SignInClient } from "./sign-in-client.ts";
import { hasAuthSettings, type RuntimeConfig } from "./runtime-config.ts";

type CallbackClient = Pick<SignInClient, "handleRedirectCallback" | "isAuthenticated" | "getUser">;

export type CallbackResult = { status: "authenticated"; returnTo: string } | { status: "error" };

export function createCallbackHandler(getClient: (config: RuntimeConfig, origin: string) => CallbackClient) {
  const jobs = new WeakMap<CallbackClient, { url: string; promise: Promise<CallbackResult> }>();
  const failed = (): Promise<CallbackResult> => Promise.resolve({ status: "error" });

  return function complete(config: RuntimeConfig, url: string, origin: string, hostPage?: (path: string) => boolean, supplied?: CallbackClient): Promise<CallbackResult> {
    try {
      const response = new URL(url);
      const params = response.searchParams;
      const providerError = params.has("error") || params.has("error_description");
      const codeResponse = ["code", "state"].every((key) => params.getAll(key).length === 1 && Boolean(params.get(key)?.trim()));
      if (config.mode !== "live" || !config.agentflow.enabled || !hasAuthSettings(config) ||
        response.origin !== new URL(origin).origin || response.username || response.password ||
        response.pathname !== config.auth.callbackPath || response.hash ||
        ["token", "access_token", "id_token"].some((key) => params.has(key)) ||
        (!providerError && !codeResponse)) return failed();

      const client = supplied ?? getClient(config, origin);
      const existing = jobs.get(client);
      if (existing) return existing.url === url ? existing.promise : failed();

      const promise = Promise.resolve().then(async (): Promise<CallbackResult> => {
        try {
          const result = await client.handleRedirectCallback(url);
          if (providerError || !await client.isAuthenticated()) return { status: "error" };
          const profile = await client.getUser();
          if (typeof profile?.sub !== "string" || !profile.sub.trim()) return { status: "error" };
          const state = result.appState;
          const returnTo = state && typeof state === "object" ? (state as Record<string, unknown>).returnTo : undefined;
          return { status: "authenticated", returnTo: safeReturnTo(returnTo, origin, hostPage) };
        } catch {
          return { status: "error" };
        }
      });
      jobs.set(client, { url, promise });
      return promise;
    } catch {
      return failed();
    }
  };
}
