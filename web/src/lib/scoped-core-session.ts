import { authenticatedFetch } from '@es-agentflow/sdk';
import { AgentFlowError } from "./responses/errors.ts";
import { type ScopePath } from "./responses/resources/admin_scopes.ts";
import { coreSession, type WorkspaceSession } from './core-session.ts';
import { scopedHeaders } from './scoped-sdk.ts';

export function scopedCoreSession(session:WorkspaceSession, scope:ScopePath|null, send:typeof fetch = fetch) {
  const authorizedFetch = authenticatedFetch(session.auth, async (input, init) => {
    const req = new Request(input, init);
    const multipart = req.headers.get('content-type')?.startsWith('multipart/form-data');
    const headers = new Headers(req.headers);
    const body = multipart ? await req.formData() : req.body ? await req.text() : undefined;
    if (multipart) headers.delete('content-type');
    return send(req.url, {method:req.method, headers, signal:req.signal, body});
  });
  return (signal: AbortSignal) => {
    const headers = new Headers(scopedHeaders(session.transport.extra_headers, scope));
    return coreSession(session.endpoint, headers, session.transport.timeout, signal, async req => {
      const response = await authorizedFetch(req);
      if (!response.ok) {
        const body = await response.json().catch(() => null);
        const message = typeof body?.detail === 'string' ? body.detail
          : response.status === 422 && Array.isArray(body?.detail) ? 'Validation error' : 'The workspace request failed.';
        throw new AgentFlowError(message, {
          status_code: response.status, response, body,
          retryable: body?.detail?.retryable ?? body?.retryable,
          retry_after_seconds: body?.detail?.retry_after_seconds ?? body?.retry_after_seconds,
        });
      }
      return response;
    });
  };
}
