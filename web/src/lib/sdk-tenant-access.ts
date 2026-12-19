import { workspaceSession, type WorkspaceSession } from './core-session.ts';
import { authenticatedFetch, createClient } from '@es-agentflow/sdk';
export interface AuthorizedTenant { tenant: string; role: 'admin' | 'member' }
function parseTenants(value: unknown): AuthorizedTenant[] {
  if (!Array.isArray(value)) throw new Error('Authorized tenants could not be loaded.');
  const tenants = value.map(value => {
    const item = value as AuthorizedTenant;
    if (!item || typeof item.tenant !== 'string' || !item.tenant.trim() || item.tenant !== item.tenant.trim() || /[\u0000-\u001f\u007f]/.test(item.tenant) || !['admin','member'].includes(item.role)) throw new Error('Authorized tenants could not be loaded.');
    return { tenant: item.tenant, role: item.role };
  });
  if (new Set(tenants.map(item => item.tenant)).size !== tenants.length) throw new Error('Authorized tenants could not be loaded.');
  return tenants;
}
export function createSdkTenantAccess(options: {client: WorkspaceSession; fetch?: typeof fetch}) {
  let authorized: AuthorizedTenant[] | null = null, sequence = 0;
  const headers = () => Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([key]) => !['x-agentflow-tenant','snc-tenant'].includes(key.toLowerCase()) && !key.toLowerCase().startsWith('x-agentflow-scope-')));
  const directory = createClient({
    baseUrl: options.client.endpoint,
    fetch: authenticatedFetch(options.client.auth, async (input, init) => {
      const request = new Request(input, init);
      request.signal.throwIfAborted();
      return (options.fetch ?? fetch)(request.url, {method:request.method, headers:request.headers, signal:request.signal});
    }),
  });
  return {
    async list(signal: AbortSignal): Promise<AuthorizedTenant[]> {
      const request = ++sequence; authorized = null;
      try {
        signal.throwIfAborted();
        const {data} = await directory.get({
          url: '/api/v1/standalone/access/tenants', headers: headers(), throwOnError: true,
          signal: AbortSignal.any([signal, AbortSignal.timeout(Math.ceil(options.client.transport.timeout * 1000))]),
        });
        const value = parseTenants(data);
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
