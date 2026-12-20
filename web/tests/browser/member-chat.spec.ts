import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import { sdkChatApi } from '../fixtures/sdk-chat-api';
import { grantAccessToken } from './auth0-fixture';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const tenant = 'member_tenant';
const providersPath = '/api/v1/admin/scopes/providers';
const adminRequired = { code: 'tenant_admin_required', message: 'Tenant admin permission required for scope administration.' };

function memberWire(answer: () => Response = () => Response.json(adminRequired, { status: 403 })) {
  const wire = sdkChatApi(), fetcher = wire.fetcher, paths: string[] = [];
  wire.fetcher = async (input, init) => {
    const { pathname } = new URL(input instanceof Request ? input.url : input), path = pathname.slice(pathname.indexOf('/api/v1/'));
    paths.push(path);
    if (path === providersPath) return answer();
    if (path === '/api/v1/settings') return Response.json({ user_id: 'fixture-member', tenant_name: tenant, settings: {} });
    if (/^\/api\/v1\/(?:admin|standalone)\//.test(path)) return Response.json(adminRequired, { status: 403 });
    return fetcher(input, init);
  };
  return { wire, paths };
}
async function useTenantMode(context: BrowserContext, page: Page, mode: 'fixed' | 'token') {
  grantAccessToken(context, { permissions: ['agentflow:conversations'] });
  if (mode === 'token') return;
  await page.route('**/api/runtime-config', async route => {
    const config = await (await route.fetch()).json();
    await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantMode: 'fixed', tenant, tenantSwitching: false } } });
  });
}

for (const mode of ['token', 'fixed'] as const) test(`${mode} mode gives a signed-in member chat, and nothing an admin manages`, async ({ context, page }) => {
  const { wire, paths } = memberWire(), errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  wire.answer('Hello, member.');
  await useTenantMode(context, page, mode);
  const { close } = await connectLiveChat(context, page, wire, '/chat');
  try {
    const editor = await waitForChatComposer(page);
    await expect(page).toHaveURL(/\/chat$/);
    await expect(page.getByRole('button', { name: /^Agent:/ })).toBeVisible();
    await editor.fill('Hello');
    await editor.press('Enter');
    await expect(page.getByText('Hello, member.', { exact: true })).toBeVisible();
    await expect(page.getByText('Saved conversation', { exact: true }).first()).toBeVisible();

    await page.goto('/configuration/scopes?tenant=other&provider=standalone&scopeType=team&scopeId=forged');
    await expect(page.getByRole('alert')).toContainText('could not be authorized');
    await expect(page.getByRole('button', {name: /^Agent:/})).toHaveCount(0);
    await page.getByRole('button', {name:'Choose another workspace'}).click();
    await waitForChatComposer(page);
    await expect(page).toHaveURL(/\/chat\/conversations$/);
    await expect(page.getByRole('navigation', { name: 'Product areas' })).toHaveCount(0);
    await expect(page.getByRole('alert')).toHaveCount(0);
    expect([...new Set(paths.filter(path => /\/(?:admin|standalone)\//.test(path)))]).toEqual([providersPath]);
    expect(errors).toEqual([]);
    await expect(page.getByRole('button', { name: 'Sign out', exact: true })).toBeVisible();
  } finally { await close(); }
});

for (const [name, answer] of [
  ['another refusal', () => Response.json({ code: 'tenant_mapping_invalid', message: 'Token tenant claim is not a tenant name.' }, { status: 403 })],
  ['an expired sign-in', () => Response.json({ code: 'authentication_required', message: 'Sign in again.' }, { status: 401 })],
  ['an unavailable server', () => Response.json({ code: 'service_unavailable', message: 'Try again.' }, { status: 503 })],
  ['a lost connection', () => { throw new TypeError('Failed to fetch'); }],
] as const) test(`${name} during the access check shows an error, never the member view`, async ({ context, page }) => {
  const { wire, paths } = memberWire(answer);
  await useTenantMode(context, page, 'token');
  const { close } = await connectLiveChat(context, page, wire, '/chat');
  try {
    await expect(page.getByRole('alert')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toHaveCount(0);
    expect(paths.filter(path => path.startsWith('/api/v1/conversations'))).toEqual([]);
  } finally { await close(); }
});
