import { availabilityButton, expectAvailability } from './availability-actions';
import { startupStatus } from "./startup-status";
import { viewportValues, viewportWidths } from './viewport-lanes';
import { expect, test } from '@playwright/test';
import { installMentions, mentionDeferred, mentionQuery, mentionTable } from './mentions-fixture';

test('local/mention.page.open', async ({ page }) => {
  const api = await installMentions(page);
  await page.goto('/configuration/agents');
  await page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Mentions', exact: true }).click();
  await expect(mentionTable(page)).toBeVisible();
  expect(api.calls.filter(c => c.view === 'mention_types')).toHaveLength(1);
  expect(api.calls.every(c => c.method === 'GET')).toBe(true);
});

test('local/mention.page.auth-gate', async ({ page }) => {
  const api = await installMentions(page);
  await page.unroute('**/api/runtime-config');
  await page.goto('/configuration/mentions');
  await expect(page.getByRole('button', { name: 'Sign in', exact: true })).toBeVisible();
  await expect(mentionTable(page)).toHaveCount(0);
  expect(api.calls).toHaveLength(0);
});

test('local/mention.page.target-gate', async ({ page }) => {
  const api = await installMentions(page);
  for (const [state, copy] of [['target-selection', 'Choose a workspace before loading mention types.'], ['checking', 'Checking workspace…'], ['provisioning', 'Preparing workspace…'], ['verification-error', 'Couldn’t verify workspace.']]) {
    api.data.host.state = state;
    await page.goto('/configuration/mentions');
    await expect(state === 'checking' || state === 'provisioning' ? page.getByRole("heading", { name: copy, exact: true }) : page.getByText(copy, { exact: true })).toBeVisible();
    await expect(mentionTable(page)).toHaveCount(0);
    expect(api.calls.filter(c => c.view !== 'host')).toHaveLength(0);
  }
});

test('local/mention.list.loading', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  const api = await installMentions(page), waiting = mentionDeferred();
  api.beforeRead = view => view === 'mention_types' ? waiting.promise : Promise.resolve();
  try {
    await page.goto('/configuration/mentions');
    await expect(startupStatus(page)).toBeVisible();
    await expect(page.getByRole('heading', { name: 'No mention types available', exact: true })).toHaveCount(0);
    await expect(mentionTable(page)).toHaveCount(0);
    await page.goto('/configuration/agents');
    await page.getByRole('navigation', { name: 'Area pages' }).getByRole('link', { name: 'Mentions', exact: true }).click();
    const table = mentionTable(page);
    await expect(table.getByRole('columnheader')).toHaveText(['Name', 'Description', 'Trigger', 'Provider', 'Availability']);
    await expect(table.locator('acorn-loading-indicator')).toBeVisible();
    await expect(table).toHaveAttribute('aria-busy', 'true');
    const loading = page.getByRole('status').filter({ hasText: 'Loading mention types…' });
    await expect(loading).toHaveCount(1);
    expect(await loading.evaluate(node => node.closest('[aria-busy="true"]'))).toBeNull();
    await expect(page.getByRole('searchbox', { name: 'Search mention types' })).toBeDisabled();
    await expect(table.getByRole('button', { name: 'Name', exact: true })).toBeDisabled();
  } finally { waiting.resolve(); }
  await expect(mentionTable(page).locator('tbody tr')).toHaveCount(3);
  await expect(page.getByRole('status').filter({ hasText: 'Loading mention types…' })).toHaveCount(0);
});

test('local/mention.list.load', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  const api = await installMentions(page);
  await page.goto('/configuration/mentions');
  await expect(mentionTable(page).getByRole('columnheader')).toHaveText(['Name', 'Description', 'Trigger', 'Provider', 'Availability']);
  await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveText(['Account', 'Priority', 'Support case']);
  await expectAvailability(availabilityButton(mentionTable(page), 'Support case'), false);
  expect(api.calls.filter(c => c.view === 'mention_types').map(c => c.enabledOnly)).toEqual(['false']);
});

test('local/mention.list.empty', async ({ page }) => {
  const api = await installMentions(page); api.data.mention_types = [];
  await page.goto('/configuration/mentions');
  await expect(page.getByRole('heading', { name: 'No mention types available', exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'No matching mention types found', exact: true })).toHaveCount(0);
});

test('local/mention.list.error', async ({ page }) => {
  const api = await installMentions(page); api.failure.add('mention_types');
  await page.goto('/configuration/mentions');
  await expect(page.getByRole('alert')).toContainText('Couldn’t load mention types.');
  await expect(page.getByRole('button', { name: 'Retry mention types', exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'No mention types available', exact: true })).toHaveCount(0);
});

