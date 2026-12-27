import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import { specialistId } from '../fixtures/sdk-agents-api';
import { connect } from './sdk-workspace-fixture';

type Mode = 'fixed' | 'token';
const tenant = 'standalone_dev_a';

async function openOnCoreAlone(context: BrowserContext, page: Page, mode: Mode, options: { role?: 'refused'; tenantName?: string; query?: string; path?: string } = {}) {
  const requests: { path: string; status: number; headers: Record<string, string> }[] = [];
  page.on('response', response => {
    const path = new URL(response.url()).pathname;
    if (path.includes('/api/agentflow/')) requests.push({ path, status: response.status(), headers: response.request().headers() });
  });
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: mode === 'token' ? config : { ...config, agentflow: { ...config.agentflow, tenantMode: 'fixed', tenant, tenantSwitching: false } } });
  });
  await page.route('**/api/agentflow/api/v1/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    if (path.includes('/api/v1/standalone/')) return route.fulfill({ status: 404, json: { detail: 'Not Found' } });
    if (path.endsWith('/settings') && request.method() === 'GET') return route.fulfill({ json: { user_id: 'fixture-actor', tenant_name: options.tenantName ?? tenant, settings: {} } });
    await route.fallback();
  });
  const { api } = await connect(context, page, options.query ?? '', api => {
    Object.assign(api.sub, { available: true });
    api.scopeProviders.length = 0;
    if (options.role === 'refused') api.failures.set('GET /api/v1/admin/scopes/providers', 403);
  }, options.path);
  return { api, requests };
}

for (const mode of ['fixed', 'token'] as const) test(`${mode} mode opens the tenant on Core alone without any standalone request or scope screen`, async ({ page, context }) => {
  const { api, requests } = await openOnCoreAlone(context, page, mode, { query: 'tenant=other&provider=standalone&scopeType=team&scopeId=forged' });
  await expect(page.getByRole('alert')).toContainText('could not be authorized');
  await expect(page.getByRole('link', {name: 'SDK Specialist'})).toHaveCount(0);
  await page.getByRole('button', {name: 'Choose another workspace'}).click();
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true })).toBeVisible();
  const available = page.getByRole('switch', { name: 'Available: SDK Specialist', exact: true });
  await expect(available).toBeEnabled();
  await expect(available).toBeChecked();
  await expect(page.getByText(/Select a (product or team|scope)\./, { exact: true })).toHaveCount(0);
  await available.uncheck();
  await expect.poll(() => api.calls.filter(call => call.method === 'PATCH' && call.path === `/api/v1/agents/${specialistId}`).length).toBe(1);
  await expect(available).toBeEnabled();
  await page.reload();
  await expect(available).not.toBeChecked();
  expect(api.calls.filter(call => call.method === 'PATCH' && call.path === `/api/v1/agents/${specialistId}`).at(-1)?.body).toEqual({ available: false });
  expect(api.calls.some(call => call.method === 'PUT' && call.path.includes('/scopes/'))).toBe(false);
  await expect(page.getByRole('combobox', { name: 'Tenant', exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /Change (tenant|workspace)/ })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /^Switch (product and )?scope/ })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Manage scopes', exact: true })).toHaveCount(0);
  const navigation = page.getByRole('navigation', { name: 'Product areas' });
  await expect(navigation.locator('[data-acorn-navigation-custom]')).toHaveCount(0);
  const info = navigation.getByRole('button', { name: 'Workspace information' });
  const details = page.getByRole('tooltip').filter({ hasText: '· Tenant' });
  await info.click();
  await expect(details).toBeVisible();
  await page.mouse.move(600, 400);
  await expect(details).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(details).toBeHidden();
  await expect(info).toBeFocused();
  await info.press('Enter');
  await expect(details).toBeVisible();
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: 'Expand navigation', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Sign out', exact: true }).first()).toBeVisible();
  await page.goto('/configuration/scopes?tenant=other&scopeType=team&scopeId=forged');
  await expect(page.getByRole('alert')).toContainText('could not be authorized');
  await expect(page.getByRole('link', {name: 'SDK Specialist'})).toHaveCount(0);
  await page.getByRole('button', {name: 'Choose another workspace'}).click();
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true })).toBeVisible();
  await expect(page).toHaveURL(/\/configuration\/agents$/);
  expect(requests.length).toBeGreaterThan(0);
  expect(requests.filter(value => value.path.includes('/standalone/'))).toEqual([]);
  expect(requests.filter(value => /\/scopes\/(options|path)/.test(value.path))).toEqual([]);
  expect(requests.every(value => value.headers['x-agentflow-tenant'] === (mode === 'fixed' ? tenant : undefined))).toBe(true);
  expect(requests.every(value => Object.keys(value.headers).every(name => !name.startsWith('x-agentflow-scope-')))).toBe(true);
});

const refusals = [
  { name: 'a fixed site shows a refusal that does not say admin access is missing', mode: 'fixed', role: 'refused', message: 'Your account does not have the tenant-wide access this site requires.', asked: ['/settings', '/admin/scopes/providers'] },
  { name: 'a fixed site refuses an identity from another tenant', mode: 'fixed', tenantName: 'someone_else', message: 'Your account does not have the tenant-wide access this site requires.', asked: ['/settings'] },
  { name: 'token mode shows a refusal that does not say admin access is missing', mode: 'token', role: 'refused', message: 'You need tenant admin access to manage agents here. Ask a tenant admin for access, then sign in again.', asked: ['/admin/scopes/providers'] },
] as const;
for (const { name, mode, message, asked, ...options } of refusals) test(`${name} on Core alone and loads nothing`, async ({ page, context }) => {
  const { requests } = await openOnCoreAlone(context, page, mode, options);
  await expect(page.getByText(message, { exact: true })).toBeVisible();
  await expect(page.getByRole('table', { name: 'Agents', exact: true })).toHaveCount(0);
  expect([...new Set(requests.map(value => value.path.replace('/api/agentflow/api/v1', '')))].sort()).toEqual([...asked].sort());
});

test('a generic directory permits browsing without unsupported management actions', async ({ page, context }) => {
  await connect(context, page, '', api => {
    Object.assign(api.scopeProviders[0], { id: 'directory', provider_id: 'directory' });
    api.scopeProviders[0].levels[0].label = 'Region';
    api.scopeOptions[0].ref.provider = 'directory';
  }, '/configuration/scopes');
  await expect(page.getByRole('combobox', { name: 'Region' })).toBeVisible();
  await expect(page.getByRole('button', { name: /^Add |Grant access|Revoke access/ })).toHaveCount(0);
});
