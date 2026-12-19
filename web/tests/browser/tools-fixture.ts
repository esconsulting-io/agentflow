import { expect, type Page } from '@playwright/test';
import { toolsApi } from '../fixtures/tools-api';
import type { ToolsFixtureView } from '../fixtures/tools-api';

const toolsSectionNames = {
  tools: 'Tools',
  'mcp-servers': 'MCPs',
  integrations: 'Integrations',
};

export async function openToolsSection(page: Page, section: keyof typeof toolsSectionNames) {
  await page.goto(`/configuration/tools?section=${section}`, { waitUntil: 'domcontentloaded' });
  const name = toolsSectionNames[section];
  await expect(page.getByRole('tab', { name, exact: true, selected: true })).toBeVisible({ timeout: 15_000 });
  return page.getByRole('table', { name, exact: true });
}

export async function installTools(page: Page) {
  const api = toolsApi();
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
  await page.route('**/demo/tools/*.json*', async route => {
    const url = new URL(route.request().url());
    const view = url.pathname.split('/').at(-1)!.replace('.json', '') as ToolsFixtureView;
    api.calls.push({ view, url, method: route.request().method() });
    const value = api.read(view), failure = api.failures.get(view), malformed = api.malformed.has(view);
    await api.beforeRead(view, url);
    await route.fulfill(failure ? { status: failure, body: 'Explicit fixture rejection' } : { json: malformed ? { invalid: true } : value });
  });
  return api;
}
