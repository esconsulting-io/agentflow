import {agentWire} from '../fixtures/sdk3-contract.ts';
import {modelAccessApi} from '../fixtures/model-access-api.ts';
import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import { authorizedPath, productId, rootId, sdkApiFixture, specialistId } from '../fixtures/sdk-agents-api';
import { modelInfo } from '../fixtures/sdk/create';
import { callbackFixture } from './auth0-fixture';

const settingsPath = '/configuration/agent';
const tenantScope = 'provider=standalone&scopeType=tenant';
const initialSettings = {
  general: { streamingEnabled: true, verboseEnabled: true, showReasoning: true, followUpEnabled: true, titleRegenerationInterval: 10 },
  appearance: { chatBackgroundCss: '' },
  model: { selectedChatAgentId: null as string | null },
  autocomplete: { enabled: false, triggerThreshold: 30, debounceDelay: 1000 },
  personalization: { aboutUser: '', nickname: '', role: '', location: '' },
  capabilities: { memoryEnabled: true },
};
const teamId = '90000000-0000-4000-8000-000000000099';
const teamRef = { provider: 'standalone', scope_type: 'team', scope_id: teamId };
const preferences = (page: Page) => page.getByRole('region', { name: 'Personal settings', exact: true });
const changeStreaming = (page: Page) => preferences(page).getByRole('switch', { name: 'Streaming responses' }).click();
async function choose(page: Page, label: string, option: string) {
  await page.getByRole(label.endsWith(' model') ? 'button' : 'combobox', { name: label, exact: true }).click();
  await page.getByRole('option', { name: option, exact: true }).click();
}
const savePreferences = (page: Page) => preferences(page).getByRole('button', { name: 'Save personal settings' }).click();

