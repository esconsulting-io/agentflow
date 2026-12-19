import assert from 'node:assert/strict';
import test from 'node:test';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { type EffectiveConfig } from "../src/lib/responses/resources/admin_scopes.ts";
import { chatHelperAssignments, chatHierarchySettings, chatPreferencePatch, chatTitleInterval, parseChatPreferences, scopedChatDefaultAgentId } from '../src/lib/chat-configuration.ts';
import { createSdkChatConfigurationRepository } from '../src/lib/sdk-chat-configuration-repository.ts';
import { createWireState } from './fixtures/sdk/state.ts';

const initialSettings = {
  general: { streamingEnabled: true, verboseEnabled: true, showReasoning: true, followUpEnabled: true, titleRegenerationInterval: 10 },
  appearance: { chatBackgroundCss: '' }, model: { selectedChatAgentId: null }, autocomplete: { enabled: false },
};

test('Chat configuration rejects synthesized settings and retains explicit null or false', () => {
  const preferences = parseChatPreferences(initialSettings);
  assert.equal(preferences.agentId, null);
  assert.equal(preferences.autocomplete, false);
  assert.throws(() => parseChatPreferences({ ...initialSettings, model: {} }), /verified/);
  assert.throws(() => parseChatPreferences({ ...initialSettings, model: { selectedChatAgentId: null, selected_chat_agent_id: 'different' } }), /conflicting/);
  assert.deepEqual(chatPreferencePatch({ agentId: null, streaming: false }), { model: { selected_chat_agent_id: null }, general: { streaming_enabled: false } });
  assert.throws(() => chatPreferencePatch({ titleInterval: 1.5 }));
  assert.equal(chatTitleInterval('9007199254740992'), null);
  assert.equal(chatTitleInterval('3.5'), null);
  assert.equal(chatTitleInterval(' 8 '), 8);
});

test('removing a helper assignment restores waterfall without erasing a disabled or unrelated helper', () => {
  const settings = { assignments: { welcome_intro: null, follow_up_suggestions: 'model', title_generation: 'judge' }, resolved: {}, models: [] };
  assert.deepEqual(chatHelperAssignments(settings, 'follow_up_suggestions', undefined), { welcome_intro: null, title_generation: 'judge' });
  assert.deepEqual(chatHelperAssignments(settings, 'follow_up_suggestions', null), { welcome_intro: null, follow_up_suggestions: null, title_generation: 'judge' });
});

test('hierarchy provenance must match both canonical ancestry and the effective value', () => {
  const wire = createWireState();
  const path = [...wire.scopePaths.values()][0];
  const context = { provider: wire.scopeProviders[0], path };
  const settings = { general: { streamingEnabled: false } };
  const result: EffectiveConfig = { provider_id: path.provider_id, config: { settings }, path: path.path, sources: [{ ...path.scope, source_type: 'override', display_name: null, override_id: 'override', document: { settings } }], resource_bindings: [], resource_decisions: [], tool_decisions: [] };
  assert.deepEqual(chatHierarchySettings(context, result), [{ key: 'streaming', label: 'Streaming responses', value: 'Off', source: 'Connected product', inherited: false }]);
  assert.throws(() => chatHierarchySettings(context, { ...result, path: [] }), /scope/);
  assert.throws(() => chatHierarchySettings(context, { ...result, config: { settings: { general: { streamingEnabled: true } } } }), /inheritance/);
});

test('a scoped default preserves explicit clear and verifies its ancestry before use', () => {
  const wire = createWireState();
  const path = [...wire.scopePaths.values()][0];
  const context = { provider: wire.scopeProviders[0], path };
  const settings = { model: { selectedChatAgentId: null } };
  const result: EffectiveConfig = { provider_id: path.provider_id, path: path.path, config: { settings }, sources: [], resource_bindings: [], resource_decisions: [], tool_decisions: [] };
  assert.throws(() => scopedChatDefaultAgentId(context, result), /inheritance/);
  result.sources.push({ ...path.scope, source_type: 'override', display_name: null, override_id: 'local', document: { settings } });
  assert.equal(scopedChatDefaultAgentId(context, result), null);
  assert.throws(() => scopedChatDefaultAgentId(context, { ...result, path: [] }), /scope/);
  assert.equal(scopedChatDefaultAgentId(context, { ...result, config: {}, sources: [] }), undefined);
});

function sdkFixture({ tenant = 'northwind', shared = false, admin = true } = {}) {
  const control = { tenant, user: shared ? null : 'user-one', admin };
  const calls: { method: string; path: string }[] = [];
  const fetcher: typeof fetch = async (input, init) => {
    const path = new URL(String(input)).pathname;
    const method = init?.method ?? 'GET';
    calls.push({ method, path });
    if (path === '/api/v1/settings') return Response.json({ tenant_name: control.tenant, user_id: control.user, settings: initialSettings });
    if (path === '/api/v1/agents' || path === '/api/v1/models') return Response.json([]);
    if (path === '/api/v1/tenant/agents/display-names') return Response.json({ agents: [] });
    if (path === '/api/v1/llm/config') return control.admin ? Response.json({ helper_models: {} }) : Response.json({}, { status: 403 });
    if (path === '/api/v1/admin/scopes/providers') return control.admin ? Response.json({ providers: [] }) : Response.json({}, { status: 403 });
    throw new Error(`Unexpected request ${method} ${path}`);
  };
  const client = fixtureSession({ endpoint: 'https://chat-config.example.invalid', strategy: { headers: async () => ({ Authorization: 'Bearer synthetic' }) }, extra_headers: { 'x-agentflow-tenant': 'northwind' } });
  return { control, calls, repository: createSdkChatConfigurationRepository({ client, fetch: fetcher }) };
}

test('Chat Configuration fences a response for a different tenant before any auxiliary read', async () => {
  const wire = sdkFixture({ tenant: 'other-tenant' });
  await assert.rejects(wire.repository.read(new AbortController().signal), /tenant or user could not be verified/);
  assert.deepEqual(wire.calls, [{ method: 'GET', path: '/api/v1/settings' }]);
});

test('a shared settings draft cannot dispatch after the server stops recognizing tenant admin', async () => {
  const wire = sdkFixture({ shared: true });
  const signal = new AbortController().signal;
  const before = await wire.repository.read(signal);
  assert.equal(before.canSetPreferences, true);
  wire.control.admin = false;
  await assert.rejects(wire.repository.save(before, { area: 'preferences', values: { streaming: false } }, signal), /permission to save/);
  assert.equal(wire.calls.some(call => call.method === 'PATCH'), false);
});
