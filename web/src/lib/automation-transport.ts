import type { AutomationTransport } from '../artifacts/automation.ts';
import type { WorkspaceSession } from './core-session.ts';
import { scopedCoreSession } from './scoped-core-session.ts';
import type { ScopePath } from './responses/resources/admin_scopes.ts';

export function createAutomationTransport(
  session: WorkspaceSession,
  scope: ScopePath | null,
  send?: typeof fetch,
): AutomationTransport {
  const request = scopedCoreSession(session, scope, send);
  return async (conversationId, record, signal, action) => {
    const path =
      record.kind === 'wait'
        ? '/api/v1/conversations/' + encodeURIComponent(conversationId) + '/goal/waits/' + record.id
        : '/api/v1/agent-automations/' + record.id;
    const options = request(signal)();
    if (action) {
      if (record.kind === 'wait') {
        if (action !== 'cancel') throw Error('A one-time wait can only be cancelled.');
        await options.client.post({ ...options, url: path + '/cancel' });
      } else {
        await options.client.post({
          ...options,
          url: path,
          headers: { 'Content-Type': 'application/json' },
          body: { action },
        });
      }
    }
    return (await options.client.get({ ...options, url: path, cache: 'no-store' })).data;
  };
}