async function connect(context: BrowserContext, page: Page, options: { query?: string; member?: boolean; nested?: boolean; shared?: boolean; failRead?: boolean; savedFollowup?: string } = {}) {
  const api = sdkApiFixture();
  const saved = structuredClone(initialSettings);
  const identity = { id: rootId, name: 'MainAgent', default_display_name: 'Coordinator', override_display_name: null as string | null };
  let helpers: Record<string, string | null> = { title_generation: 'model/basic' };
  if (options.savedFollowup) helpers.follow_up_suggestions = options.savedFollowup;
  const control: { deny: boolean; lose: boolean; failRead: boolean; holdScope: (() => Promise<void>) | undefined; holdWrite?: Promise<void>; loseWithoutWriting?: boolean } = { deny: false, lose: false, failRead: Boolean(options.failRead), holdScope: undefined };
  const calls: { path: string; method: string; headers: Headers; body: Record<string, unknown> }[] = [];
  const catalog = { mode: 'platform', configurations: [], enabled_models: ['model/basic', 'model/json'], provider_options: [], disabled_providers: [], available_chat_models: ['model/basic', 'model/json'] };
  const configuration = () => ({ ...modelAccessApi().config,...catalog, helper_models: helpers,resolved_helper_models:helpers });
  const resolved = () => Object.assign({ welcome_intro: 'model/basic', follow_up_suggestions: 'model/json' }, helpers);
  if (options.member) await context.route('**/api/runtime-config', async route => {
    const config = await (await route.fetch()).json();
    await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantSwitching: true } } });
  });
  if (options.nested) {
    const parent = authorizedPath.segments[0];
    const team = { ...parent, ...{ id: teamId, value: teamId, level_id: 'team', label: 'Support Team', display_name: 'Support Team', ref: teamRef, parent_value: productId, parent_level_id: 'product', parent_ref: parent.ref } };
    api.scopeProviders[0].levels.push({ ...api.scopeProviders[0].levels[0], id: 'team', label: 'Team', parent_level_id: 'product', required: false });
    api.scopeOptions.push(team);
    api.scopePaths.set(teamId, { ...authorizedPath, scope: teamRef, path: [parent.ref, teamRef], segments: [parent, team] });
  }
  await context.route('**/api/agentflow/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(/^.*\/api\/v1\//, '/api/v1/');
    const method = request.method();
    const body = request.postDataJSON() ?? {};
    calls.push({ path, method, body, headers: new Headers(request.headers()) });
    const reply = (json: unknown, status = 200) => route.fulfill({ json, status }).catch(() => {});
    if (method === 'PATCH' || method === 'PUT') {
      await control.holdWrite;
      if (control.loseWithoutWriting) return route.abort('connectionreset').catch(() => {});
    }
    if (path === '/api/v1/tenants') return reply({ items: [{ tenant: 'northwind', role: 'member' }], next_cursor: null });
    if (path.endsWith('/access/tenants')) return reply([{ tenant: 'northwind', role: 'member' }]);
    if (path.endsWith('/access/scopes')) return reply({ levels: [], items: [] });
    if (path === '/api/v1/settings') {
      if (control.failRead && method === 'GET') return reply({ detail: 'Unavailable' }, 503);
      if (method === 'PATCH') {
        if (control.deny || options.shared && options.member) return reply({ detail: 'Permission denied' }, 403);
        for (const [section, fields] of Object.entries(body.settings)) Object.assign(saved[section as keyof typeof saved], fields);
        if (control.lose) { control.lose = false; await route.abort('connectionreset').catch(() => {}); return; }
      }
      return reply({ user_id: options.shared ? null : 'northwind-user', tenant_name: 'northwind', settings: saved });
    }
    if (path === '/api/v1/agents') return reply(api.roots.map(row => agentWire({ ...row,default_display_name:identity.default_display_name,display_name_override:identity.override_display_name,display_name:identity.override_display_name??identity.default_display_name,can_be_chat_root: true })).concat(agentWire({ ...api.roots[0], id: specialistId, name: 'Specialist', display_name: 'Internal Specialist', can_be_chat_root: false })));
    if(path===`/api/v1/agents/${rootId}`){
      if(method==='PATCH'){
        if(control.deny||options.member)return reply({detail:'Permission denied'},403);
        if('display_name_override'in body)identity.override_display_name=body.display_name_override;
      }
      return reply(agentWire({...api.roots[0],default_display_name:identity.default_display_name,display_name_override:identity.override_display_name,display_name:identity.override_display_name??identity.default_display_name},api.configs[rootId],[],true));
    }
    if (path === '/api/v1/tenant/agents/display-names') return reply({ agents: [identity] });
    if (path === `/api/v1/tenant/agents/${rootId}/display-name`) {
      if (method === 'PUT') {
        if (control.deny || options.member) return reply({ detail: 'Permission denied' }, 403);
        identity.override_display_name = body.display_name;
      }
      return reply(identity);
    }
    if (path === '/api/v1/llm/config') return options.member ? reply({ detail: 'Permission denied' }, 403) : reply(configuration());
    if (path === '/api/v1/llm/config/helper-models') {
      if (control.deny || options.member) return reply({ detail: 'Permission denied' }, 403);
      helpers = body.helper_models;
      return reply(configuration());
    }
    if (path === '/api/v1/models') {
      const structured = modelInfo('model/json', { name: 'Structured' });
      const models = [modelInfo('model/basic', { name: 'Basic' }), { ...structured, capabilities: { ...structured.capabilities, supports_json_object_response_format: true } }];
      return reply(models.map(model => ({ ...model, assigned_helpers: Object.entries(resolved()).filter(([, id]) => id === model.id).map(([helper]) => helper) })));
    }
    if (options.nested && method === 'POST' && path === '/api/v1/admin/scopes/effective-config' && body.path?.length) {
      const scope = body.path?.at(-1);
      const isTeam = scope?.scope_id === teamId;
      await control.holdScope?.();
      const parentSettings = { general: { streamingEnabled: false } };
      const childSettings = { general: { titleRegenerationInterval: 5 } };
      const source = (ref: typeof teamRef, name: string, settings: unknown) => ({ ...ref, source_type: 'override', display_name: name, document: { settings }, override_id: ref.scope_id });
      return reply({ provider_id: 'standalone', path: isTeam ? [authorizedPath.scope, teamRef] : authorizedPath.path,
        config: { settings: { general: { ...parentSettings.general, ...(isTeam ? childSettings.general : {}) } } },
        sources: [source(authorizedPath.scope, 'Connected product', parentSettings), ...(isTeam ? [source(teamRef, 'Support Team', childSettings)] : [])], resource_bindings: [], resource_decisions: [], tool_decisions: [] });
    }
    const response = await api.fetcher(request.url(), { method, headers: request.headers(), body: request.postDataBuffer() as BodyInit | null });
    await route.fulfill({ status: response.status, body: await response.text(), contentType: 'application/json' }).catch(() => {});
  });
  const auth = await callbackFixture(context);
  await page.goto(`${settingsPath}?${options.query ?? tenantScope}`);
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await auth.tokenRequested;
  auth.release();
  return { api, calls, saved, identity, control };
}

