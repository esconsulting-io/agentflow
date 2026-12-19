import { expect, test } from '@playwright/test';
import { connect } from './sdk-workspace-fixture';
import { specialistId } from '../fixtures/sdk-agents-api';
import { installMentionDetails } from './mentions-mn02-fixture';
import { installKnowledgeBases } from './knowledge-bases-fixture';
import { labFulfill } from './lab-sdk3-wire';
import { installArtifacts } from './artifacts-fixture';
import { installTools } from './tools-fixture';

test('agent icons follow saved identity in the catalog and detail, including image failures', async ({ page, context }, testInfo) => {
  await page.route('**/broken-agent.png', route => route.fulfill({ status: 404 }));
  await connect(context, page, undefined, api => {
    Object.assign(api.roots[0], { icon: 'ai-sparkle', icon_display: 'ai-sparkle', icon_color: 'purple' });
    Object.assign(api.sub, { icon: 'calendar', icon_display: 'calendar', icon_color: 'blue', icon_url: '/broken-agent.png' });
    Object.assign(api.configs[specialistId], { icon: 'calendar' });
  });
  const root = page.getByRole('link', { name: 'SDK Coordinator', exact: true });
  const specialist = page.getByRole('link', { name: 'SDK Specialist', exact: true });
  await expect(root.locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'sparkles');
  await expect(specialist.locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'calendar');
  await expect(specialist).toHaveAccessibleName('SDK Specialist');
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.screenshot({ path: testInfo.outputPath('agent-icons-desktop.png') });
  const lightColor = await specialist.locator('[data-record-icon]').evaluate(icon => getComputedStyle(icon).color);
  await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
  await expect.poll(() => specialist.locator('[data-record-icon]').evaluate(icon => getComputedStyle(icon).color)).not.toBe(lightColor);
  await page.screenshot({ path: testInfo.outputPath('agent-icons-dark.png') });
  await page.evaluate(() => { document.documentElement.dataset.theme = 'light'; });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(specialist).toBeInViewport();
  await page.screenshot({ path: testInfo.outputPath('agent-icons-phone.png') });
  await specialist.click();
  await expect(page.locator('#agents-page-heading [data-record-icon]')).toHaveAttribute('data-record-icon', 'calendar');
  await page.reload();
  await expect(page.locator('#agents-page-heading [data-record-icon]')).toHaveAttribute('data-record-icon', 'calendar');
  await expect(page).toHaveURL(new RegExp(specialistId));
});

test('missing and unsupported agent icons fall back while emoji remain visible', async ({ page, context }) => {
  await connect(context, page, undefined, api => {
    Object.assign(api.roots[0], { icon: 'future-unknown-icon', icon_display: null });
    Object.assign(api.sub, { icon: 'agent', icon_display: '🔬' });
  });
  await expect(page.getByRole('link', { name: 'SDK Coordinator', exact: true }).locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'robot');
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true }).locator('[data-record-icon]')).toHaveText('🔬');
});

test('saved agent images render as decorative record icons', async ({ page, context }) => {
  await page.route('**/custom-agent.png', route => route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24"><circle cx="12" cy="12" r="10" fill="blue"/></svg>' }));
  await connect(context, page, undefined, api => Object.assign(api.roots[0], { icon_url: '/custom-agent.png' }));
  const icon = page.getByRole('link', { name: 'SDK Coordinator', exact: true }).locator('[data-record-icon]');
  await expect(icon).toHaveAttribute('data-record-icon', 'image');
  await expect.poll(() => icon.locator('img').evaluate(image => (image as HTMLImageElement).naturalWidth)).toBe(24);
  await expect(icon).toHaveAttribute('aria-hidden', 'true');
});

test('experiment options and their selected value use each candidate’s saved icon', async ({ page, context }, testInfo) => {
  await page.route('**/api/agentflow/api/v1/settings', route => route.fulfill({ json: { tenant_name: 'fixture-tenant', user_id: 'fixture-user' } }));
  await page.route('**/api/agentflow/api/v1/agent-lab/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/candidates')) {
      await labFulfill(route, { json: { candidates: [
        { id: 'research', agent_id: 'research', name: 'Research agent', display_name: 'Research agent', kind: 'agent', is_available: true, tool_count: 0, icon: 'search', icon_display: 'search' },
        { id: 'schedule', agent_id: 'schedule', name: 'Schedule agent', display_name: 'Schedule agent', kind: 'agent', is_available: true, tool_count: 0, icon: 'calendar', icon_display: 'calendar' },
      ] } });
    } else if (path.endsWith('/sessions')) await labFulfill(route, { json: { sessions: [], total: 0, limit: 25, offset: 0 } });
    else await route.fallback();
  });
  await connect(context, page, undefined, undefined, '/lab/experiments');
  await page.getByRole('button', { name: 'Create experiment', exact: true }).click();
  const picker = page.getByRole('button', { name: 'Baseline agent', exact: true });
  await picker.click();
  await page.getByRole('option', { name: 'Research agent', exact: true }).click();
  await expect(picker.locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'search');
  await picker.click();
  const option = page.getByRole('option', { name: 'Schedule agent', exact: true });
  await expect(option.locator('[data-acorn-combobox-icon] use')).toHaveAttribute('href', /#calendar$/);
  await option.click();
  await expect(picker.locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'calendar');
  await page.screenshot({ path: testInfo.outputPath('experiment-agent-icons.png') });
});

test('artifact type icons agree between the catalog and details', async ({ page }) => {
  await installArtifacts(page);
  await page.goto('/configuration/artifacts');
  const record = page.getByRole('button', { name: 'View Records table details', exact: true });
  await expect(record.locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'table');
  await record.click();
  await expect(page.getByRole('heading', { name: 'Records table', exact: true }).locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'table');
});

test('tool catalogs and details keep each tool’s saved icon', async ({ page }) => {
  const api = await installTools(page);
  Object.assign(api.catalogs.tools[0]!, { icon: 'calendar', iconColor: 'blue' });
  const name = api.catalogs.tools[0]!.name;
  await page.goto('/configuration/tools');
  const record = page.getByRole('button', { name: `View ${name}`, exact: true });
  await expect(record.locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'calendar');
  await record.click();
  await expect(page.getByRole('heading', { name, exact: true }).locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'calendar');
});

test('mention lists and their detail headings share the saved icon', async ({ page }, testInfo) => {
  await installMentionDetails(page);
  await page.goto('/configuration/mentions');
  const account = page.getByRole('button', { name: 'View Account details', exact: true });
  await expect(account.locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'building');
  await expect(page.getByRole('button', { name: 'View Priority details', exact: true }).locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'tag');
  await account.click();
  await expect(page.getByRole('heading', { name: 'Account', exact: true }).locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'building');
  await page.screenshot({ path: testInfo.outputPath('mention-icons.png') });
});

test('knowledge bases keep the saved glyph when a color is present in the catalog and detail', async ({ page }, testInfo) => {
  const api = await installKnowledgeBases(page);
  Object.assign(api.records[0]!, { icon: 'database', iconColor: 'blue' });
  Object.assign(api.details.get('alpha')!, { icon: 'database', iconColor: 'blue' });
  await page.goto('/context/knowledge-bases');
  const alpha = page.getByRole('button', { name: 'Open Alpha handbook', exact: true });
  await expect(alpha.locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'database');
  await alpha.click();
  await expect(page.getByRole('heading', { name: 'Alpha handbook', exact: true }).locator('[data-record-icon]')).toHaveAttribute('data-record-icon', 'database');
  await page.screenshot({ path: testInfo.outputPath('knowledge-base-icons.png') });
});