test('local/mention.list.retry', async ({ page }) => {
  const api = await installMentions(page); api.failure.add('mention_types');
  await page.goto('/configuration/mentions');
  const retry = page.getByRole('button', { name: 'Retry mention types', exact: true });
  await expect(retry).toBeVisible();
  api.failure.clear(); api.malformed.add('mention_types'); await retry.click();
  await expect(page.getByRole('alert')).toContainText('Couldn’t load mention types.');
  api.malformed.clear(); api.data.mention_types[0].label = 'Authoritative priority'; await retry.click();
  await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveText(['Account', 'Authoritative priority', 'Support case']);
  await expect(page.getByRole('region', { name: 'Mention types collection', exact: true })).toBeFocused();
});

test('local/mention.list.search.match', async ({ page }) => {
  const api = await installMentions(page); await page.goto('/configuration/mentions');
  await expect(mentionTable(page).locator('tbody tr')).toHaveCount(3);
  for (const [query, expected] of [['  PRIORITY  ', ['Priority']], ['crm_case', ['Support case']], ['urgency', ['Priority']], ['#', ['Account']], ['crm', ['Account', 'Support case']]] as const) {
    await mentionQuery(page).fill(query); await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveText([...expected]);
  }
  expect(api.calls.filter(c => c.view === 'mention_types')).toHaveLength(1);
});

test('local/mention.list.search.no-match', async ({ page }) => {
  await installMentions(page); await page.goto('/configuration/mentions');
  await mentionQuery(page).fill('no-matching-mention');
  await expect(page.getByRole('heading', { name: 'No matching mention types found', exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'No mention types available', exact: true })).toHaveCount(0);
  await expect(mentionQuery(page)).toHaveValue('no-matching-mention');
});

test('local/mention.list.search.clear', async ({ page }) => {
  await installMentions(page); await page.goto('/configuration/mentions');
  await mentionQuery(page).fill('no-matching-mention');
  await page.getByRole('button', { name: 'Clear search', exact: true }).click();
  await expect(mentionQuery(page)).toHaveValue(''); await expect(mentionQuery(page)).toBeFocused();
  await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveText(['Account', 'Priority', 'Support case']);
});

test('local/mention.list.sort', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  await installMentions(page); await page.goto('/configuration/mentions');
  const table = mentionTable(page);
  const nameSort = table.getByRole('button', { name: 'Name', exact: true });
  // Keyboard press does not wait for the loading-disabled button to become enabled.
  await expect(nameSort).toBeEnabled();
  await nameSort.press('Enter');
  await expect(table.getByRole('columnheader', { name: 'Name', exact: true })).toHaveAttribute('aria-sort', 'descending');
  await expect(table.locator('[data-acorn-table-identity]')).toHaveText(['Support case', 'Priority', 'Account']);
  await table.getByRole('button', { name: 'Name', exact: true }).click();
  await expect(table.getByRole('columnheader', { name: 'Name', exact: true })).toHaveAttribute('aria-sort', 'none');
  for (const label of ['Description', 'Trigger', 'Provider']) {
    await table.getByRole('button', { name: label, exact: true }).click();
    await expect(table.getByRole('columnheader', { name: label, exact: true })).toHaveAttribute('aria-sort', 'ascending');
  }
  await expect(table.getByRole('columnheader', { name: 'Availability', exact: true }).getByRole('button')).toHaveCount(0);
});

test('local/mention.providers.error', async ({ page }) => {
  const api = await installMentions(page); api.failure.add('providers');
  await page.goto('/configuration/mentions');
  await expect(mentionTable(page).locator('tbody tr')).toHaveCount(3);
  await expect(page.getByRole('alert')).toContainText('Couldn’t load mention providers.');
  await expect(mentionTable(page).getByRole('row', { name: /Account/ })).toContainText('crm');
  api.failure.clear(); api.data.providers[1].label = 'Customer directory';
  await page.getByRole('button', { name: 'Retry mention providers', exact: true }).click();
  await expect(mentionTable(page).getByRole('row', { name: /Account/ })).toContainText('Customer directory');
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.getByRole('region', { name: 'Mention types collection', exact: true })).toBeFocused();
  expect(api.calls.filter(c => c.view === 'mention_types')).toHaveLength(1);
});