test('chat configuration centers controls beside their labels and help', async ({ context, page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await connect(context, page);
  const card = preferences(page);
  const center = (element: Element) => {
    const { top, height } = element.getBoundingClientRect();
    return top + height / 2;
  };

  for (const name of ['Auto-complete prompts', 'Follow-up suggestions', 'Chat background']) {
    const label = card.getByText(name, { exact: true });
    const control = card.getByRole(name === 'Chat background' ? 'combobox' : 'switch', { name, exact: true });
    await expect(control).toBeVisible();
    await expect.poll(async () => Math.abs(await label.evaluate(center) - await control.evaluate(center))).toBeLessThan(1);
  }

  const streaming = card.getByText('Streaming responses', { exact: true });
  const help = card.getByText('Show answer text as it is generated.', { exact: true });
  const interval = card.getByRole('spinbutton', { name: 'Conversation title refresh interval' });
  const intervalField = interval.locator('xpath=ancestor::acorn-form-field');
  const intervalIdentity = intervalField.locator('[data-acorn-field-identity]');
  await expect.poll(async () => Math.abs(await intervalIdentity.evaluate(center) - await interval.evaluate(center))).toBeLessThan(1);
  const sizedControls = [
    interval,
    card.getByRole('combobox', { name: 'Chat background', exact: true }),
    card.getByRole('combobox', { name: 'Default agent', exact: true }),
  ];
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 1000 });
    await expect(help).toBeVisible();
    expect(await help.evaluate(center)).toBeGreaterThan(await streaming.evaluate(center));
    for (const control of sizedControls) {
      expect(await control.evaluate(element => element.getBoundingClientRect().height)).toBe(40);
    }
  }
  const identityBounds = await intervalIdentity.boundingBox();
  const inputBounds = await interval.boundingBox();
  expect(inputBounds!.y).toBeGreaterThanOrEqual(identityBounds!.y + identityBounds!.height);
});

