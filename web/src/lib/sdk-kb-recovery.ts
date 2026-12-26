import { getSettingsApiV1SettingsGet, listBatchesApiV1BatchesGet } from "@es-agentflow/sdk";
import { coreSession, type WorkspaceSession } from "./core-session.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import { scopedHeaders, validateScopePath } from "./scoped-sdk.ts";
import type { ScopePath } from "./responses/resources/admin_scopes.ts";
import { creationPage, KbRecoverySessionError, type KbRecoveryRepository } from "./kb-recovery.ts";

const retired = new WeakSet<WorkspaceSession>();
export function retireSdkKbRecoverySession(session: WorkspaceSession) {
  retired.add(session);
}

export function createSdkKbRecoveryRepository(options: {
  client: WorkspaceSession;
  session: WorkspaceSession;
  providerId: string;
  scope: ScopePath | null;
  fetch?: typeof fetch;
}): KbRecoveryRepository {
  const { client, session, providerId } = options;
  const scope = options.scope ? validateScopePath(options.scope, providerId) : null;
  const lifetime = new AbortController();
  const tenant = () => new Headers(client.transport.extra_headers).get("x-agentflow-tenant");
  const initialTenant = tenant();
  let owner: string | undefined;
  function retire() {
    lifetime.abort();
  }
  function end(): never {
    retire();
    throw new KbRecoverySessionError();
  }
  return {
    key: crypto.randomUUID(),
    retire,
    detach: retire,
    async list(source, cursor, signal) {
      const bound = AbortSignal.any([signal, lifetime.signal]);
      function active() {
        if (
          retired.has(client) ||
          retired.has(session) ||
          lifetime.signal.aborted ||
          tenant() !== initialTenant
        )
          end();
        signal.throwIfAborted();
      }
      active();
      const auth = new Headers(await client.auth.headers());
      active();
      if (!hasSessionAuthorization(client, auth)) end();
      const headers = new Headers(scopedHeaders(client.transport.extra_headers, scope));
      auth.forEach((value, key) => headers.set(key, value));
      const request = coreSession(
        client.endpoint,
        headers,
        client.transport.timeout,
        bound,
        async (req) => {
          active();
          const response = await (options.fetch ?? fetch)(req.url, {
            method: req.method,
            headers: req.headers,
            signal: req.signal,
            cache: "no-store",
          });
          if (response.status === 401 || response.status === 403) retire();
          active();
          return response;
        },
      );
      try {
        const { data: settings } = await getSettingsApiV1SettingsGet(request());
        active();
        if (
          !settings.user_id ||
          !settings.tenant_name ||
          (initialTenant !== null && initialTenant !== settings.tenant_name)
        )
          end();
        const identity = JSON.stringify([settings.tenant_name, settings.user_id]);
        if (owner !== undefined && owner !== identity) end();
        owner = identity;
        const { data } = await listBatchesApiV1BatchesGet({
          ...request(),
          query: { operation: source, limit: 25, ...(cursor === null ? {} : { cursor }) },
        });
        active();
        return creationPage(data, settings.user_id, providerId, scope, source, cursor);
      } catch (error) {
        if (error instanceof KbRecoverySessionError) retire();
        active();
        throw error;
      }
    },
  };
}