test('MN01 native collection preserves readable identities, keyboard actions and table scrolling in narrow and RTL containers', { tag: '@viewport-matrix' }, async ({ page }) => {
  const api = await installMentions(page), errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  api.data.mention_types.push({ ...api.data.mention_types[0], id: 'mt-long', key: 'long', label: 'InternationalCustomerOnboardingAndSupportEscalationReference', description: 'A long description that wraps between words and stays available in the read-only collection.' });
  api.data.mention_types.push({ ...api.data.mention_types[0], id: 'mt-language', key: 'language', label: 'お客様のサポート窓口 🌱', description: '' });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/configuration/mentions');
  await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveCount(5);
  for (const width of viewportWidths([1600, 390])) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(await mentionTable(page).locator('tbody tr').evaluateAll(rows => Math.max(...rows.map(row => row.getBoundingClientRect().height)))).toBeLessThan(140);
    if (process.env.MENTIONS_SHOTS) await page.screenshot({ path: `${process.env.MENTIONS_SHOTS}/mn01-${width}-start.png` });
    const provider = mentionTable(page).getByRole('button', { name: 'Provider', exact: true });
    if (width === 390) await expect(provider).toBeHidden();
    else await expect(provider).toBeInViewport();
    await mentionQuery(page).fill('no-results');
    await expect(page.getByRole('heading', { name: 'No matching mention types found', exact: true })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'No matching mention types found', exact: true })).toBeInViewport();
    await page.getByRole('button', { name: 'Clear search', exact: true }).click();
    await expect(mentionQuery(page)).toBeFocused();
    await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveCount(5);
    if (process.env.MENTIONS_SHOTS) await page.screenshot({ path: `${process.env.MENTIONS_SHOTS}/mn01-${width}.png` });
  }
  await page.evaluate(() => { document.documentElement.dir = 'rtl'; });
  const enabled = mentionTable(page).getByRole('columnheader', { name: 'Availability', exact: true });
  await enabled.scrollIntoViewIfNeeded();
  await expect(enabled).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.evaluate(() => { document.documentElement.dir = 'ltr'; });
  const create = page.getByRole('button', { name: 'New mention', exact: true });
  await expect(create).toBeDisabled();
  await page.keyboard.press('Tab'); await create.focus(); await expect(create).toBeFocused();
  await expect(page.getByRole('tooltip')).toContainText('Mention type creation is unavailable in this workspace.');
  expect(errors).toEqual([]);
});

test('MN01 manual preview reads its shipped fixture asset without intercepted mention responses', async ({ page }) => {
  await installMentions(page);
  await page.unroute('**/*mentions-preview*.json*');
  await page.goto('/configuration/mentions');
  await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveText(['Account', 'Contact', 'Priority', 'Support case']);
  await expect(mentionTable(page).getByRole('row', { name: /Support case/ })).toContainText('Support desk');
  await expect(page.getByRole('alert')).toHaveCount(0);
});

test('MN01 loading and recovery remain reachable in narrow, short and wide containers', { tag: '@viewport-matrix' }, async ({ page }) => {
  const api = await installMentions(page), saved = api.data.mention_types;
  for (const viewport of viewportValues([{ width: 390, height: 400 }, { width: 1600, height: 1000 }], value => value.width)) {
    await page.setViewportSize(viewport);
    const waiting = mentionDeferred();
    api.beforeRead = view => view === 'mention_types' ? waiting.promise : Promise.resolve();
    try {
      await page.goto('/configuration/mentions');
      await expect(startupStatus(page)).toBeInViewport();
      if (process.env.MENTIONS_SHOTS) await page.screenshot({ path: `${process.env.MENTIONS_SHOTS}/mn01-loading-${viewport.width}.png` });
    } finally { waiting.resolve(); }
    api.beforeRead = async () => {};
    await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveCount(3);
    api.data.mention_types = [];
    await page.reload();
    await expect(page.getByRole('heading', { name: 'No mention types available', exact: true })).toBeInViewport();
    if (process.env.MENTIONS_SHOTS) await page.screenshot({ path: `${process.env.MENTIONS_SHOTS}/mn01-empty-${viewport.width}.png` });
    api.data.mention_types = saved; api.failure.add('mention_types');
    await page.reload();
    const retry = page.getByRole('button', { name: 'Retry mention types', exact: true });
    await expect(retry).toBeInViewport();
    if (process.env.MENTIONS_SHOTS) await page.screenshot({ path: `${process.env.MENTIONS_SHOTS}/mn01-error-${viewport.width}.png` });
    api.failure.clear(); await retry.press('Enter');
    await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveCount(3);
    api.failure.add('providers'); await page.reload();
    const providerRetry = page.getByRole('button', { name: 'Retry mention providers', exact: true });
    await expect(providerRetry).toBeInViewport();
    if (process.env.MENTIONS_SHOTS) await page.screenshot({ path: `${process.env.MENTIONS_SHOTS}/mn01-provider-error-${viewport.width}.png` });
    api.failure.clear(); await providerRetry.press('Enter');
    await expect(page.getByRole('alert')).toHaveCount(0);
    await mentionTable(page).locator('tbody tr').last().scrollIntoViewIfNeeded();
    await expect(mentionTable(page).locator('tbody tr').last()).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }
});
