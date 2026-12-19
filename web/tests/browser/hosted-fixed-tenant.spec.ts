import { expect, test } from '@playwright/test';
import { specialistId } from '../fixtures/sdk-agents-api';
import { connect } from './sdk-workspace-fixture';

for (const role of ['admin', 'member'] as const) test(`fixed hosted mode admits only a verified tenant-wide ${role} session`, async ({ page, context }) => {
  const requests: { path: string; tenant?: string; headers: Record<string, string> }[] = [];
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantMode: 'fixed', tenant: 'standalone_dev_a', tenantSwitching: false } } });
  });
  await page.route('**/api/agentflow/api/v1/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname, headers = request.headers();
    requests.push({ path, tenant: headers['x-agentflow-tenant'], headers });
    if (path.endsWith('/standalone/access/tenants')) return route.fulfill({ json: [{ tenant: 'standalone_dev_a', role }] });
    if (path.endsWith('/settings') && request.method() === 'GET') return route.fulfill({ json: { user_id: 'fixture-actor', tenant_name: 'standalone_dev_a', settings: {} } });
    await route.fallback();
  });
  const { api } = await connect(context, page, 'tenant=other&provider=standalone&scopeType=team&scopeId=forged', api => Object.assign(api.sub, { available: true }));
  if (role === 'member') {
    await expect(page.getByText('Your account does not have the tenant-wide access this site requires.', { exact: true })).toBeVisible();
    expect(requests.every(value => value.path.endsWith('/standalone/access/tenants'))).toBe(true);
    return;
  }
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true })).toBeVisible();
  const available = page.getByRole('switch', { name: 'Available: SDK Specialist', exact: true });
  await expect(available).toBeEnabled();
  await expect(available).toBeChecked();
  await expect(page.getByText('Select a product or team.', { exact: true })).toHaveCount(0);
  await available.uncheck();
  await expect.poll(() => api.calls.filter(call => call.method === 'PATCH' && call.path === `/api/v1/agents/${specialistId}`).length).toBe(1);
  await expect(available).toBeEnabled();
  await page.reload();
  await expect(available).not.toBeChecked();
  expect(api.calls.filter(call => call.method === 'PATCH' && call.path === `/api/v1/agents/${specialistId}`).at(-1)?.body).toEqual({ available: false });
  expect(api.calls.some(call => call.method === 'PUT' && call.path.includes('/scopes/'))).toBe(false);
  await expect(page.getByRole('combobox', { name: 'Tenant', exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /Change (tenant|workspace)/ })).toHaveCount(0);
  await page.getByRole('button', { name: 'Expand navigation', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Sign out', exact: true }).first()).toBeVisible();
  await page.goto('/configuration/scopes?tenant=other&scopeType=team&scopeId=forged');
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true })).toBeVisible();
  await expect(page).toHaveURL(/\/configuration\/agents/);
  expect(requests.filter(value => !value.path.endsWith('/standalone/access/tenants')).every(value => value.tenant === 'standalone_dev_a')).toBe(true);
  expect(requests.some(value => /\/scopes\/(providers|options)/.test(value.path))).toBe(false);
  expect(requests.every(value => Object.keys(value.headers).every(name => !name.startsWith('x-agentflow-scope-')))).toBe(true);
});