test('chat.configuration.open — shell, deep link and separate Agents and Chat routes', async ({ page }) => {
  await page.route('**/api/runtime-config', async route => {
    const config = await (await route.fetch()).json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
  await page.goto('/configuration/agents');
  const sections = page.getByRole('navigation', { name: 'Area pages' });
  await sections.getByRole('link', { name: 'Chat Configuration', exact: true }).press('Enter');
  await expect(page).toHaveURL(settingsPath);
  await expect(page.getByRole('heading', { name: 'Chat Configuration', exact: true })).toBeFocused();
  await expect(preferences(page)).toBeVisible();
  await sections.getByRole('link', { name: 'Agents', exact: true }).click();
  await expect(page.getByRole('link', { name: 'Appointment Scheduler', exact: true })).toBeVisible();
  await page.getByRole('link', { name: 'Chat', exact: true }).click();
  await expect(page).toHaveURL(/\/chat\/conversations/);
  await page.goto(settingsPath);
  await expect(sections.getByRole('link', { name: 'Chat Configuration' })).toHaveAttribute('aria-current', 'page');
});

test('chat.configuration.preferences.save and experience.save — validate, save and clear from fresh reads', async ({ context, page }) => {
  const wire = await connect(context, page);
  await expect(preferences(page)).toBeVisible();
  const streaming = preferences(page).getByRole('switch', { name: 'Streaming responses', exact: true });
  const streamingHelp = 'Show answer text as it is generated.';
  await expect(streaming).toHaveAccessibleDescription(streamingHelp);
  await preferences(page).getByText(streamingHelp, { exact: true }).click();
  await expect(streaming).not.toBeChecked();
  await preferences(page).getByRole('switch', { name: 'Auto-complete prompts' }).click();
  const interval = preferences(page).getByRole('spinbutton', { name: 'Conversation title refresh interval' });
  await interval.fill('0');
  await savePreferences(page);
  await expect(preferences(page)).toContainText('Enter a whole number of 1 or greater.');
  await expect(interval).toBeFocused();
  expect(wire.calls.filter(call => call.method === 'PATCH')).toHaveLength(0);
  await interval.fill('7');
  const agent = page.getByRole('combobox', { name: 'Default agent' });
  await agent.click();
  await expect(page.getByRole('option', { name: 'Internal Specialist', exact: true })).toHaveCount(0);
  await page.getByRole('option', { name: 'Coordinator', exact: true }).click();
  await choose(page, 'Chat background', 'Calm Ocean');
  await savePreferences(page);
  await expect(page.getByRole('status').filter({ hasText: 'Personal settings saved.' })).toBeVisible();
  const patch = wire.calls.find(call => call.method === 'PATCH')!;
  expect(patch.body.settings).toMatchObject({ general: { streamingEnabled: false, titleRegenerationInterval: 7 }, autocomplete: { enabled: true }, model: { selectedChatAgentId: rootId } });
  expect(wire.calls.slice(wire.calls.indexOf(patch) + 1).some(call => call.path === '/api/v1/settings' && call.method === 'GET')).toBe(true);
  await page.reload();
  await expect(interval).toHaveValue('7');
  await expect(page.getByRole('combobox', { name: 'Chat background' })).toHaveText('Calm Ocean');
  await expect(agent).toHaveText('Coordinator');
  await choose(page, 'Default agent', 'No agent selected');
  await choose(page, 'Chat background', 'Default');
  await savePreferences(page);
  await expect(page.getByRole('status').filter({ hasText: 'Personal settings saved.' })).toBeVisible();
  expect(wire.saved.model.selectedChatAgentId).toBeNull();
  expect(wire.saved.appearance.chatBackgroundCss).toBe('');
});

test('chat.configuration.identity.override and helpers.assign — stock identity, automatic, pinned and off', async ({ context, page }) => {
  const wire = await connect(context, page);
  const identity = page.getByRole('textbox', { name: 'Agent display name' });
  await expect(identity).toHaveValue('Coordinator');
  await identity.clear();
  await expect(identity).toHaveAttribute('placeholder', 'e.g. Support assistant');
  await identity.fill('Support Concierge');
  await page.getByRole('button', { name: 'Save display name' }).click();
  await expect.poll(() => wire.identity.override_display_name).toBe('Support Concierge');
  await page.reload();
  await expect(identity).toHaveValue('Support Concierge');
  let releaseReset!: () => void;
  wire.control.holdWrite = new Promise<void>(resolve => { releaseReset = resolve; });
  await page.getByRole('button', { name: 'Reset display name' }).click();
  try { await expect(identity).toHaveValue('Support Concierge'); } finally { releaseReset(); }
  await expect(identity).toHaveValue('Coordinator');
  expect(wire.identity.override_display_name).toBeNull();
  const helpers = page.getByRole('region', { name: 'Chat helper models' });
  const welcome = helpers.getByRole('button', { name: 'Welcome message model' });
  const followup = helpers.getByRole('button', { name: 'Follow-up questions model' });
  const effectiveModels = helpers.getByText('Effective model:', { exact: false });
  await expect(welcome).toHaveAccessibleDescription('Automatic Effective model: Basic');
  await expect(followup).toHaveText('Automatic');
  await expect(followup).toHaveAccessibleDescription('Automatic Effective model: Structured');
  await expect(effectiveModels).toHaveCount(2);
  await followup.click();
  await expect(page.getByRole('option', { name: 'Basic', exact: true })).toHaveCount(0);
  await page.getByRole('option', { name: 'Structured', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Follow-up questions model saved.' })).toBeVisible();
  await expect(followup).toHaveAccessibleDescription('Structured');
  await expect(effectiveModels).toHaveCount(1);
  await choose(page, 'Follow-up questions model', 'Off');
  await expect(page.getByRole('status').filter({ hasText: 'Follow-up questions model saved.' })).toBeVisible();
  await expect(followup).toHaveAccessibleDescription('Off');
  await expect(effectiveModels).toHaveCount(1);
  await choose(page, 'Follow-up questions model', 'Automatic');
  await expect(page.getByRole('status').filter({ hasText: 'Follow-up questions model saved.' })).toBeVisible();
  await expect(followup).toHaveAccessibleDescription('Automatic Effective model: Structured');
  await expect(effectiveModels).toHaveCount(2);
  expect(wire.calls.filter(call => call.path.endsWith('/helper-models')).map(call => call.body.helper_models)).toEqual([
    { title_generation: 'model/basic', follow_up_suggestions: 'model/json' },
    { title_generation: 'model/basic', follow_up_suggestions: null }, { title_generation: 'model/basic' },
  ]);
});

test('chat helpers explain an unavailable saved model on the closed picker', async ({ context, page }) => {
  const savedFollowup = 'openai/workspace-retired';
  const wire = await connect(context, page, { savedFollowup });
  const picker = page.getByRole('button', { name: 'Follow-up questions model', exact: true });
  await expect(picker).toHaveAccessibleDescription(/workspace-retired.*Unavailable/);
  await picker.press('Enter');
  const unavailable = page.getByRole('option', { name: /^workspace-retired\b/ });
  await expect(page.getByRole('option', { name: 'Structured', exact: true })).toBeVisible();
  await expect(unavailable).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(picker).toBeFocused();
  expect(wire.calls.filter(call => call.path.endsWith('/helper-models'))).toHaveLength(0);
  await picker.press('Enter');
  const replacement = page.getByRole('option', { name: 'Structured', exact: true });
  await page.evaluate(() => {
    document.addEventListener('model-picker-change-request', event => event.preventDefault(), { capture: true, once: true });
  });
  await replacement.click();
  await expect(picker).toHaveAccessibleDescription(/workspace-retired.*Unavailable/);
  await expect(replacement).toHaveAttribute('aria-selected', 'false');
  expect(wire.calls.filter(call => call.path.endsWith('/helper-models'))).toHaveLength(0);
  await replacement.click();
  await expect(picker).toHaveAccessibleDescription('Structured');
  await expect(page.getByRole('status').filter({ hasText: 'Follow-up questions model saved.' })).toBeVisible();
  expect(wire.calls.filter(call => call.path.endsWith('/helper-models')).map(call => call.body.helper_models)).toEqual([
    { title_generation: 'model/basic', follow_up_suggestions: 'model/json' },
  ]);
});

test('chat.configuration.scope.inspect — two-level ancestry stays separate from personal requests', async ({ context, page }) => {
  const wire = await connect(context, page, { nested: true, query: `provider=standalone&scopeType=team&scopeId=${teamId}` });
  const hierarchy = page.getByRole('region', { name: 'Hierarchy settings' });
  await expect(hierarchy).toContainText('Inherited from Connected product');
  await expect(hierarchy).toContainText('Set in Support Team');
  expect(wire.calls.filter(call => call.path === '/api/v1/settings' || call.path.includes('/tenant/agents/') || call.path === '/api/v1/llm/config').every(call => !call.headers.has('x-agentflow-scope-id'))).toBe(true);
  const request = wire.calls.find(call => call.path.endsWith('/effective-config') && call.method === 'POST')!;
  expect(request.body.path).toEqual([authorizedPath.scope, teamRef]);
  expect(request.body.tenant_baseline).toBeUndefined();
  expect(request.headers.has('x-agentflow-scope-id')).toBe(false);
});

test('chat.configuration.access.denied — member may save personal settings only', async ({ context, page }) => {
  const wire = await connect(context, page, { member: true, query: 'tenant=northwind' });
  await expect(preferences(page)).toBeVisible();
  await expect(page.getByRole('textbox', { name: 'Agent display name' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Welcome message model' })).toHaveCount(0);
  await changeStreaming(page);
  await savePreferences(page);
  await expect(page.getByRole('status').filter({ hasText: 'Personal settings saved.' })).toBeVisible();
  expect(wire.calls.find(call => call.method === 'PATCH')?.headers.get('x-agentflow-tenant')).toBe('northwind');
  expect(wire.calls.some(call => call.method === 'PUT' || call.path === '/api/v1/agents' || call.path.includes('/tenant/agents/'))).toBe(false);
});

test('chat.configuration.mutation.recover — denied writes and a lost reply require independent read-back', async ({ context, page }) => {
  const wire = await connect(context, page);
  await expect(preferences(page)).toBeVisible();
  wire.control.deny = true;
  await changeStreaming(page);
  await savePreferences(page);
  await expect(page.getByRole('alert').filter({ hasText: 'You don’t have permission to save this change.' })).toBeVisible();
  expect(wire.saved.general.streamingEnabled).toBe(true);
  wire.control.deny = false;
  wire.control.lose = true;
  await savePreferences(page);
  const check = page.getByRole('button', { name: 'Check saved state' });
  await expect(check).toBeVisible();
  expect(wire.saved.general.streamingEnabled).toBe(false);
  await check.press('Enter');
  await expect(page.getByRole('status').filter({ hasText: 'Personal settings saved.' })).toBeAttached();
  await expect(preferences(page).getByRole('spinbutton')).toBeFocused();
  expect(wire.calls.filter(call => call.method === 'PATCH')).toHaveLength(2);
});

test('chat.configuration.scope.inspect — an invalid deep link cannot read or write settings', async ({ context, page }) => {
  const wire = await connect(context, page, { query: 'provider=standalone&scopeType=team&scopeId=invalid-selection' });
  await expect(page).toHaveURL(/scopeId=invalid-selection/);
  await expect(page.getByRole('alert')).toContainText('This workspace could not be authorized or loaded.');
  expect(wire.calls.some(call => call.path === '/api/v1/settings' || call.method === 'PATCH')).toBe(false);
});

test('chat.configuration.mutation.recover — a late hierarchy response cannot replace the active workspace', async ({ context, page }) => {
  const wire = await connect(context, page, { nested: true, query: `provider=standalone&scopeType=team&scopeId=${teamId}` });
  const hierarchy = page.getByRole('region', { name: 'Hierarchy settings' });
  await expect(hierarchy).toContainText('Inherited from Connected product');
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  wire.control.holdScope = () => held;
  const sections = page.getByRole('navigation', { name: 'Area pages' });
  await sections.getByRole('link', { name: 'Agents', exact: true }).click();
  await sections.getByRole('link', { name: 'Chat Configuration', exact: true }).click();
  await expect.poll(() => wire.calls.filter(call => call.path.endsWith('/effective-config') && call.method === 'POST').length).toBe(2);
  try {
    await page.getByRole('button', { name: /^Switch scope\. Current:/ }).filter({ visible: true }).click();
    const picker = page.locator('[data-acorn-popover-content]:visible').filter({ has: page.getByRole('heading', { name: 'Switch scope', exact: true }) });
    await picker.getByRole('combobox', { name: 'Product', exact: true }).click();
    await page.getByRole('option', { name: 'Tenant level', exact: true }).click();
    await picker.getByRole('button', { name: 'Apply context', exact: true }).click();
    await expect(preferences(page).getByRole('switch', { name: 'Streaming responses' })).toBeChecked();
  } finally { release(); }
  await expect(page).toHaveURL(/scopeType=tenant/);
  await expect(hierarchy).toHaveCount(0);
});

test('chat.configuration.preferences.save — shared installation saves tenant settings as admin', async ({ context, page }) => {
  const wire = await connect(context, page, { shared: true, nested: true, query: `provider=standalone&scopeType=team&scopeId=${teamId}` });
  const tenantSettings = page.getByRole('region', { name: 'Tenant settings' });
  await expect(tenantSettings).toContainText('Applies to everyone in northwind');
  await expect(tenantSettings.getByRole('switch', { name: 'Auto-complete prompts' })).toHaveCount(0);
  await tenantSettings.getByRole('switch', { name: 'Streaming responses' }).click();
  await tenantSettings.getByRole('button', { name: 'Save tenant settings' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Tenant settings saved.' })).toBeVisible();
  const patches = wire.calls.filter(call => call.method === 'PATCH');
  expect(patches).toHaveLength(1);
  expect(patches[0].headers.has('x-agentflow-scope-id')).toBe(false);
  expect(patches[0].body).toEqual({ settings: { general: { streamingEnabled: false } } });
  await page.reload();
  await expect(tenantSettings.getByRole('switch', { name: 'Streaming responses' })).not.toBeChecked();
});

test('chat.configuration.access.denied — shared installation is read-only for members', async ({ context, page }) => {
  const wire = await connect(context, page, { shared: true, member: true, query: 'tenant=northwind' });
  const tenantSettings = page.getByRole('region', { name: 'Tenant settings' });
  await expect(tenantSettings.getByRole('switch', { name: 'Streaming responses' })).toBeDisabled();
  await expect(tenantSettings).toContainText('A tenant admin can change these settings.');
  await expect(tenantSettings.getByRole('button', { name: 'Save tenant settings' })).toHaveCount(0);
  expect(wire.calls.some(call => ['PATCH', 'PUT'].includes(call.method))).toBe(false);
});

test('chat.configuration.mutation.recover — live read errors offer a retry without demo or an empty form', async ({ context, page }) => {
  const wire = await connect(context, page, { failRead: true });
  const retry = page.getByRole('button', { name: 'Retry', exact: true });
  await expect(retry).toBeVisible();
  await expect(page.getByRole('alert')).toContainText('Chat configuration could not be loaded.');
  await expect(preferences(page)).toHaveCount(0);
  await expect(page.getByText('Demo workspace', { exact: true })).toHaveCount(0);
  wire.control.failRead = false;
  await retry.click();
  await expect(preferences(page).getByRole('switch', { name: 'Streaming responses' })).toBeChecked();
  expect(wire.calls.some(call => ['PATCH', 'PUT'].includes(call.method))).toBe(false);
});

test('chat.configuration.mutation.recover — unapplied writes and conflicts isolate explicit drafts', async ({ context, page }) => {
  const wire = await connect(context, page);
  const prefs = preferences(page);
  const interval = prefs.getByRole('spinbutton');
  const identity = page.getByRole('region', { name: 'Chat identity' });
  const displayName = identity.getByRole('textbox');
  await interval.fill('7');
  await displayName.fill('Support Concierge');
  await expect(prefs.getByText('There are unsaved changes')).toBeVisible();
  await expect(identity.getByText('There are unsaved changes')).toBeVisible();
  wire.control.loseWithoutWriting = true;
  await savePreferences(page);
  const check = prefs.getByRole('button', { name: 'Check saved state' });
  await expect(check).toBeVisible();
  await expect(identity.getByRole('button', { name: 'Save display name' })).toBeDisabled();
  await check.press('Enter');
  await expect(prefs.getByText('The change isn’t in saved settings. Your edits are still here.')).toBeVisible();
  await expect(interval).toHaveValue('7');
  await expect(interval).toBeFocused();
  await expect(displayName).toHaveValue('Support Concierge');
  expect(wire.saved.general.titleRegenerationInterval).toBe(10);
  expect(wire.calls.filter(call => call.method === 'PATCH')).toHaveLength(1);

  wire.control.loseWithoutWriting = false;
  wire.saved.general.titleRegenerationInterval = 12;
  await savePreferences(page);
  await expect(prefs.getByRole('alert')).toContainText('Reload current values to discard this section’s edits.');
  await prefs.getByRole('button', { name: 'Reload current values' }).press('Enter');
  await expect(interval).toHaveValue('12');
  await expect(interval).toBeFocused();
  await expect(displayName).toHaveValue('Support Concierge');
  expect(wire.calls.filter(call => call.method === 'PATCH')).toHaveLength(1);

  await displayName.fill('');
  await identity.getByRole('button', { name: 'Save display name' }).click();
  await expect(identity.getByText('Enter a display name.')).toBeVisible();
  await expect(displayName).toBeFocused();
  await identity.getByRole('button', { name: 'Clear edits', exact: true }).press('Enter');
  await expect(displayName).toHaveValue('Coordinator');
  await expect(displayName).toBeFocused();
  await expect(identity.getByText('Enter a display name.')).toHaveCount(0);
  await expect(identity.getByRole('button', { name: 'Save display name' })).toHaveCount(0);
  expect(wire.calls.filter(call => call.method === 'PUT')).toHaveLength(0);
});

test('chat.configuration.helpers.assign — the affected selector retains its confirmed choice and keyboard recovery', async ({ context, page }) => {
  const wire = await connect(context, page);
  const helpers = page.getByRole('region', { name: 'Chat helper models' });
  const welcome = helpers.getByRole('button', { name: 'Welcome message model', exact: true });
  const followUp = helpers.getByRole('button', { name: 'Follow-up questions model', exact: true });
  await expect(helpers).toContainText('Selections save immediately for everyone in northwind, across all workspaces.');
  let release!: () => void;
  wire.control.holdWrite = new Promise<void>(resolve => { release = resolve; });
  wire.control.loseWithoutWriting = true;
  await welcome.press('Enter');
  await page.getByRole('option', { name: 'Off', exact: true }).click();
  await expect.poll(() => wire.calls.filter(call => call.path.endsWith('/helper-models')).length).toBe(1);
  try {
    await expect(welcome).toHaveText('Automatic');
    await expect(welcome).toBeDisabled();
    await expect(helpers.getByRole('status').filter({ hasText: 'Saving Off… Last confirmed selection: Automatic.' })).toBeVisible();
    await expect(followUp).toBeDisabled();
  } finally { release(); }
  const check = helpers.getByRole('button', { name: 'Check saved state' });
  await expect(helpers.getByRole('alert')).toContainText('The change to Off couldn’t be confirmed.');
  await check.press('Enter');
  await expect(helpers.getByText('The picker shows the current saved choice. Select a model again to make a change.')).toBeVisible();
  await expect(welcome).toHaveText('Automatic');
  await expect(welcome).toBeFocused();
  await expect(followUp).toBeEnabled();
  expect(wire.calls.filter(call => call.path.endsWith('/helper-models'))).toHaveLength(1);
});

test('chat.configuration.mutation.recover — returning to the page restores an unresolved preference edit', async ({ context, page }) => {
  const wire = await connect(context, page);
  const prefs = preferences(page);
  const interval = prefs.getByRole('spinbutton');
  await interval.fill('7');
  wire.control.loseWithoutWriting = true;
  await savePreferences(page);
  const check = prefs.getByRole('button', { name: 'Check saved state' });
  await expect(check).toBeVisible();

  const sections = page.getByRole('navigation', { name: 'Area pages' });
  await sections.getByRole('link', { name: 'Agents', exact: true }).click();
  await sections.getByRole('link', { name: 'Chat Configuration', exact: true }).click();
  await expect(check).toBeVisible();
  await expect(interval).toHaveValue('7');
  await check.press('Enter');
  await expect(interval).toBeFocused();
  await interval.fill('10');
  await expect(prefs.getByText('There are unsaved changes')).toHaveCount(0);
  expect(wire.calls.filter(call => call.method === 'PATCH')).toHaveLength(1);
});
