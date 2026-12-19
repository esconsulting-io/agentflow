import {agentWire} from '../fixtures/sdk3-contract.ts';
import {modelAccessApi} from '../fixtures/model-access-api.ts';
import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import { callbackFixture, grantAccessToken } from './auth0-fixture';
import { sdkChatApi } from '../fixtures/sdk-chat-api';
import { hierarchy } from '../fixtures/sdk-scope-directory';
import { rootId, specialistId } from '../fixtures/sdk-agents-api';
import { resourceAuthor } from '../fixtures/resource-author';

const settingsRoute = '/configuration/agent';
const defaultSettings = {
  general: { streamingEnabled: true, verboseEnabled: true, showReasoning: true, followUpEnabled: true, titleRegenerationInterval: 10 },
  appearance: { chatBackgroundCss: '' },
  model: { selectedChatAgentId: null as string | null },
  autocomplete: { enabled: false, triggerThreshold: 30, debounceDelay: 1000 },
  personalization: { aboutUser: '', nickname: '', role: '', location: '' },
  capabilities: { memoryEnabled: true },
};

async function signIn(context: BrowserContext, page: Page, kind: 'personal' | 'tenant' | 'nested') {
  const wire = sdkChatApi(), path = hierarchy(wire.base.core);
  const settings = structuredClone(defaultSettings);
  const leaf = path.tier1.ref;
  const references = wire.base.core.scopePaths.get(leaf.scope_id)!.path;
  const user = kind === 'tenant' ? null : wire.base.identity.user;
  const receipts: { method: string; path: string; body: Record<string, unknown> }[] = [];
  const agents = [{ ...wire.base.core.roots[0], can_be_chat_root: true }, { ...wire.base.core.roots[0], ...resourceAuthor }, { ...wire.base.core.roots[0], name: 'SupportAssistant', id: specialistId, display_name: 'Support Assistant', can_be_chat_root: true }].map(row=>agentWire(row));
  const overrides = { model: { selectedChatAgentId: specialistId } };
  await context.route('**/api/agentflow/api/v1/**', async route => {
    const request = route.request();
    const url = new URL(request.url()), pathName = url.pathname.split('/api/agentflow')[1], method = request.method();
    const body = request.postDataJSON() ?? {};
    receipts.push({ method, path: pathName, body });
    if (pathName === '/api/v1/agents') return route.fulfill({ json: agents });
    if (pathName === '/api/v1/settings') {
      if (method === 'PATCH') for (const [section, values] of Object.entries(body.settings)) Object.assign(settings[section as keyof typeof settings], values);
      return route.fulfill({ json: { user_id: user, tenant_name: wire.base.identity.tenant, settings } });
    }
    if (pathName === '/api/v1/llm/config') return route.fulfill({ json: {...modelAccessApi().config,helper_models: {}} });
    if (pathName === '/api/v1/tenant/agents/display-names') return route.fulfill({ json: { agents: [{ id: rootId, name: 'MainAgent', default_display_name: 'SDK Coordinator', override_display_name: null }] } });
    if (kind === 'nested' && pathName === '/api/v1/admin/scopes/effective-config' && method === 'POST' && body.path?.length) {
      const source = path.support.ref;
      return route.fulfill({ json: { provider_id: 'standalone', path: references, config: { settings: overrides }, sources: [{ ...source, source_type: 'override', display_name: 'Support', document: { settings: overrides }, override_id: 'support-override' }], resource_bindings: [], resource_decisions: [], tool_decisions: [] } });
    }
    const fixtureUrl = pathName === `/api/v1/agents/${specialistId}/chat` ? request.url().replace(specialistId, rootId) : request.url();
    const response = await wire.fetcher(fixtureUrl, { method, headers: request.headers(), ...(request.postData() ? { body: request.postData()! } : {}) });
    await route.fulfill({ status: response.status, body: Buffer.from(await response.arrayBuffer()), contentType: response.headers.get('content-type') ?? undefined });
  });
  if (kind === 'tenant') grantAccessToken(context, { sub: 'synthetic-shared-actor' });
  const auth = await callbackFixture(context);
  const query = kind === 'nested' ? `provider=standalone&scopeType=${leaf.scope_type}&scopeId=${leaf.scope_id}` : 'provider=standalone&scopeType=tenant';
  await page.goto(`${settingsRoute}?${query}`);
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await auth.tokenRequested;
  auth.release();
  return { settings, receipts };
}

async function saveDefaultAgent(page: Page, owner: 'personal' | 'tenant') {
  await page.getByRole('combobox', { name: 'Default agent' }).click();
  await page.getByRole('option', { name: 'Support Assistant', exact: true }).click();
  await page.getByRole('button', { name: `Save ${owner} settings` }).click();
  const saved = owner === 'tenant' ? 'Tenant settings saved.' : 'Personal settings saved.';
  await expect(page.getByRole('status').filter({ hasText: saved })).toBeVisible();
}

async function newConversation(page: Page) {
  await page.getByRole('link', { name: 'Chat', exact: true }).click();
  await page.getByRole('button', { name: 'New conversation', exact: true }).click();
  const message = page.getByRole('textbox', { name: 'Message', exact: true });
  await message.fill('Help me review the team notes.');
  await message.press('Enter');
}

test('personal default agent takes effect in a new Chat after a confirmed save', async ({ context, page }) => {
  const state = await signIn(context, page, 'personal');
  await saveDefaultAgent(page, 'personal');
  expect(state.settings.model.selectedChatAgentId).toBe(specialistId);
  await newConversation(page);
  await expect.poll(() => state.receipts.find(r => r.method === 'POST' && r.path === '/api/v1/conversations')?.body.agent_id).toBe(specialistId);
  await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
});

test('a shared tenant default saves, Chat keeps the session, and the next conversation uses it', async ({ context, page }) => {
  const state = await signIn(context, page, 'tenant');
  await saveDefaultAgent(page, 'tenant');
  expect(state.settings.model.selectedChatAgentId).toBe(specialistId);
  await newConversation(page);
  await expect.poll(() => state.receipts.find(r => r.method === 'POST' && r.path === '/api/v1/conversations')?.body.agent_id).toBe(specialistId);
  await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
});

test('a nested Chat uses the default agent inherited from its parent', async ({ context, page }) => {
  const state = await signIn(context, page, 'nested');
  await expect(page.getByRole('region', { name: 'Hierarchy settings' })).toContainText('Inherited from Support');
  await newConversation(page);
  await expect.poll(() => state.receipts.find(r => r.method === 'POST' && r.path === '/api/v1/conversations')?.body.agent_id).toBe(specialistId);
  await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
});
