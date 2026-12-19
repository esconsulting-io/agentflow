import { chatHelpers, type ChatConfigurationRepository, type ChatConfigurationSnapshot } from './chat-configuration.ts';

export function createDemoChatConfigurationRepository(): ChatConfigurationRepository {
  const snapshot: ChatConfigurationSnapshot = {
    owner: 'demo-user', tenant: 'this workspace', preferenceOwner: 'personal', canSetPreferences: true,
    preferences: { streaming: true, verbose: true, reasoning: true, autocomplete: false, followUp: true, titleInterval: 10, background: '', agentId: null },
    agents: [{ id: 'demo-assistant', label: 'AgentFlow' }, { id: 'demo-scheduler', label: 'Appointment Scheduler' }],
    identity: { id: 'demo-assistant', name: 'MainAgent', display_name: 'AgentFlow', default_display_name: 'AgentFlow', override_display_name: null },
    canSetIdentity: true,
    helpers: { assignments: {}, resolved: { welcome_intro: 'demo-general', follow_up_suggestions: 'demo-structured' }, models: [
      { id: 'demo-general', label: 'General model', selectable: true, json: false },
      { id: 'demo-structured', label: 'Structured model', selectable: true, json: true },
    ] },
    hierarchy: null,
  };
  const automatic = { welcome_intro: 'demo-general', follow_up_suggestions: 'demo-structured' };
  const copy = (signal: AbortSignal) => { signal.throwIfAborted(); return structuredClone(snapshot); };
  return {
    key: 'chat-configuration-demo',
    async read(signal) { return copy(signal); },
    async save(_before, change, signal) {
      signal.throwIfAborted();
      if (change.area === 'preferences') Object.assign(snapshot.preferences, change.values);
      if (change.area === 'identity' && snapshot.identity) snapshot.identity.override_display_name = change.value;
      if (change.area === 'helpers' && typeof snapshot.helpers === 'object' && chatHelpers.some(helper => helper.key === change.key)) {
        if (change.value === undefined) delete snapshot.helpers.assignments[change.key];
        else snapshot.helpers.assignments[change.key] = change.value;
        snapshot.helpers.resolved[change.key] = change.value === undefined ? automatic[change.key] : change.value;
      }
      return copy(signal);
    },
    pending: () => undefined,
    async confirm(_before, signal) { return { snapshot: copy(signal), saved: false }; },
  };
}
