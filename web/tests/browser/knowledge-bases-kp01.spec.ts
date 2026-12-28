import { startupStatus } from "./startup-status";
import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { installKnowledgeBases, listCalls } from './knowledge-bases-fixture';
import { deferred, kbRows } from '../fixtures/knowledge-bases-api';

const path = '/context/knowledge-bases';
const table = (page: Page) => page.getByRole('table', { name: 'Knowledge Bases', exact: true });
const search = (page: Page) => page.getByRole('searchbox', { name: 'Search knowledge bases', exact: true });
const filter = (page: Page) => page.getByRole('group', { name: 'Filter knowledge bases' }).getByRole('button', { name: /^Group(?:: |$)/ });
const identities = (page: Page) => table(page).locator('tbody th [data-acorn-table-identity]');
const noMatches = (page: Page) => page.getByRole('heading', { name: 'No matching knowledge bases.', exact: true });
const empty = (page: Page) => page.getByRole('heading', { name: 'No knowledge bases yet.', exact: true });
async function choose(page: Page, label: string) { await filter(page).click();await page.getByRole('option', { name: label, exact: true }).click();await page.getByRole('listbox').press('Escape'); }
const clearGroup = (page: Page) => page.getByRole('button', { name: 'Remove Group filter', exact: true }).click();
async function ready(page: Page) { await page.goto(path);await expect(identities(page)).toHaveCount(4); }
async function expectFilterLabelFits(page: Page, label: string) {
  await expect(filter(page)).toHaveAccessibleName(label);
  expect(await filter(page).locator('[data-acorn-dropdown-value]').evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
}

test('local/knowledge-base.home.open', async ({ page }) => {
  const api = await installKnowledgeBases(page);
  await page.goto('/context/files');
  await page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Knowledge Bases', exact: true }).click();
  await expect(table(page).locator('thead th')).toHaveText(['Name', 'Description', 'Group', 'Files', 'Chunks', 'Updated', 'Actions']);
  await expect(identities(page)).toHaveCount(4);
  await expect(page.getByRole('button', { name: 'Create Knowledge Base', exact: true })).toBeVisible();
  await expect(table(page).getByRole('button', { name: /^Actions for / })).toHaveCount(4);
  await expect(table(page).getByRole('button', { name: /^(Refresh|Delete) / })).toHaveCount(0);
  expect(listCalls(api).at(-1)?.url.searchParams.get('include_unavailable')).toBe('true');
  expect(listCalls(api).at(-1)?.url.searchParams.get('scopeId')).toBe('customer-success');
  expect(listCalls(api).at(-1)?.url.searchParams.get('provider')).toBe('demo');
});
test('local/knowledge-base.home.feature-hidden', async ({ page }) => {
  const api = await installKnowledgeBases(page);api.host.enabled = false;
  await page.goto(path);
  await expect(page.getByText('Knowledge Bases is unavailable in this workspace.', { exact: true })).toBeVisible();
  await expect(page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Knowledge Bases', exact: true })).toHaveCount(0);
  await expect(table(page)).toHaveCount(0);expect(listCalls(api)).toHaveLength(0);
  await page.setViewportSize({ width: 390, height: 844 });await page.getByRole('button', { name: 'Open navigation', exact: true }).click();
  await expect(page.getByRole('navigation', { name: 'Mobile workspace navigation', exact: true }).getByRole('link', { name: 'Knowledge Bases', exact: true })).toHaveCount(0);
});

test('KP01 workspace verification retries before mounting the scoped collection', async ({ page }) => {
  const api = await installKnowledgeBases(page);api.host.state = 'verification-error';await page.goto(path);
  await expect(page.getByRole('alert')).toHaveText('Couldn’t verify workspace.');expect(listCalls(api)).toHaveLength(0);
  api.host.state = 'ready';await page.getByRole('button', { name: 'Retry workspace verification', exact: true }).click();
  await expect(identities(page)).toHaveCount(4);expect(listCalls(api)).toHaveLength(1);
});

test('KP01 context replacement aborts list reads and rejects late old-context results', async ({ page }) => {
  const api = await installKnowledgeBases(page), pending = deferred(), entered = deferred();
  api.catalogs.set('customer-success', [{ ...kbRows[0]!, name: 'Old workspace only' }]);
  api.catalogs.set('boreal', [{ ...kbRows[1]!, name: 'Boreal support' }]);
  api.beforeRead = async scopeId => { if (scopeId === 'customer-success') { entered.resolve();await pending.promise; } };
  const aborted: string[] = [];page.on('requestfailed', request => { if (request.url().includes('include_unavailable')) aborted.push(request.url()); });
  await page.goto("/context/files");
  await page.getByRole("navigation", { name: "Area pages", exact: true }).getByRole("link", { name: "Knowledge Bases", exact: true }).click();
  await entered.promise;
  await page.getByRole('button', { name: /^Switch scope\. Current:/ }).filter({ visible: true }).click();
  const picker = page.locator('[data-acorn-popover-content]:visible');
  await picker.getByRole('combobox', { name: 'Product', exact: true }).click();await page.getByRole('option', { name: 'Boreal', exact: true }).click();
  await picker.getByRole('button', { name: 'Apply context', exact: true }).click();
  await expect(identities(page)).toHaveText(['Boreal support']);pending.resolve();
  await expect.poll(() => aborted.length).toBe(1);
  await expect(identities(page)).toHaveText(['Boreal support']);await expect(page.getByText('Old workspace only', { exact: true })).toHaveCount(0);
  expect(listCalls(api).at(-1)?.url.searchParams.get('scopeId')).toBe('boreal');
});

test('KP01 wide and narrow layouts retain native table scrolling and keyboard filters', async ({ page }) => {
  const api = await installKnowledgeBases(page);api.records[0]!.name = 'Long knowledge base name for policies and operating procedures';
  const errors: string[] = [];page.on('pageerror', error => errors.push(error.message));
  await page.setViewportSize({ width: 1600, height: 1000 });await ready(page);
  await expect(table(page)).toBeVisible();
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await expectFilterLabelFits(page, 'Group');
  if (process.env.KP01_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.KP01_SCREENSHOT_DIR}/wide.png` });
  for (const width of [390, 320]) {
    await page.setViewportSize({ width, height: 568 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expectFilterLabelFits(page, 'Group');
    await filter(page).press('Enter');
    const list = page.getByRole('listbox');
    await expect(list).toBeFocused();await list.press('ArrowDown');await list.press('Enter');await list.press('Escape');
    await expectFilterLabelFits(page, 'Group: Support');await expect(identities(page)).toHaveText(['Beta support']);
    await clearGroup(page);
    const scroller = table(page).locator('..');
    await expect(scroller).toHaveCSS('overflow-x', 'auto');
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    await scroller.evaluate(element => element.scrollLeft = element.scrollWidth);
    await table(page).getByRole('button', { name: /^Actions for / }).last().scrollIntoViewIfNeeded();
    await expect(table(page).getByRole('button', { name: /^Actions for / }).last()).toBeInViewport();
    await scroller.evaluate(element => element.scrollLeft = 0);
    await search(page).scrollIntoViewIfNeeded();
    if (process.env.KP01_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.KP01_SCREENSHOT_DIR}/narrow-${width}.png` });
  }
  expect(errors).toEqual([]);
});
test('local/knowledge-base.home.scope-loading', async ({ page }) => {
  const api = await installKnowledgeBases(page);
  for (const [state, label] of [['target-selection', 'Choose a workspace'], ['provisioning', 'Preparing workspace…'], ['checking-tenant', 'Checking workspace…'], ['verification-error', 'Couldn’t verify workspace.']]) {
    api.host.state = state;await page.goto(path);
    await expect(page.getByText(label, { exact: true })).toBeVisible();
    await expect(table(page)).toHaveCount(0);expect(listCalls(api)).toHaveLength(0);
  }
});
test('local/knowledge-base.list.loading', async ({ page }) => {
  const api = await installKnowledgeBases(page), pending = deferred();api.beforeRead = () => pending.promise;
  await page.goto(path);
  await expect(startupStatus(page)).toBeVisible();
  await expect(table(page)).toHaveCount(0);
  await expect(search(page)).toHaveCount(0);
  await expect(empty(page)).toHaveCount(0);pending.resolve();await expect(identities(page)).toHaveCount(4);
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await expect(filter(page)).toBeEnabled();
});
test('local/knowledge-base.list.empty', async ({ page }) => {
  const api = await installKnowledgeBases(page);api.records = [];await page.goto(path);
  await expect(empty(page)).toBeVisible();await expect(noMatches(page)).toHaveCount(0);await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(filter(page)).toHaveCount(0);
});
test('local/knowledge-base.list.error', async ({ page }) => {
  const api = await installKnowledgeBases(page);
  for (const malformed of [false, true]) {
    api.failure = malformed ? 0 : 503;api.malformed = malformed;await page.goto(path);
    await expect(table(page).getByText('Couldn’t load knowledge bases.', { exact: true })).toHaveText('Couldn’t load knowledge bases.');
    await expect(page.getByRole('button', { name: 'Retry', exact: true })).toBeVisible();await expect(empty(page)).toHaveCount(0);
  }
});
test('local/knowledge-base.list.retry-success', async ({ page }) => {
  const api = await installKnowledgeBases(page);api.failure = 503;await page.goto(path);
  await expect(table(page).getByText('Couldn’t load knowledge bases.', { exact: true })).toBeVisible();api.failure = 0;api.records[0]!.name = 'Authoritative retry';
  const pending = deferred();api.beforeRead = () => pending.promise;
  await page.getByRole('button', { name: 'Retry', exact: true }).click();
  await expect(table(page).getByText('Couldn’t load knowledge bases.', { exact: true })).toHaveCount(0);await expect(search(page)).toBeDisabled();pending.resolve();
  await expect(table(page).getByRole('row', { name: /Authoritative retry/ })).toBeVisible();
  expect(listCalls(api)).toHaveLength(2);
});
test('local/knowledge-base.list.retry-error', async ({ page }) => {
  const api = await installKnowledgeBases(page);api.failure = 503;await page.goto(path);
  await expect(table(page).getByText('Couldn’t load knowledge bases.', { exact: true })).toBeVisible();const pending = deferred();api.beforeRead = () => pending.promise;
  await page.getByRole('button', { name: 'Retry', exact: true }).click();await expect(search(page)).toBeDisabled();pending.resolve();
  await expect(table(page).getByText('Couldn’t load knowledge bases.', { exact: true })).toHaveText('Couldn’t load knowledge bases.');
  await expect(page.getByRole('button', { name: 'Retry', exact: true })).toBeEnabled();await expect(empty(page)).toHaveCount(0);
});
test('local/knowledge-base.list.status', async ({ page }) => {
  const api = await installKnowledgeBases(page);
  const statuses = [['submitted', 'Processing'], ['queued', 'Processing'], ['processing', 'Processing'], ['cancelled', 'Cancelled'], ['failed', 'Failed'], ['ready', 'Ready'], ['', 'Ready'], ['completed', 'Ready'], ['complete', 'Ready'], ['custom-state', 'custom-state']];
  api.records = statuses.flatMap(([status, label], index) => [false, true].map(refresh => ({ ...kbRows[0]!, id: `${index}-${refresh}`, name: `${index}-${refresh}`, status: status!, requires_refresh: refresh, description: label! })));
  await page.goto(path);
  await expect(identities(page)).toHaveCount(20, { timeout: 45_000 });
  for (let index = 0; index < statuses.length; index++) for (const refresh of [false, true]) {
    const nameCell = table(page).getByRole('row').filter({ has: page.getByRole('button', { name: `Open ${index}-${refresh}`, exact: true }) }).locator('.kb-name-cell');
    const label = refresh ? 'Refresh required' : statuses[index]![1]!;
    if (label === 'Ready') await expect(nameCell.getByText('Ready', { exact: true })).toHaveCount(0);
    else await expect(nameCell.getByText(label, { exact: true })).toBeVisible();
  }
});
test('local/knowledge-base.list.search.match', async ({ page }) => {
  const api = await installKnowledgeBases(page);await ready(page);
  for (const [query, names] of [['  ALPHA  ', ['Alpha handbook']], ['policies', ['Alpha handbook', 'Gamma guide']], ['support', ['Beta support']]] as const) {
    await search(page).fill(query);await expect(identities(page)).toHaveText([...names]);
  }
  expect(listCalls(api)).toHaveLength(1);expect(api.calls.every(c => c.method === 'GET')).toBe(true);await expect(page).toHaveURL(path);
});
test('local/knowledge-base.list.search.no-match', async ({ page }) => {
  const api = await installKnowledgeBases(page);await ready(page);await search(page).fill('absent');
  await expect(noMatches(page)).toBeVisible();await expect(search(page)).toHaveValue('absent');expect(api.read()).toEqual(kbRows);expect(listCalls(api)).toHaveLength(1);
});
test('local/knowledge-base.list.search.clear', async ({ page }) => {
  const api = await installKnowledgeBases(page);await ready(page);await page.getByRole('button', { name: /^Show filters\b/ }).click();await choose(page, 'Operations');await search(page).fill('Gamma');
  await page.getByRole('button', { name: 'Clear search', exact: true }).click();
  await expect(search(page)).toHaveValue('');await expect(search(page)).toBeFocused();await expect(filter(page)).toHaveAccessibleName('Group: Operations');
  await expect(identities(page)).toHaveText(['Alpha handbook', 'Gamma guide']);expect(listCalls(api)).toHaveLength(1);expect(api.read()).toEqual(kbRows);
});
test('local/knowledge-base.list.group.open', async ({ page }) => {
  const api = await installKnowledgeBases(page);await ready(page);await page.getByRole('button', { name: /^Show filters\b/ }).click();await filter(page).click();
  await expect(page.getByRole('option')).toHaveCount(2);
  for (const [index, label] of ['Operations', 'Support'].entries()) await expect(page.getByRole('option').nth(index)).toHaveAccessibleName(label);
  await page.keyboard.press('Escape');await expect(filter(page)).toBeFocused();expect(listCalls(api)).toHaveLength(1);
});
test('local/knowledge-base.list.group.apply', async ({ page }) => {
  const api = await installKnowledgeBases(page);api.records[3]!.group = 'Operations archive';await ready(page);
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await choose(page, 'Operations');await expect(identities(page)).toHaveText(['Alpha handbook', 'Gamma guide']);
  await search(page).fill('Gamma');await expect(identities(page)).toHaveText(['Gamma guide']);
});
test('local/knowledge-base.list.group.no-match', async ({ page }) => {
  const api = await installKnowledgeBases(page);await ready(page);await page.getByRole('button', { name: /^Show filters\b/ }).click();await choose(page, 'Support');await search(page).fill('Gamma');
  await expect(noMatches(page)).toBeVisible();await expect(empty(page)).toHaveCount(0);expect(api.read()).toEqual(kbRows);
  await page.getByRole('button', { name: 'Clear filters', exact: true }).click();
  await expect(search(page)).toBeFocused();
  await expect(search(page)).toHaveValue('');
  await expect(filter(page)).toHaveAccessibleName('Group');
  await expect(identities(page)).toHaveCount(4);
});
test('local/knowledge-base.list.group.clear', async ({ page }) => {
  await installKnowledgeBases(page);await ready(page);await page.getByRole('button', { name: /^Show filters\b/ }).click();await search(page).fill('Policies');await choose(page, 'Support');await clearGroup(page);
  await expect(search(page)).toHaveValue('Policies');await expect(identities(page)).toHaveText(['Alpha handbook', 'Gamma guide']);
});
test('native Collection paging survives record dismissal and resets for a new search', async ({ page }) => {
  const api = await installKnowledgeBases(page);
  api.records = [
    ...Array.from({ length: 20 }, (_, index) => ({
      ...kbRows[1]!, id: `support-${index}`, name: `Support handbook ${index + 1}`,
    })),
    kbRows[0]!,
  ];
  await Promise.all([
    page.waitForResponse(response => {
      const url = new URL(response.url());
      return response.ok() && url.pathname === '/demo/catalogs/knowledge-bases.json' && url.searchParams.has('include_unavailable');
    }, { timeout: 15_000 }),
    page.goto(path),
  ]);
  await expect(identities(page)).toHaveCount(20);
  const pagination = page.getByRole('navigation', { name: 'Knowledge bases pages' });
  await pagination.getByRole('button', { name: 'Next', exact: true }).click();
  const opener = page.getByRole('button', { name: 'Open Alpha handbook', exact: true });
  await opener.press('Enter');
  await expect(page.locator('acorn-drawer[open]').getByRole('heading', { name: 'Alpha handbook', exact: true })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(opener).toBeFocused();
  await expect(identities(page)).toHaveText(['Alpha handbook']);
  await search(page).fill('Support handbook');
  await expect(identities(page)).toHaveCount(20);
  await expect(pagination).toHaveCount(0);
});
test('local/knowledge-base.list.sort', async ({ page }) => {
  await page.setViewportSize({ width: 2400, height: 1000 });
  const api = await installKnowledgeBases(page);await ready(page);
  const orders: Record<string, [string[], string[]]> = {
    Name: [['alpha', 'beta', 'delta', 'gamma'], ['gamma', 'delta', 'beta', 'alpha']],
    Description: [['delta', 'alpha', 'gamma', 'beta'], ['beta', 'alpha', 'gamma', 'delta']],
    Group: [['alpha', 'gamma', 'beta', 'delta'], ['delta', 'beta', 'alpha', 'gamma']],
    Files: [['delta', 'beta', 'gamma', 'alpha'], ['alpha', 'beta', 'gamma', 'delta']],
    Chunks: [['delta', 'beta', 'gamma', 'alpha'], ['alpha', 'gamma', 'beta', 'delta']],
    Updated: [['beta', 'delta', 'alpha', 'gamma'], ['gamma', 'alpha', 'beta', 'delta']],
  };
  for (const [column, [asc, desc]] of Object.entries(orders)) {
    const header = table(page).getByRole('columnheader', { name: column, exact: true });
    for (const [direction, order] of [['ascending', asc], ['descending', desc], ['none', kbRows.map(r => r.id)]] as const) {
      await test.step(`${column} ${direction}`, async () => {
        await header.getByRole('button').click();
        if (direction === 'none') await expect(header).not.toHaveAttribute('aria-sort');
        else await expect(header).toHaveAttribute('aria-sort', direction);
        await expect(identities(page)).toHaveText(order.map(id => kbRows.find(r => r.id === id)!.name));
      });
    }
  }
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await choose(page, 'Operations');await search(page).fill('Policies');
  await table(page).getByRole('columnheader', { name: 'Files', exact: true }).getByRole('button').click();
  await expect(identities(page)).toHaveText(['Gamma guide', 'Alpha handbook']);expect(listCalls(api)).toHaveLength(1);
});
