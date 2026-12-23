import { viewportWidths } from './viewport-lanes';
import { expect, test, connect, detailPath, expectNoWrites, specialistId } from './agent-create-edit/helpers';
import { clickSettledClose } from './drawer-actions';

const toolId = '90000000-0000-4000-8000-000000000011';
const description = 'Retrieve the full data from a previous tool response. Pass cache_id from the source tool; complete returned content stays searchable and readable in details.';
const tableName = 'Selected Tools';

test('Tools previews remain concise while search and details retain the complete source', async ({ page, context }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  const { api } = await connect(context, page, undefined, api => {
    const original = api.state.catalogs.tools.find(item => item.id === toolId)!;
    Object.assign(original, { name: 'Get Cached Result', description, source: 'custom' });
    api.state.catalogs.tools.push({ ...original, id: '90000000-0000-4000-8000-000000000012', name: 'Find an issue', description: 'Search connected issues.', source: 'mcp_server', mcp_server_id: 'issue-server' });
    (api.configs[specialistId] as unknown as { tool_ids: string[] }).tool_ids.push('90000000-0000-4000-8000-000000000012');
  }, detailPath('tools'));
  const table = page.getByRole('table', { name: tableName, exact: true });
  await expect(table.getByRole('rowheader')).toHaveCount(2);
  await expect(table.getByRole('rowheader').filter({ hasText: 'Get Cached Result' }).getByText('Custom', { exact: true })).toBeVisible();
  await expect(table.getByRole('rowheader').filter({ hasText: 'Find an issue' }).getByText('MCP', { exact: true })).toBeVisible();
  await expect(table.getByRole('cell', { name: 'Retrieve the full data from a previous tool response.', exact: true })).toBeVisible();
  const search = page.getByRole('searchbox', { name: 'Search assigned tools', exact: true });
  await search.fill('MCP');await expect(table.getByRole('rowheader')).toHaveCount(1);await expect(table.getByRole('button', { name: 'View Find an issue details', exact: true })).toBeVisible();
  await search.fill('  COMPLETE RETURNED CONTENT  ');await expect(table.getByRole('rowheader')).toHaveCount(1);
  const open = table.getByRole('button', { name: 'View Get Cached Result details', exact: true });
  await open.press('Enter');
  const panel = page.locator('#agent-resource-details-drawer');
  await expect(panel.getByRole('heading', { name: 'Get Cached Result', exact: true })).toBeFocused();
  await expect(panel).toContainText(description);
  await page.keyboard.press('Escape');await expect(open).toBeFocused();await expect(search).toHaveValue('  COMPLETE RETURNED CONTENT  ');
  const resourceRow = table.getByRole('row').filter({ hasText: 'Get Cached Result' });
  await resourceRow.getByRole('cell', { name: 'Retrieve the full data from a previous tool response.', exact: true }).click();
  await expect(panel.getByRole('heading', { name: 'Get Cached Result', exact: true })).toBeFocused();
  await page.keyboard.press('Escape');await expect(open).toBeFocused();
  await search.fill('no-matching-tool');await expect(page.getByRole('heading', { name: 'No matching tools', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Clear search', exact: true }).first().click();await expect(open).toBeVisible();
  expectNoWrites(api);
});

test('Tool names and complete instructions fit phone and enlarged layouts', { tag: '@viewport-matrix' }, async ({ page, context }) => {
  const name = 'International customer appointment scheduling and coordination '.repeat(3).trim();
  const instructions = 'LongUnbrokenInstruction'.repeat(50);
  await connect(context, page, undefined, api => Object.assign(api.state.catalogs.tools.find(item => item.id === toolId)!, { name, description: instructions }), detailPath('tools'));
  const table = page.getByRole('table', { name: tableName, exact: true });
  const open = table.getByRole('button', { name: `View ${name} details`, exact: true });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await open.hover();
  await expect(page.getByRole('tooltip')).toHaveText(name);
  await table.locator('[data-acorn-table-description]').filter({ hasText: instructions }).hover();
  await expect(page.getByRole('tooltip')).toHaveText(instructions);
  await page.keyboard.press('Escape');
  for (const width of viewportWidths([1440, 1024, 728, 390, 320])) {
    await page.setViewportSize({ width, height: 1000 });await expect(open).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expect.poll(() => open.locator('.table-record-name').evaluate(element => {
      const range = document.createRange();range.selectNodeContents(element);
      return new Set([...range.getClientRects()].map(rect => rect.top)).size;
    })).toBe(1);
  }
  await open.press('Enter');
  const panel = page.locator('#agent-resource-details-drawer');
  await expect(panel).toContainText(instructions);await expect(panel.getByRole('button', { name: 'Close resource details', exact: true })).toBeInViewport();
  const search = page.getByRole('searchbox', { name: 'Search assigned tools', exact: true });
  await expect(search).toHaveCount(0);
  await expect(page.locator('acorn-split-layout.agents-workspace-split')).toHaveAttribute('view', 'primary');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await clickSettledClose(panel.getByRole('button', { name: 'Close resource details', exact: true }));await expect(open).toBeFocused();
  await page.evaluate(() => { document.documentElement.dir = 'rtl';document.documentElement.style.fontSize = '32px'; });
  await open.scrollIntoViewIfNeeded();await expect(open).toBeInViewport();expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('Tools distinguishes failed catalog reads, Retry and empty assignments', async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, api => api.failures.set('GET /api/v1/tools', 503), detailPath('tools'));
  await expect(page.getByRole('alert')).toContainText('Couldn’t load tools.');
  await expect(page.getByRole('heading', { name: 'No tools assigned', exact: true })).toHaveCount(0);
  api.failures.clear();await page.getByRole('button', { name: 'Retry loading tools', exact: true }).click();
  await expect(page.getByRole('table', { name: tableName, exact: true }).getByRole('rowheader')).toHaveCount(1);
  api.state.configs['90000000-0000-4000-8000-000000000002'].tool_ids = [];
  await page.reload();await expect(page.getByRole('heading', { name: 'No tools assigned', exact: true })).toBeVisible();
});
