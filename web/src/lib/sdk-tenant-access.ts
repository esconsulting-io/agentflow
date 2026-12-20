import { discoverTenants } from './standalone-access.ts';
import { workspaceSession, type WorkspaceSession } from './core-session.ts';
import { authenticatedFetch } from '@es-agentflow/sdk';
export interface AuthorizedTenant { tenant: string; role: 'admin' | 'member' }
export function createSdkTenantAccess(options: {client: WorkspaceSession; fetch?: typeof fetch}) {
  let authorized: AuthorizedTenant[] | null = null, sequence = 0;
  const headers = () => Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([key]) => key.toLowerCase() !== 'x-agentflow-tenant' && !key.toLowerCase().startsWith('x-agentflow-scope-')));
  const send = authenticatedFetch(options.client.auth, async (input, init) => {
    const request = new Request(input, init);
    request.signal.throwIfAborted();
    return (options.fetch ?? fetch)(request.url, {method:request.method, headers:request.headers, signal:request.signal, cache:"no-store", redirect:"error"});
  });
  return {
    async list(signal: AbortSignal): Promise<AuthorizedTenant[]> {
      const request = ++sequence; authorized = null;
      try {
        signal.throwIfAborted();
        const lifetime = AbortSignal.any([signal, AbortSignal.timeout(Math.ceil(options.client.transport.timeout * 1000))]);
        const value = await discoverTenants(path => send(options.client.endpoint + "/api/v1" + path,
          {headers: headers(), signal: lifetime}), lifetime);
        signal.throwIfAborted();
        if (request !== sequence) throw new Error('Tenant request superseded.');
        authorized = value;
        return structuredClone(value);
      } catch {
        throw new Error('Authorized tenants could not be loaded. Check your session and try again.');
      }
    },
    select(tenant: string) {
      const verified = authorized?.find(item => item.tenant === tenant);
      if (!verified) throw new Error('Choose an authorized tenant.');
      return {tenant: {...verified}, client: workspaceSession(options.client.endpoint, options.client.auth, { ...headers(), 'x-agentflow-tenant': verified.tenant }, options.client.transport.timeout)};
    },
    clear() { authorized = null; sequence++; },
  };
}
